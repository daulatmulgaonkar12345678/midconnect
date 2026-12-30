"""
City page price + neighbour links must agree with the sitemap.

Runs against PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME. Skips when unset.

Two defects this file locks down, both in ``services.city_seo_service``:

1. PRICE. The city page computed its own ``min_price`` / ``max_price`` with a
   looser rule than the sitemap:

       price = tier.get("pricePerUnit") or tier.get("price")   # legacy fallback
       if price: prices.append(float(price))

   which (a) fell back to the legacy ``price`` field the sitemap never reads,
   (b) counted strings such as ``"1.5"``, and (c) counted non-positive numbers
   because only falsy values were skipped. Any of the three produced a city page
   that displayed a price, and switched on ``indexEligible`` for the ``price``
   intent, while the sitemap's ``priceEligible`` said the city had no priced
   listing. The page and ``services.city_eligibility_service`` now share ONE
   definition (``valid_price_values``), which is the sitemap's ``hasValidPrice``
   expression evaluated in Python: a value counts only when the stored
   ``pricePerUnit`` is BSON-numeric (double / int / long / decimal) and > 0.

2. NEIGHBOURS. ``other_cities`` was filtered by ``row["city"] in TOP_CITIES``, so
   a city that did have eligible supply for the product was silently dropped
   from the "Other cities" block purely because it is not a top-20 city. The
   filter is now eligibility only (current city excluded, cap five, no
   fallbacks).

The sitemap side of every comparison below is read through
``fetch_eligible_pairs``, the exact function the sitemap endpoint calls
(``server.py``, ``mode=all``), so "agrees with the sitemap" is measured against
the real sitemap path rather than a re-implementation of it.
"""
import asyncio
import math
import os
import sys as _sys
import uuid

import pytest
from bson import Decimal128, ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)
_sys.path.insert(0, os.path.join(_BACKEND, "tests"))
from phase1_db_guard import validate_test_target

from services.city_eligibility_service import (
    eligible_cities_for_product,
    fetch_eligible_pairs,
    valid_price_values,
)
from services.city_seo_service import create_city_seo_service
from services.seo_service import TOP_CITIES

URL = os.getenv("PHASE1_TEST_MONGO_URL")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME")

pytestmark = pytest.mark.skipif(
    not (URL and DB_NAME),
    reason="PHASE1_TEST_MONGO_URL / PHASE1_TEST_DB_NAME not set (disposable DB required)",
)

CITY_CURRENT = "pune"           # in TOP_CITIES; the page under test
CITY_NUMERIC = "faridabad"      # NOT in TOP_CITIES; one clean numeric price
CITY_STRINGS_ONLY = "agra"      # only values the sitemap does not count
# Further eligible neighbours, all outside TOP_CITIES except Nagpur, to prove the
# five-city cap and that TOP_CITIES membership is no longer the filter.
NEIGHBOURS = ["faridabad", "gurugram", "thane", "kochi", "ludhiana", "nagpur"]

# Values that must never become a price. Each one was accepted by the old code
# except the ones marked (old code raised TypeError instead of counting them).
REJECTED_PRICE_TIERS = [
    [{"pricePerUnit": "1.5"}],                 # string, stored type is string
    [{"pricePerUnit": ""}],                    # empty string
    [{"pricePerUnit": None}],                  # null
    [{"pricePerUnit": True}],                  # boolean (bool is an int in Python)
    [{"pricePerUnit": False}],
    [{"pricePerUnit": 0}],                     # non-positive
    [{"pricePerUnit": -5}],
    [{"pricePerUnit": float("nan")}],
    [{"pricePerUnit": float("inf")}],
    [{"price": 999}],                          # legacy field: never a fallback
    [{"price": "999"}],
    [{"minPrice": 50, "maxPrice": 80}],        # no pricePerUnit at all
    ["not-a-tier"],
    [None],
    [{"pricePerUnit": "1.5"}, {"pricePerUnit": 0}, {"price": 999}],
]


