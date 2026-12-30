"""
City + intent programme-SEO lifecycle — internal links must never outrun supply.

Runs against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME. Skips when unset.

Production symptom this file locks down: a product page advertised
``/products/<slug>/in/<city>`` and ``/products/<slug>/<intent>/in/<city>`` links
for cities the product had no eligible seller in, and the city endpoint then
answered

    404 {"detail": "No sellers for this product in chennai"}

The rule these tests pin, on seeded data:

  * a city is advertised exactly when the city endpoint serves it — eligibility
    is the single source for both (``services.city_eligibility_service``);
  * an intent+city link appears only when that intent's OWN requirement holds
    (``price`` needs a numeric price anchor, ``suppliers`` needs two distinct
    eligible sellers) — the same thresholds the sitemap enforces;
  * an ineligible seller, or an inactive listing, can never make a city eligible;
  * the genuinely unavailable combination still answers 404 (never a 200).
"""
import asyncio
import os
import sys as _sys
import uuid

import pytest
from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)
_sys.path.insert(0, os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target

from services.city_eligibility_service import (
    city_intent_eligibility,
    eligible_cities_for_product,
    fetch_eligible_pairs,
)
from services.city_seo_service import create_city_seo_service
from services.seo_service import SEOService

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

CITY_SUPPLIED = "pune"          # one eligible seller -> city page, no suppliers intent
CITY_TWO_SELLERS = "mumbai"     # two eligible sellers -> suppliers intent too
CITY_EMPTY = "chennai"          # no supply at all -> must never be linked
CITY_BANNED_ONLY = "kolkata"    # only banned/deleted sellers -> must never be linked


class Seed:
    """One product; supply in Pune (1 eligible) and Mumbai (2 eligible).

    Chennai has no listing at all. Kolkata has listings whose only sellers are
    banned and deleted, so it must behave exactly like Chennai.
    """

    def __init__(self):
        self.tag = "citylink-" + uuid.uuid4().hex[:8]
        self.slug = f"{self.tag}-led-bulbs"
        self.product = ObjectId()
        self.seller_a = ObjectId()   # Pune, priced
        self.seller_b = ObjectId()   # Mumbai, priced
        self.seller_c = ObjectId()   # Mumbai, NOT priced (suppliers threshold only)
        self.seller_banned = ObjectId()
        self.seller_deleted = ObjectId()

    def _user(self, oid, city, name, **over):
        base = {
            "_id": oid, "tag": self.tag, "roles": ["seller"],
            "isActive": True, "accountStatus": "active", "status": "active",
            "sellerStatus": "approved", "canLogin": True, "deletedAt": None,
            "profileComplete": True, "isEmailVerified": True,
            "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
            "profile": {"city": city, "businessName": name},
        }
        base.update(over)
        return base

    def docs(self):
        users = [
            self._user(self.seller_a, "Pune", "Pune Works"),
            self._user(self.seller_b, "Mumbai", "Mumbai One"),
            self._user(self.seller_c, "Mumbai", "Mumbai Two"),
            self._user(self.seller_banned, "Kolkata", "Banned Co",
                       isBanned=True, isSuspended=True, status="suspended"),
            self._user(self.seller_deleted, "Kolkata", "Deleted Co",
                       accountStatus="deleted", deletedAt=None),
        ]
        products = [{
            "_id": self.product, "tag": self.tag, "name": "LED Bulbs",
            "slug": self.slug, "isActive": True,
            "seoValidationStatus": "APPROVED",
        }]

        def listing(seller_id, city, priced):
            tiers = [{"pricePerUnit": 120, "minQty": 1}] if priced else []
            return {
                "_id": ObjectId(), "tag": self.tag, "productId": self.product,
                "sellerId": seller_id, "status": "active", "isActive": True,
                "city": city, "pricingTiers": tiers, "moq": 1,
            }

        listings = [
            listing(self.seller_a, CITY_SUPPLIED, priced=True),
            listing(self.seller_b, CITY_TWO_SELLERS, priced=True),
            listing(self.seller_c, CITY_TWO_SELLERS, priced=False),
            listing(self.seller_banned, CITY_BANNED_ONLY, priced=True),
            listing(self.seller_deleted, CITY_BANNED_ONLY, priced=True),
        ]
        return users, products, listings


async def _scenario():
    """Seed a disposable database and return everything the assertions need."""
    from motor.motor_asyncio import AsyncIOMotorClient

    seed = Seed()
    iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
    validate_test_target(URL, iso_name)
    client = None
    try:
        client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
        db = client[iso_name]
        users, products, listings = seed.docs()
        await db.users.insert_many(users)
        await db.products.insert_many(products)
        await db.sellerListings.insert_many(listings)

        service = create_city_seo_service(db)
        return {
            "seed": seed,
            "pairs": await fetch_eligible_pairs(
                db, [CITY_SUPPLIED, CITY_TWO_SELLERS, CITY_EMPTY, CITY_BANNED_ONLY], 1000
            ),
            "cities": await eligible_cities_for_product(db, seed.product),
            "pune": await city_intent_eligibility(db, seed.product, CITY_SUPPLIED),
            "mumbai": await city_intent_eligibility(db, seed.product, CITY_TWO_SELLERS),
            "chennai": await city_intent_eligibility(db, seed.product, CITY_EMPTY),
            "kolkata": await city_intent_eligibility(db, seed.product, CITY_BANNED_ONLY),
            "page_pune": await service.get_city_page_data(seed.slug, CITY_SUPPLIED),
            "page_pune_suppliers": await service.get_city_page_data(
                seed.slug, CITY_SUPPLIED, intent="suppliers"
            ),
            "page_pune_price": await service.get_city_page_data(
                seed.slug, CITY_SUPPLIED, intent="price"
            ),
            "page_mumbai_suppliers": await service.get_city_page_data(
                seed.slug, CITY_TWO_SELLERS, intent="suppliers"
            ),
            "page_chennai": await service.get_city_page_data(seed.slug, CITY_EMPTY),
            "page_kolkata": await service.get_city_page_data(seed.slug, CITY_BANNED_ONLY),
        }
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


def _cities(payload):
    return [row["city"] for row in payload["cities"]]


def test_only_cities_with_eligible_supply_are_returned():
    payload = asyncio.run(_scenario())

    assert sorted(_cities(payload)) == sorted([CITY_SUPPLIED, CITY_TWO_SELLERS])


def test_city_with_no_listings_is_not_returned():
    payload = asyncio.run(_scenario())

    assert CITY_EMPTY not in _cities(payload)
    assert payload["chennai"]["sellerCount"] == 0
    assert payload["chennai"]["flags"]["cityEligible"] is False


def test_city_supplied_only_by_ineligible_sellers_is_not_returned():
    """Banned and deleted sellers must not create or qualify a city page."""
    payload = asyncio.run(_scenario())

    assert CITY_BANNED_ONLY not in _cities(payload)
    assert payload["kolkata"]["sellerCount"] == 0
    assert payload["kolkata"]["flags"] == {
        "cityEligible": False, "priceEligible": False, "suppliersEligible": False,
    }


def test_inactive_listing_does_not_contribute_to_a_city():
    """An ``isActive: False`` listing is not eligible supply (policy unchanged)."""
    from motor.motor_asyncio import AsyncIOMotorClient

    async def run():
        seed = Seed()
        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        client = None
        try:
            client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            db = client[iso_name]
            users, products, listings = seed.docs()
            await db.users.insert_many(users)
            await db.products.insert_many(products)
            for row in listings:
                row["isActive"] = False
            await db.sellerListings.insert_many(listings)
            return await eligible_cities_for_product(db, seed.product)
        finally:
            try:
                if client is not None:
                    await client.drop_database(iso_name)
            finally:
                if client is not None:
                    client.close()

    assert asyncio.run(run()) == []


def test_eligible_cities_and_sitemap_pairs_agree():
    """The two surfaces answer the same question, so they must not disagree."""
    payload = asyncio.run(_scenario())

    sitemap_cities = {p["citySlug"] for p in payload["pairs"] if p["cityEligible"] is True}
    assert sitemap_cities == set(_cities(payload))


def test_seller_count_is_distinct_sellers_not_listings():
    payload = asyncio.run(_scenario())

    by_city = {row["city"]: row for row in payload["cities"]}
    assert by_city[CITY_SUPPLIED]["sellerCount"] == 1
    assert by_city[CITY_TWO_SELLERS]["sellerCount"] == 2
    assert by_city[CITY_TWO_SELLERS]["listings"] == 2


def test_price_intent_needs_a_numeric_price_anchor():
    payload = asyncio.run(_scenario())

    assert payload["pune"]["intents"]["price"] is True
    assert payload["mumbai"]["intents"]["price"] is True


def test_suppliers_intent_enforces_its_two_distinct_seller_threshold():
    payload = asyncio.run(_scenario())

    assert payload["pune"]["flags"]["suppliersEligible"] is False
    assert payload["pune"]["intents"]["suppliers"] is False
    assert payload["mumbai"]["flags"]["suppliersEligible"] is True
    assert payload["mumbai"]["intents"]["suppliers"] is True


def test_suppliers_intent_ignores_a_second_listing_from_the_same_seller():
    """Two listings from ONE seller must not satisfy a two-seller threshold."""
    from motor.motor_asyncio import AsyncIOMotorClient

    async def run():
        seed = Seed()
        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        client = None
        try:
            client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            db = client[iso_name]
            users, products, listings = seed.docs()
            await db.users.insert_many(users)
            await db.products.insert_many(products)
            keep = [l for l in listings if l["sellerId"] != seed.seller_c]
            extra = dict(keep[1])
            extra["_id"] = ObjectId()
            await db.sellerListings.insert_many(keep + [extra])
            return await city_intent_eligibility(db, seed.product, CITY_TWO_SELLERS)
        finally:
            try:
                if client is not None:
                    await client.drop_database(iso_name)
            finally:
                if client is not None:
                    client.close()

    mumbai = asyncio.run(run())
    assert mumbai["listings"] == 2, "two listings expected"
    assert mumbai["sellerCount"] == 1, "both listings belong to one seller"
    assert mumbai["intents"]["suppliers"] is False


def test_buy_wholesale_and_cheap_are_never_eligible():
    """Only intents with a defined requirement can ever be eligible.

    ``city_intent_eligibility`` reports a verdict for the intents it is asked
    about; the default set is the two intents that carry a requirement
    (``INTENT_ELIGIBILITY_FLAG``). ``buy``/``wholesale``/``cheap`` therefore have
    no route to ``True`` — asking for them explicitly returns ``False``.
    """
    from services.city_eligibility_service import city_intent_eligibility

    payload = asyncio.run(_scenario())
    mumbai = payload["mumbai"]

    for intent in ("buy", "wholesale", "cheap"):
        assert mumbai["intents"].get(intent) is not True
    assert "buy" not in mumbai["intents"], "no requirement exists, so no verdict key"

    async def ask_all_five():
        from motor.motor_asyncio import AsyncIOMotorClient

        seed = Seed()
        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        client = None
        try:
            client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            db = client[iso_name]
            users, products, listings = seed.docs()
            await db.users.insert_many(users)
            await db.products.insert_many(products)
            await db.sellerListings.insert_many(listings)
            return await city_intent_eligibility(
                db, seed.product, CITY_TWO_SELLERS,
                intents=["price", "buy", "suppliers", "wholesale", "cheap"],
            )
        finally:
            try:
                if client is not None:
                    await client.drop_database(iso_name)
            finally:
                if client is not None:
                    client.close()

    asked = asyncio.run(ask_all_five())
    assert asked["intents"] == {
        "price": True, "buy": False, "suppliers": True,
        "wholesale": False, "cheap": False,
    }


def test_city_page_links_only_cities_with_eligible_supply():
    payload = asyncio.run(_scenario())
    page = payload["page_pune"]

    assert page is not None
    linked = [c["slug"] for c in page["internalLinks"]["otherCities"]]
    assert CITY_TWO_SELLERS in linked
    assert CITY_EMPTY not in linked
    assert CITY_BANNED_ONLY not in linked


def test_city_page_never_links_a_city_without_supply():
    """Every other-city link must be a city the endpoint would actually serve."""
    payload = asyncio.run(_scenario())
    page = payload["page_pune"]

    served = set(_cities(payload))
    for link in page["internalLinks"]["otherCities"]:
        assert link["slug"] in served, f"linked city has no eligible supply: {link}"


def test_city_page_intent_links_respect_each_intent_requirement():
    payload = asyncio.run(_scenario())
    page = payload["page_pune"]

    intents = {l["intent"] for l in page["internalLinks"]["relatedIntents"]}
    assert "price" in intents
    assert "suppliers" not in intents, "suppliers needs 2 distinct sellers"
    assert intents <= {"price", "suppliers"}, "no unverified intent may be linked"


def test_city_page_404s_for_a_city_with_no_supply():
    payload = asyncio.run(_scenario())

    assert payload["page_chennai"] is None
    assert payload["page_kolkata"] is None


def test_intent_page_without_supply_stays_usable_but_is_not_index_eligible():
    """P4 contract: an unsupported intent is advisory-noindex, NOT a 404.

    A city with supply serves every intent variant at HTTP 200 (otherwise the
    page would be a soft-404 hiding real sellers); the intents it cannot back are
    marked ``indexEligible: false`` and canonicalised onto the product page. Only
    a city with no eligible supply at all 404s -- see the test above.
    """
    payload = asyncio.run(_scenario())

    page = payload["page_pune_suppliers"]
    assert page is not None, "a supplied city must not 404 for an unsupported intent"
    assert page["stats"]["sellerCount"] == 1
    assert page["seo"]["indexEligible"] is False, "1 seller cannot back the suppliers intent"
    # The same page for an intent the city CAN back is index-eligible.
    price_page = payload["page_pune_price"]
    assert price_page is not None
    assert price_page["seo"]["indexEligible"] is True


def test_intent_page_serves_the_suppliers_intent_where_supply_exists():
    payload = asyncio.run(_scenario())

    page = payload["page_mumbai_suppliers"]
    assert page is not None
    assert page["stats"]["sellerCount"] == 2
    assert page["seo"]["indexEligible"] is True


def test_unsupported_intent_page_is_never_linked_as_a_sibling():
    """The noindex/no-link rule is what stops a doorway link being advertised."""
    payload = asyncio.run(_scenario())
    pune = payload["page_pune"]

    linked = {l["intent"] for l in pune["internalLinks"]["relatedIntents"]}
    assert "suppliers" not in linked
    assert linked == {"price"}


def test_eligible_city_page_is_unchanged_for_a_single_seller_city():
    """The fix must not start hiding pages that legitimately exist."""
    payload = asyncio.run(_scenario())
    page = payload["page_pune"]

    assert page is not None
    assert page["stats"]["sellerCount"] == 1
    assert page["seo"]["canonicalUrl"].endswith(f"/products/{payload['seed'].slug}")
    assert page["seo"]["indexEligible"] is True


def test_internal_links_skip_intents_without_supply():
    """A per-intent verdict map suppresses intent links that would 404."""
    links = SEOService.generate_internal_links(
        product_id=str(ObjectId()),
        product_name="LED Bulbs",
        available_cities=["Pune", "Mumbai", "Chennai"],
        product_slug="led-bulbs",
        city_intent_eligibility={
            "pune": {"price": True, "suppliers": False},
            "mumbai": {"price": True, "suppliers": True},
            "chennai": {"price": False, "suppliers": False},
        },
    )

    # URL shape: <site>/products/<slug>/<intent>/in/<city_slug>
    emitted = {(l["url"].split("/")[-1], l["intent"]) for l in links["intentCityPages"]}
    assert ("pune", "price") in emitted
    assert ("mumbai", "suppliers") in emitted
    assert not [e for e in emitted if e[1] == "suppliers" and e[0] == "pune"]
    assert not [e for e in emitted if e[0] == "chennai"]


def test_internal_links_emit_no_intent_link_for_a_city_marked_ineligible():
    links = SEOService.generate_internal_links(
        product_id=str(ObjectId()),
        product_name="LED Bulbs",
        available_cities=["Chennai"],
        product_slug="led-bulbs",
        city_intent_eligibility={"chennai": {"price": False, "suppliers": False}},
    )

    assert links["intentCityPages"] == []


def test_internal_links_still_cap_at_fifteen():
    cities = [f"City {i}" for i in range(10)]
    verdict = {c.lower(): {"price": True, "suppliers": True, "buy": True,
                           "wholesale": True, "cheap": True} for c in cities}
    links = SEOService.generate_internal_links(
        product_id=str(ObjectId()),
        product_name="LED Bulbs",
        available_cities=cities,
        product_slug="led-bulbs",
        city_intent_eligibility=verdict,
    )

    assert len(links["intentCityPages"]) <= 15


# ---------------------------------------------------------------------------
# The map's four states are four different answers
#
# ``city_intent_eligibility=None`` and ``city_intent_eligibility={}`` are NOT
# interchangeable. The helper used to read ``(city_intent_eligibility or {})``,
# which collapsed {} into None and therefore emitted every supported intent for
# an empty map -- exactly the unverified-link defect the map exists to prevent.
# ---------------------------------------------------------------------------
def _links(verdict_map_marker, available_cities=("Pune", "Mumbai")):
    """Call the real helper, passing ``_ABSENT`` to mean "argument not supplied"."""
    kwargs = {
        "product_id": str(ObjectId()),
        "product_name": "LED Bulbs",
        "available_cities": list(available_cities),
        "product_slug": "led-bulbs",
    }
    if verdict_map_marker is not _ABSENT:
        kwargs["city_intent_eligibility"] = verdict_map_marker
    return SEOService.generate_internal_links(**kwargs)


_ABSENT = object()


def test_none_map_preserves_legacy_intent_links():
    """Requirement 1: no map supplied -> previous behaviour, no crash."""
    links = _links(None)

    intents = [l["intent"] for l in links["intentCityPages"]]
    assert intents, "a None map must keep the legacy intent links"
    assert set(intents) == {"price", "buy", "suppliers", "wholesale", "cheap"}


def test_absent_argument_and_none_behave_identically():
    """Omitting the argument and passing None are the same legacy call."""
    assert _links(_ABSENT)["intentCityPages"] == _links(None)["intentCityPages"]


def test_empty_map_emits_no_intent_links():
    """Requirement 2: {} means "verdicts required but unavailable" -> no links."""
    links = _links({})

    assert links["intentCityPages"] == [], (
        "an empty verdict map must not be treated as 'every intent is eligible'"
    )


def test_empty_map_still_emits_city_only_links():
    """Requirement 4: city links are independent of the intent map."""
    links = _links({})

    assert links["intentCityPages"] == []
    cities = [l["url"] for l in links["cityPages"]]
    assert any(u.endswith("/products/led-bulbs/in/pune") for u in cities)
    assert any(u.endswith("/products/led-bulbs/in/mumbai") for u in cities)


def test_populated_map_emits_only_the_eligible_intents():
    """Requirement 3: only intents explicitly True for that city are emitted."""
    links = _links({
        "pune": {"price": True, "suppliers": False},
        "mumbai": {"price": False, "suppliers": True},
    })

    emitted = {(l["url"].split("/")[-1], l["intent"]) for l in links["intentCityPages"]}
    assert emitted == {("pune", "price"), ("mumbai", "suppliers")}


def test_populated_map_with_all_ineligible_emits_nothing():
    """Requirement 3, negative case: a fully populated but ineligible map."""
    links = _links({
        "pune": {"price": False, "suppliers": False},
        "mumbai": {"price": False, "suppliers": False},
    })

    assert links["intentCityPages"] == []


def test_populated_map_omits_cities_it_does_not_mention():
    """A city missing from a populated map has no verdict -> no intent link."""
    links = _links({"pune": {"price": True, "suppliers": True}})

    cities = {l["url"].split("/")[-1] for l in links["intentCityPages"]}
    assert cities == {"pune"}
    # The unmentioned city still gets its city-only link.
    assert any(l["url"].endswith("/products/led-bulbs/in/mumbai") for l in links["cityPages"])


def test_only_explicit_true_counts_as_eligible():
    """Truthiness is not eligibility: anything other than True must not emit."""
    links = _links({
        "pune": {"price": "yes", "suppliers": 1},
        "mumbai": {"price": False, "suppliers": None},
    })

    assert links["intentCityPages"] == []
