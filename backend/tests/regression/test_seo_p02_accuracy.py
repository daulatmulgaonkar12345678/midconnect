"""
P0.2 SEO accuracy corrections — regression tests. Pure functions, no database.

Covers:
- mixed-currency AggregateOffer never computes lowPrice/highPrice across
  currencies; each offer keeps its own currency; nothing is converted.
- seller identity is never invented: no "Verified Seller" / "Seller"
  placeholder; a seller name appears only when a valid business name exists.
- generated SEO copy carries no unsupported verification claims.
- listing activity: is_active is canonical and mirrors status, isActive is a
  compatibility mirror written in step (documented precedence).
"""
import ast
import os as _os
import re
import sys as _sys

_BACKEND = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)

from services.seo_service import seo_service

SLUG = "vfd-vfd-plc-hmi-control-equipments-supplier-india"
IN_STOCK = "https://schema.org/InStock"
OUT_OF_STOCK = "https://schema.org/OutOfStock"
UNSUPPORTED_CLAIMS = re.compile(
    r"verified (suppliers?|manufacturers?|sellers?|buyers?|dealers?)"
    r"|all (sellers|suppliers) undergo|strict verification|verified supplier|verified manufacturer",
    re.IGNORECASE,
)


def _product(**extra):
    p = {"name": "VFD", "slug": SLUG, "images": ["https://img.example/vfd.jpg"]}
    p.update(extra)
    return p


def _listing(**extra):
    s = {
        "companyName": "Acme Traders",
        "status": "active",
        "stock": 10,
        "currency": "INR",
        "pricingTiers": [{"pricePerUnit": 500.0}],
        "lowestPrice": 500.0,
        "sellerVerified": False,
    }
    s.update(extra)
    return s


def _offers(ld):
    return ld.get("offers")


def _priced(name, price, currency="INR", **extra):
    return _listing(companyName=name, currency=currency,
                    pricingTiers=[{"pricePerUnit": price}], lowestPrice=price, **extra)


# ---------- 1. mixed-currency AggregateOffer ----------