class Seed:
    """One product with supply spread over eight cities, plus a two-city product.

    ``pune`` is the current city. ``agra`` has eligible supply but no single
    value the sitemap counts as a price. Everything else carries one clean
    numeric price, so it is both city- and price-eligible.
    """

    def __init__(self):
        self.tag = "cityprice-" + uuid.uuid4().hex[:8]
        self.slug = f"{self.tag}-led-bulbs"
        self.slug_two_city = f"{self.tag}-laptop-stand"
        self.product = ObjectId()
        self.product_two_city = ObjectId()
        self.sellers = {}          # city -> ObjectId

    def _user(self, oid, city, name):
        return {
            "_id": oid, "tag": self.tag, "roles": ["seller"],
            "isActive": True, "accountStatus": "active", "status": "active",
            "sellerStatus": "approved", "canLogin": True, "deletedAt": None,
            "profileComplete": True, "isEmailVerified": True,
            "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
            "profile": {"city": city, "businessName": name},
        }

    def _listing(self, seller_id, product_id, city, tiers):
        return {
            "_id": ObjectId(), "tag": self.tag, "productId": product_id,
            "sellerId": seller_id, "status": "active", "isActive": True,
            "city": city, "pricingTiers": tiers, "moq": 1,
        }

    def tiers_for(self, city):
        """The exact pricing tiers seeded for ``city``."""
        return _seed_tiers(city)

    def docs(self):
        cities = [CITY_CURRENT, CITY_STRINGS_ONLY] + [
            c for c in NEIGHBOURS if c != CITY_NUMERIC
        ] + [CITY_NUMERIC]
        seen = []
        for city in cities:
            if city not in seen:
                seen.append(city)

        users = []
        for city in seen:
            oid = ObjectId()
            self.sellers[city] = oid
            users.append(self._user(oid, city.title(), f"{city.title()} Works"))

        products = [
            {"_id": self.product, "tag": self.tag, "name": "LED Bulbs",
             "slug": self.slug, "isActive": True, "seoValidationStatus": "APPROVED"},
            {"_id": self.product_two_city, "tag": self.tag, "name": "Laptop Stand",
             "slug": self.slug_two_city, "isActive": True,
             "seoValidationStatus": "APPROVED"},
        ]

        listings = [
            self._listing(self.sellers[city], self.product, city, self.tiers_for(city))
            for city in seen
        ]
        # A product with exactly two eligible cities: the current one and one
        # that is NOT in TOP_CITIES.
        listings.append(self._listing(
            self.sellers[CITY_CURRENT], self.product_two_city, CITY_CURRENT,
            [{"pricePerUnit": 250}],
        ))
        listings.append(self._listing(
            self.sellers[CITY_NUMERIC], self.product_two_city, CITY_NUMERIC,
            [{"pricePerUnit": 75}],
        ))
        return users, products, listings


def _numeric_price(city):
    """Deterministic, distinct clean price per city."""
    return 100 + 10 * NEIGHBOURS.index(city) if city in NEIGHBOURS else 120


def _seed_tiers(city):
    if city == CITY_STRINGS_ONLY:
        return [
            {"price": 999}, {"pricePerUnit": "1.5"}, {"pricePerUnit": 0},
            {"pricePerUnit": -5}, {"pricePerUnit": True}, {"pricePerUnit": None},
        ]
    return [{"pricePerUnit": _numeric_price(city), "minQty": 1}]


async def _scenario():
    """Seed a disposable database once and collect every value under test."""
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
        all_cities = [CITY_CURRENT, CITY_STRINGS_ONLY] + [
            c for c in NEIGHBOURS if c != CITY_NUMERIC
        ] + [CITY_NUMERIC]
        all_cities = list(dict.fromkeys(all_cities))

        pages = {}
        for city in all_cities:
            pages[city] = await service.get_city_page_data(seed.slug, city)

        return {
            "seed": seed,
            "pages": pages,
            "page_current": pages[CITY_CURRENT],
            "page_numeric": pages[CITY_NUMERIC],
            "page_strings_only": pages[CITY_STRINGS_ONLY],
            # The price-intent variant: this is where `indexEligible` is derived
            # from min_price and so where the old rule changed the answer.
            "page_strings_only_price_intent": await service.get_city_page_data(
                seed.slug, CITY_STRINGS_ONLY, intent="price"
            ),
            "page_current_price_intent": await service.get_city_page_data(
                seed.slug, CITY_CURRENT, intent="price"
            ),
            "cities": await eligible_cities_for_product(db, seed.product),
            "pairs": await fetch_eligible_pairs(db, all_cities, 1000),
            "page_two_city_current": await service.get_city_page_data(
                seed.slug_two_city, CITY_CURRENT
            ),
        }
    finally:
        try:
            if client is not None:
                await client.drop_database(iso_name)
        finally:
            if client is not None:
                client.close()


def _pair_by_city(payload):
    return {row["citySlug"]: row for row in payload["pairs"]}


def _eligible_city_slugs(payload):
    return {row["city"] for row in payload["cities"]}


# --------------------------------------------------------------------------
# 1. The price rule itself
# --------------------------------------------------------------------------

@pytest.mark.parametrize("tiers", REJECTED_PRICE_TIERS)
def test_values_the_sitemap_does_not_count_are_not_a_price(tiers):
    """Strings, nulls, booleans, non-positive, NaN/inf, malformed, legacy only."""
    assert valid_price_values(tiers) == []


@pytest.mark.parametrize("raw", [1, 100, 12.5, 0.5, 10 ** 9])
def test_numeric_positive_price_per_unit_counts(raw):
    assert valid_price_values([{"pricePerUnit": raw}]) == [float(raw)]


