"""
P0.4 city-page SEO accuracy — pure-function regression tests (no database).

These exercise the real CitySEOService._build_city_json_ld() output, which
delegates offers to the shared seo_service product helpers. Covered:
- currency: INR-only, USD-only, mixed, missing currency (never assumed INR)
- price: missing price, Request Quote (no numeric price)
- availability: positive stock, zero stock, unknown stock
- eligibility: inactive, deleted (archived), draft listings excluded
- no eligible offers, multiple seller offers, single offer
- P0.3 copy: no unsupported verification claims, no fabricated seller name
"""
import json
import re
import sys as _sys
from pathlib import Path as _Path

_BACKEND = _Path(__file__).resolve().parents[2]
if str(_BACKEND) not in _sys.path:
    _sys.path.insert(0, str(_BACKEND))

from services.city_seo_service import CitySEOService  # noqa: E402

IN_STOCK = "https://schema.org/InStock"
OUT_OF_STOCK = "https://schema.org/OutOfStock"

UNSUPPORTED = re.compile(
    r"verified (suppliers?|manufacturers?|sellers?|buyers?|dealers?)"
    r"|all (sellers|suppliers) undergo|strict verification|pre-verified"
    r"|verified supplier|verified seller",
    re.IGNORECASE,
)

SVC = CitySEOService(db=None)
CITY_URL = "https://www.udyogconnect.in/products/vfd/city/pune"


def _listing(company="Alpha Works", status="active", stock=5, currency="INR",
             price=100.0, **extra):
    """A projected seller listing, shaped like the city aggregation output."""
    item = {
        "companyName": company,
        "status": status,
        "stock": stock,
        "currency": currency,
        "pricingTiers": [{"pricePerUnit": price}] if price is not None else [],
    }
    item.update(extra)
    return item


def _ld(sellers, seller_count=None, min_price=None, max_price=None):
    """Build the real city JSON-LD. Prices mirror get_city_page_data()."""
    prices = [
        float(t["pricePerUnit"])
        for s in sellers
        for t in s.get("pricingTiers", [])
        if t.get("pricePerUnit")
    ]
    if min_price is None and prices:
        min_price = min(prices)
    if max_price is None and prices:
        max_price = max(prices)
    count = seller_count if seller_count is not None else max(len(sellers), 1)
    return SVC._build_city_json_ld(
        product_name="VFD", product_slug="vfd", city_title="Pune",
        city_slug="pune", seller_count=count, min_price=min_price,
        max_price=max_price, category_name=None, sellers=sellers,
        city_page_url=CITY_URL,
    )


def _offers(ld):
    return ld["product"].get("offers")


def _all_text(obj):
    if isinstance(obj, dict):
        return " ".join(_all_text(v) for v in obj.values())
    if isinstance(obj, list):
        return " ".join(_all_text(v) for v in obj)
    return str(obj) if obj is not None else ""


# ---------- currency ----------

def test_inr_only_offers_get_single_currency_and_range():
    ld = _ld([_listing(price=100.0), _listing("B", price=250.0)])
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert offers["priceCurrency"] == "INR"
    assert offers["lowPrice"] == 100.0
    assert offers["highPrice"] == 250.0
    assert offers["offerCount"] == 2


def test_usd_only_offers_are_labelled_usd_not_inr():
    ld = _ld([_listing(currency="USD", price=10.0), _listing("B", currency="USD", price=30.0)])
    offers = _offers(ld)
    assert offers["priceCurrency"] == "USD"
    assert offers["lowPrice"] == 10.0
    assert offers["highPrice"] == 30.0
    assert "INR" not in json.dumps(ld)


def test_mixed_currencies_never_aggregate_prices():
    ld = _ld([_listing(currency="INR", price=100.0), _listing("B", currency="USD", price=2.0)])
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert "lowPrice" not in offers
    assert "highPrice" not in offers
    assert "priceCurrency" not in offers
    currencies = sorted(o["priceCurrency"] for o in offers["offers"])
    assert currencies == ["INR", "USD"]
    pairs = sorted((o["priceCurrency"], o["price"]) for o in offers["offers"])
    assert pairs == [("INR", 100.0), ("USD", 2.0)]


def test_missing_currency_omits_currency_and_range_never_assumes_inr():
    ld = _ld([_listing(currency=None, price=100.0), _listing("B", currency="INR", price=250.0)])
    offers = _offers(ld)
    assert "priceCurrency" not in offers
    assert "lowPrice" not in offers
    assert "highPrice" not in offers
    assert all("priceCurrency" not in o for o in offers["offers"]
               if o.get("price") == 100.0)