def test_two_inr_offers_aggregate_with_range_and_currency():
    ld = seo_service.generate_json_ld(_product(), [_priced("A", 100.0), _priced("B", 250.0)], "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert offers["lowPrice"] == 100.0
    assert offers["highPrice"] == 250.0
    assert offers["offerCount"] == 2
    assert offers["priceCurrency"] == "INR"
    assert "offers" not in offers


def test_two_usd_offers_aggregate_with_range_and_currency():
    ld = seo_service.generate_json_ld(
        _product(), [_priced("A", 10.0, "USD"), _priced("B", 30.0, "USD")], "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert offers["lowPrice"] == 10.0
    assert offers["highPrice"] == 30.0
    assert offers["priceCurrency"] == "USD"


def test_inr_and_usd_mixed_omits_range_and_keeps_each_offer_currency():
    sellers = [
        _priced("A", 1000.0, "INR"),
        _priced("B", 12.0, "USD"),
    ]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert "lowPrice" not in offers
    assert "highPrice" not in offers
    assert "priceCurrency" not in offers
    assert offers["offerCount"] == 2
    individual = offers["offers"]
    assert len(individual) == 2
    by_seller = {o["seller"]["name"]: o for o in individual}
    assert by_seller["A"]["price"] == 1000.0 and by_seller["A"]["priceCurrency"] == "INR"
    assert by_seller["B"]["price"] == 12.0 and by_seller["B"]["priceCurrency"] == "USD"


def test_mixed_currency_never_converts_prices():
    # 1000 INR and 12 USD must not be compared or converted into one range.
    sellers = [_priced("A", 1000.0, "INR"), _priced("B", 12.0, "USD")]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    text = str(_offers(ld))
    assert "lowPrice" not in text and "highPrice" not in text
    prices = sorted(o["price"] for o in _offers(ld)["offers"])
    assert prices == [12.0, 1000.0]


def test_missing_currency_on_one_priced_offer_omits_range():
    sellers = [_priced("A", 100.0, "INR"), _priced("B", 200.0)]
    del sellers[1]["currency"]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert "lowPrice" not in offers and "highPrice" not in offers
    assert "priceCurrency" not in offers
    assert len(offers["offers"]) == 2
    assert offers["offers"][0]["priceCurrency"] == "INR"
    assert "priceCurrency" not in offers["offers"][1]


def test_missing_currency_on_all_offers_is_not_assumed_inr():
    sellers = [_priced("A", 100.0), _priced("B", 200.0)]
    for s in sellers:
        del s["currency"]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    assert "lowPrice" not in offers and "highPrice" not in offers
    assert "priceCurrency" not in offers
    assert all("priceCurrency" not in o for o in offers["offers"])


def test_missing_price_is_not_counted_in_aggregate_range():
    sellers = [_priced("A", 100.0), _listing(companyName="B", pricingTiers=[], lowestPrice=None),
               _priced("C", 300.0)]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    assert offers["lowPrice"] == 100.0
    assert offers["highPrice"] == 300.0
    assert offers["offerCount"] == 2  # only priced offers counted


def test_request_quote_has_no_numeric_price_or_range():
    sellers = [_listing(companyName="A", pricingTiers=[], lowestPrice=None),
               _listing(companyName="B", pricingTiers=[], lowestPrice=None)]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "Offer"
    assert "price" not in offers
    assert "lowPrice" not in offers and "highPrice" not in offers


def test_zero_offers_emits_no_offers_field():
    ld = seo_service.generate_json_ld(_product(), [], "Drives")
    assert "offers" not in ld


def test_single_offer_is_plain_offer_with_currency():
    ld = seo_service.generate_json_ld(_product(), [_priced("A", 500.0, "USD")], "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "Offer"
    assert offers["price"] == 500.0
    assert offers["priceCurrency"] == "USD"
    assert "lowPrice" not in offers


# ---------- 2. seller identity is never fabricated ----------

def test_missing_business_name_omits_seller_not_verified_seller():
    listing = _listing()
    del listing["companyName"]
    ld = seo_service.generate_json_ld(_product(), [listing], "Drives")
    offers = _offers(ld)
    assert "seller" not in offers
    assert "Verified Seller" not in str(ld)
    assert "Seller" not in str(offers)


def test_blank_business_name_omits_seller():
    ld = seo_service.generate_json_ld(_product(), [_listing(companyName="   ")], "Drives")
    assert "seller" not in _offers(ld)


def test_null_business_name_omits_seller():
    ld = seo_service.generate_json_ld(_product(), [_listing(companyName=None)], "Drives")
    assert "seller" not in _offers(ld)


def test_present_business_name_is_used_as_seller():
    ld = seo_service.generate_json_ld(_product(), [_listing(companyName="  Acme Traders  ")], "Drives")
    assert _offers(ld)["seller"] == {"@type": "Organization", "name": "Acme Traders"}


def test_missing_name_is_not_replaced_by_manufacturer_brand():
    listing = _listing()
    del listing["companyName"]
    ld = seo_service.generate_json_ld(_product(manufacturer="Siemens"), [listing], "Drives")
    assert "seller" not in _offers(ld)
    assert _offers(ld).get("seller") is None
    assert ld["brand"]["name"] == "Siemens"


def test_mixed_currency_individual_offers_omit_missing_seller_name():
    a = _priced("A", 10.0, "INR")
    b = _priced("B", 20.0, "USD")
    del b["companyName"]
    ld = seo_service.generate_json_ld(_product(), [a, b], "Drives")
    by_price = {o["price"]: o for o in _offers(ld)["offers"]}
    assert by_price[10.0]["seller"]["name"] == "A"
    assert "seller" not in by_price[20.0]


def test_single_offer_without_name_has_no_seller_key():
    listing = _listing()
    del listing["companyName"]
    ld = seo_service.generate_json_ld(_product(), [listing], "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "Offer"
    assert "seller" not in offers


# ---------- 3. unsupported verification copy is removed ----------

def _all_generated_copy():
    texts = []
    texts.append(seo_service.generate_seo_title("VFD", "Drives", None) or "")
    texts.append(seo_service.generate_seo_description("VFD", "Drives", 0) or "")
    texts.append(seo_service.generate_seo_content(
        "VFD Drive", "Electrical Equipment", None, None, 3, ["Pune", "Mumbai", "Delhi"], 500.0, 900.0))
    texts.append(seo_service.generate_seo_content("VFD", "Drives", None, None, 0, None, None, None))
    texts.append(str(seo_service.generate_json_ld(_product(), [_listing()], "Drives")))
    texts.append(str(seo_service.generate_json_ld(_product(), [], "Drives")))
    return "\n".join(str(t) for t in texts)


def test_generated_seo_copy_has_no_unsupported_verification_claims():
    copy = _all_generated_copy()
    hits = UNSUPPORTED_CLAIMS.findall(copy)
    assert hits == [], f"unsupported verification claim(s) in generated copy: {hits}"


def test_generated_title_has_no_verified_suppliers_phrase():
    title = seo_service.generate_seo_title("VFD", "Drives", None)
    assert "Verified" not in title


def test_generated_description_has_no_verified_phrase():
    desc = seo_service.generate_seo_description("VFD", "Drives", 0)
    assert "verified" not in desc.lower()


def test_generated_content_has_no_strict_verification_guarantee():
    content = seo_service.generate_seo_content("VFD", "Drives", None, None, 2, None, None, None)
    assert "strict verification" not in content.lower()
    assert "undergo" not in content.lower()


# ---------- 4. listing activity field precedence ----------

def _seller_products_source():
    path = _os.path.join(_BACKEND, "seller_products.py")
    return open(path, encoding="utf-8").read()


def _listing_set_dicts():
    """Keys of each literal $set dict that writes listing status.

    Restricted to $set values of sellerListings update calls, so manufacturer
    or other lookup queries that happen to carry status/isActive are ignored.
    """
    tree = ast.parse(_seller_products_source())
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr in ("update_one", "update_many")):
            continue
        target = func.value
        if not (isinstance(target, ast.Attribute) and target.attr == "sellerListings"):
            continue
        for arg in node.args:
            if not isinstance(arg, ast.Dict):
                continue
            for k, v in zip(arg.keys, arg.values):
                if isinstance(k, ast.Constant) and k.value == "$set" and isinstance(v, ast.Dict):
                    keys = [kk.value for kk in v.keys if isinstance(kk, ast.Constant)]
                    if "status" in keys:
                        found.append(keys)
    return found


def test_every_listing_status_write_sets_both_activity_fields():
    sets = _listing_set_dicts()
    assert sets, "expected lifecycle $set dicts in seller_products.py"
    for keys in sets:
        assert "is_active" in keys, f"canonical is_active missing from: {keys}"
        assert "isActive" in keys, f"compatibility isActive missing from: {keys}"


def test_model_declares_is_active_as_canonical_field():
    src = open(_os.path.join(_BACKEND, "models", "seller_listing.py"), encoding="utf-8").read()
    assert 'is_active: bool = Field(False, alias="is_active")' in src
    assert "isActive is a" in src  # precedence documented in the model


def test_model_derives_is_active_from_status():
    from models.seller_listing import SellerListingBase
    for status in ("active", "paused", "draft", "archived", "inactive"):
        listing = SellerListingBase(status=status, is_active=not (status == "active"))
        assert listing.is_active == (status == "active"), status


# ---------- 4b. listing lifecycle through the real repository (no DB) ----------

import asyncio  # noqa: E402
import copy  # noqa: E402
from bson import ObjectId  # noqa: E402


class _FakeCollection:
    """Minimal in-memory stand-in for the subset of Motor used by the repository.

    It implements only find_one, find_one_and_update and insert_one, applying
    $set exactly, so the repository's own write logic is what is under test.
    """

    def __init__(self):
        self.docs = []

    @staticmethod
    def _match(doc, query):
        return all(doc.get(k) == v for k, v in query.items() if not isinstance(v, dict))

    async def insert_one(self, doc):
        self.docs.append(copy.deepcopy(doc))

    async def find_one(self, query):
        for d in self.docs:
            if self._match(d, query):
                return copy.deepcopy(d)
        return None

    async def find_one_and_update(self, query, update, return_document=False):
        for d in self.docs:
            if self._match(d, query):
                d.update(copy.deepcopy(update.get("$set", {})))
                return copy.deepcopy(d) if return_document else None
        return None


class _FakeDB:
    def __init__(self):
        self.seller_listings = _FakeCollection()


def _repo_with(doc):
    from repositories.seller_listing_repository import SellerListingRepository

    db = _FakeDB()
    db.seller_listings.docs.append(doc)
    return SellerListingRepository(db), doc["_id"]


def _seed(status, is_active):
    return {
        "_id": ObjectId(),
        "sellerId": ObjectId(),
        "productId": ObjectId(),
        "categoryId": ObjectId(),
        "status": status,
        "is_active": is_active,
        "stock": 5,
        "moq": 1,
    }


def test_repository_update_status_active_sets_is_active_true():
    repo, oid = _repo_with(_seed("draft", False))
    asyncio.run(repo.update(str(oid), {"status": "active"}))
    stored = asyncio.run(repo.collection.find_one({"_id": oid}))
    assert stored["status"] == "active"
    assert stored["is_active"] is True


def test_repository_update_status_inactive_sets_is_active_false():
    repo, oid = _repo_with(_seed("active", True))
    asyncio.run(repo.update(str(oid), {"status": "inactive"}))
    stored = asyncio.run(repo.collection.find_one({"_id": oid}))
    assert stored["status"] == "inactive"
    assert stored["is_active"] is False


def test_repository_toggle_activates_then_deactivates():
    repo, oid = _repo_with(_seed("inactive", False))
    asyncio.run(repo.toggle_status(str(oid)))
    after_activate = asyncio.run(repo.collection.find_one({"_id": oid}))
    assert after_activate["status"] == "active" and after_activate["is_active"] is True

    asyncio.run(repo.toggle_status(str(oid)))
    after_deactivate = asyncio.run(repo.collection.find_one({"_id": oid}))
    assert after_deactivate["status"] == "inactive" and after_deactivate["is_active"] is False


def test_repository_never_leaves_is_active_out_of_step_with_status():
    repo, oid = _repo_with(_seed("draft", False))
    for target in ("active", "paused", "active", "archived", "inactive"):
        asyncio.run(repo.update(str(oid), {"status": target}))
        stored = asyncio.run(repo.collection.find_one({"_id": oid}))
        assert stored["is_active"] == (stored["status"] == "active"), target


def test_repository_update_without_status_keeps_is_active():
    repo, oid = _repo_with(_seed("active", True))
    asyncio.run(repo.update(str(oid), {"stock": 9}))
    stored = asyncio.run(repo.collection.find_one({"_id": oid}))
    assert stored["is_active"] is True and stored["stock"] == 9