def test_only_valid_tiers_survive_a_mixed_list():
    tiers = [
        {"pricePerUnit": 10},
        {"pricePerUnit": "3"},      # string: ignored
        {"price": 50},              # legacy: ignored
        {"pricePerUnit": 0},        # non-positive: ignored
        {"pricePerUnit": 7.5},
    ]
    assert valid_price_values(tiers) == [10.0, 7.5]


def test_missing_and_empty_tier_collections_are_safe():
    assert valid_price_values(None) == []
    assert valid_price_values([]) == []


def test_decimal128_counts_like_the_aggregation_does():
    """``decimal`` is one of the sitemap's NUMERIC_TYPES, so Python must agree.

    Decimal128 is not an ``int``/``float`` instance; before this case was covered
    the aggregation priced the city while ``valid_price_values`` returned nothing.
    """
    assert valid_price_values([{"pricePerUnit": Decimal128("42.5")}]) == [42.5]
    assert valid_price_values([{"pricePerUnit": Decimal128("0")}]) == []
    assert valid_price_values([{"pricePerUnit": Decimal128("-1")}]) == []
    assert valid_price_values([{"pricePerUnit": Decimal128("NaN")}]) == []


def test_an_integer_too_large_for_a_float_is_skipped_not_raised():
    assert valid_price_values([{"pricePerUnit": 10 ** 400}]) == []


# --------------------------------------------------------------------------
# 2. The city page uses that rule, including for `indexEligible`
# --------------------------------------------------------------------------

def test_page_displayed_price_is_the_numeric_tier_not_the_legacy_price():
    payload = asyncio.run(_scenario())
    page = payload["page_current"]

    seeded = [
        tier["pricePerUnit"] for tier in _seed_tiers(CITY_CURRENT)
        if isinstance(tier.get("pricePerUnit"), (int, float))
        and not isinstance(tier.get("pricePerUnit"), bool)
    ]
    assert page["stats"]["minPrice"] == min(seeded)
    assert page["stats"]["maxPrice"] == max(seeded)


def test_page_with_only_uncountable_prices_shows_no_price():
    """Supply exists, but no value the sitemap counts -> no price on the page."""
    payload = asyncio.run(_scenario())
    page = payload["page_strings_only"]

    assert page["stats"]["sellerCount"] == 1          # the city still has supply
    assert page["stats"]["minPrice"] is None
    assert page["stats"]["maxPrice"] is None
    assert payload["seed"].tiers_for(CITY_STRINGS_ONLY)[0]["price"] == 999  # not used


def test_uncountable_prices_do_not_switch_on_price_intent_indexing():
    """The old rule set min_price from `price`/strings and made this True."""
    payload = asyncio.run(_scenario())
    page = payload["page_strings_only_price_intent"]

    assert page["seo"]["indexEligible"] is False
    assert page["stats"]["minPrice"] is None
    # Documented contract: an intent variant of an eligible city is still 200.
    assert page["seo"]["intent"] == "price"


def test_price_intent_indexing_follows_a_real_numeric_price():
    payload = asyncio.run(_scenario())
    page = payload["page_current_price_intent"]

    assert page["stats"]["minPrice"] is not None
    assert page["seo"]["indexEligible"] is True


# --------------------------------------------------------------------------
# 3. The page cannot disagree with the sitemap
# --------------------------------------------------------------------------

def test_displayed_price_exists_exactly_when_the_sitemap_says_price_eligible():
    payload = asyncio.run(_scenario())
    pairs = _pair_by_city(payload)

    checked = 0
    for city, page in payload["pages"].items():
        if page is None:
            continue
        price_eligible = pairs[city]["priceEligible"]
        has_price = page["stats"]["minPrice"] is not None
        assert has_price is price_eligible, (
            f"{city}: page minPrice={page['stats']['minPrice']!r} but sitemap "
            f"priceEligible={price_eligible}"
        )
        assert (page["stats"]["maxPrice"] is not None) is price_eligible
        checked += 1
    assert checked == len(payload["pages"]) > 1


def test_price_intent_index_eligible_matches_sitemap_price_eligible():
    payload = asyncio.run(_scenario())
    pairs = _pair_by_city(payload)

    agra = pairs[CITY_STRINGS_ONLY]
    pune = pairs[CITY_CURRENT]
    assert agra["priceEligible"] is False
    assert pune["priceEligible"] is True
    assert payload["page_strings_only_price_intent"]["seo"]["indexEligible"] is False
    assert payload["page_current_price_intent"]["seo"]["indexEligible"] is True