def test_single_offer_without_currency_has_no_currency():
    ld = _ld([_listing(currency=None, price=100.0)])
    offer = _offers(ld)
    assert offer["@type"] == "Offer"
    assert offer["price"] == 100.0
    assert "priceCurrency" not in offer
    assert "INR" not in json.dumps(ld)


# ---------- missing price ----------

def test_missing_price_is_not_a_numeric_price():
    ld = _ld([_listing(price=None)])
    offer = _offers(ld)
    assert offer["@type"] == "Offer"
    assert "price" not in offer
    assert "priceSpecification" not in offer
    assert "Request Quote" not in json.dumps(ld)


def test_one_priced_one_unpriced_uses_only_the_priced_offer():
    ld = _ld([_listing(price=100.0), _listing("B", price=None)], seller_count=2)
    offer = _offers(ld)
    assert offer["@type"] == "Offer"
    assert offer["price"] == 100.0


# ---------- availability ----------

def test_positive_stock_is_in_stock():
    ld = _ld([_listing(stock=7)])
    assert _offers(ld)["availability"] == IN_STOCK


def test_zero_stock_is_out_of_stock():
    ld = _ld([_listing(stock=0)])
    assert _offers(ld)["availability"] == OUT_OF_STOCK


def test_unknown_stock_omits_availability():
    listing = _listing()
    del listing["stock"]
    ld = _ld([listing])
    assert "availability" not in _offers(ld)
    assert IN_STOCK not in json.dumps(ld)


def test_no_hardcoded_in_stock_when_all_zero_stock():
    ld = _ld([_listing("A", stock=0), _listing("B", stock=0, price=200.0)])
    assert IN_STOCK not in json.dumps(ld)
    assert _offers(ld)["availability"] == OUT_OF_STOCK


# ---------- eligibility: status, inactive, deleted ----------

def test_inactive_listing_is_excluded_from_offers():
    ld = _ld([_listing("Live", price=100.0), _listing("Off", status="inactive", price=1.0)])
    offers = _offers(ld)
    assert offers["@type"] == "Offer"
    assert offers["price"] == 100.0
    assert "1.0" not in json.dumps(offers)


def test_deleted_listing_archived_is_excluded():
    ld = _ld([_listing("Gone", status="archived", price=1.0)], seller_count=1)
    assert "offers" not in ld["product"]


def test_draft_and_paused_listings_are_not_offered():
    ld = _ld([_listing("D", status="draft", price=5.0), _listing("P", status="paused", price=6.0)],
             seller_count=2)
    assert "offers" not in ld["product"]


def test_no_eligible_offers_emits_no_offers_block():
    ld = _ld([_listing(status="inactive")], seller_count=1)
    assert "offers" not in ld["product"]
    assert IN_STOCK not in json.dumps(ld)


# ---------- multiple seller offers and single offer ----------

def test_multiple_seller_offers_form_aggregate_with_count():
    ld = _ld([_listing("A", price=50.0), _listing("B", price=90.0), _listing("C", price=70.0)])
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert offers["offerCount"] == 3
    assert offers["lowPrice"] == 50.0
    assert offers["highPrice"] == 90.0


def test_single_offer_is_offer_not_aggregate():
    ld = _ld([_listing("Solo", price=42.0)])
    assert _offers(ld)["@type"] == "Offer"
    assert _offers(ld)["price"] == 42.0


# ---------- seller identity and copy (P0.3) ----------

def test_single_priced_offer_does_not_fabricate_seller_name():
    ld = _ld([_listing(company=None, price=100.0)])
    offer = _offers(ld)
    assert "seller" not in offer
    assert "Verified" not in _all_text(ld)


def test_real_company_name_is_used_as_offer_seller():
    ld = _ld([_listing(company="Alpha Works", price=100.0)])
    assert _offers(ld)["seller"] == {"@type": "Organization", "name": "Alpha Works"}


def test_city_json_ld_has_no_unsupported_verification_claims():
    ld = _ld([_listing(company="Alpha", price=100.0)])
    hits = UNSUPPORTED.findall(_all_text(ld))
    assert hits == [], f"unsupported claim(s) in city JSON-LD: {hits}"


def test_city_generated_copy_has_no_unsupported_verification_claims():
    content = SVC.generate_city_seo_content(
        product_name="VFD", city="pune", seller_count=3,
        min_price=100.0, category_name=None,
    )
    hits = UNSUPPORTED.findall(content)
    assert hits == [], f"unsupported claim(s) in city copy: {hits}"


def test_city_product_has_no_placeholder_brand():
    ld = _ld([_listing(price=100.0)])
    assert "brand" not in ld["product"]
    assert "Various Manufacturers" not in json.dumps(ld)