def test_city_row_min_price_agrees_with_the_page_and_the_numeric_tiers():
    payload = asyncio.run(_scenario())
    rows = {row["city"]: row for row in payload["cities"]}

    for city in (CITY_CURRENT, CITY_NUMERIC):
        expected = min(
            tier["pricePerUnit"] for tier in _seed_tiers(city)
            if isinstance(tier.get("pricePerUnit"), (int, float))
            and not isinstance(tier.get("pricePerUnit"), bool)
        )
        assert rows[city]["minPrice"] == expected
        assert payload["pages"][city]["stats"]["minPrice"] == expected
        assert not math.isnan(rows[city]["minPrice"])

    # The city whose only values are uncountable must expose no minimum at all,
    # not a string, a zero, or the legacy price of 999.
    assert rows[CITY_STRINGS_ONLY]["minPrice"] is None


# --------------------------------------------------------------------------
# 4. Neighbour links: eligibility only, current city excluded, cap five
# --------------------------------------------------------------------------

def test_page_links_eligible_cities_that_are_not_top_cities():
    """The regression: `in TOP_CITIES` dropped a city that does have supply."""
    payload = asyncio.run(_scenario())
    links = payload["page_current"]["internalLinks"]["otherCities"]
    slugs = [row["slug"] for row in links]

    assert CITY_NUMERIC not in TOP_CITIES          # precondition for the test
    assert CITY_CURRENT in TOP_CITIES
    assert len(slugs) == 5, f"expected the five-city cap, got {slugs}"
    assert CITY_CURRENT not in slugs, "the current city must be excluded"


def test_neighbour_links_are_all_eligible_cities_from_the_canonical_source():
    payload = asyncio.run(_scenario())
    links = payload["page_current"]["internalLinks"]["otherCities"]
    eligible = _eligible_city_slugs(payload)

    assert links, "expected neighbour links for a product with seven cities"
    assert {row["slug"] for row in links} <= eligible
    for row in links:
        assert row["url"].endswith(f"/products/{payload['seed'].slug}/in/{row['slug']}")
        assert row["city"] == row["slug"].title()


def test_two_city_product_links_the_non_top_city_and_nothing_else():
    """Deterministic: with the old filter this list was empty."""
    payload = asyncio.run(_scenario())
    links = payload["page_two_city_current"]["internalLinks"]["otherCities"]

    assert CITY_NUMERIC not in TOP_CITIES
    assert [row["slug"] for row in links] == [CITY_NUMERIC]


def test_a_decimal128_price_keeps_page_city_row_and_sitemap_in_agreement():
    """End-to-end parity for the BSON ``decimal`` case the pipeline accepts."""
    from motor.motor_asyncio import AsyncIOMotorClient

    async def run():
        iso_name = DB_NAME + "_" + uuid.uuid4().hex[:8]
        validate_test_target(URL, iso_name)
        tag = "dec-" + uuid.uuid4().hex[:8]
        product = ObjectId()
        seller = ObjectId()
        city = "faridabad"
        client = None
        try:
            client = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
            db = client[iso_name]
            await db.users.insert_one({
                "_id": seller, "tag": tag, "roles": ["seller"], "isActive": True,
                "accountStatus": "active", "status": "active",
                "sellerStatus": "approved", "canLogin": True, "deletedAt": None,
                "profileComplete": True, "isEmailVerified": True,
                "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
                "profile": {"city": city.title(), "businessName": "Decimal Works"},
            })
            await db.products.insert_one({
                "_id": product, "tag": tag, "name": "LED Bulbs",
                "slug": f"{tag}-led-bulbs", "isActive": True,
                "seoValidationStatus": "APPROVED",
            })
            await db.sellerListings.insert_one({
                "_id": ObjectId(), "tag": tag, "productId": product,
                "sellerId": seller, "status": "active", "isActive": True,
                "city": city, "moq": 1,
                "pricingTiers": [{"pricePerUnit": Decimal128("42.5"), "minQty": 1}],
            })

            service = create_city_seo_service(db)
            page = await service.get_city_page_data(f"{tag}-led-bulbs", city)
            rows = await eligible_cities_for_product(db, product)
            pairs = await fetch_eligible_pairs(db, [city], 100)
            return page, rows, pairs
        finally:
            try:
                if client is not None:
                    await client.drop_database(iso_name)
            finally:
                if client is not None:
                    client.close()

    page, rows, pairs = asyncio.run(run())

    assert pairs[0]["priceEligible"] is True
    assert page["stats"]["minPrice"] == 42.5
    assert page["stats"]["minPrice"] == float(rows[0]["minPrice"])


def test_no_fabricated_neighbour_links_are_added():
    payload = asyncio.run(_scenario())
    links = payload["page_two_city_current"]["internalLinks"]["otherCities"]
    eligible = _eligible_city_slugs(payload)

    assert all(row["slug"] in eligible for row in links)
    # Every linked city is one this product actually has eligible supply in.
    assert set(row["slug"] for row in links) == {CITY_NUMERIC}
