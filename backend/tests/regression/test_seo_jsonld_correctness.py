"""
P0 SEO correctness — Product JSON-LD offers, availability, brand and seller claims.

Pure-function regression over backend/services/seo_service.py. No database.

Rules locked here (from the SellerListing model: status is the source of
truth; stock is an int >= 0; is_active mirrors status == "active"):
- availability is InStock only for an active listing with positive stock;
  zero stock is OutOfStock; unknown status or stock emits no availability.
- inactive, draft, paused, archived and deleted listings are not offered.
- no hard-coded InStock, no "Verified Supplier", no seller name used as brand
  or manufacturer.
- several priced offers -> AggregateOffer; one -> Offer; no numeric price ->
  Offer with no price (Request Quote is never a numeric price).
- priceCurrency is emitted only when the listing currency is stated.
"""
import os as _os
import sys as _sys

_BACKEND = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "..")
_sys.path.insert(0, _BACKEND)

from services.seo_service import seo_service

SITE = seo_service.SITE_URL
SLUG = "vfd-vfd-plc-hmi-control-equipments-supplier-india"
IN_STOCK = "https://schema.org/InStock"
OUT_OF_STOCK = "https://schema.org/OutOfStock"


def _product(**extra):
    p = {"name": "VFD", "slug": SLUG, "images": ["https://img.example/vfd.jpg"]}
    p.update(extra)
    return p


def _listing(**extra):
    """A seller listing as the server projection now supplies it."""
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


# ---------- no sellers ----------

def test_no_seller_listings_emits_no_offers_and_no_availability():
    ld = seo_service.generate_json_ld(_product(), [], "Drives")
    assert "offers" not in ld
    assert "InStock" not in str(ld)
    assert "OutOfStock" not in str(ld)
    assert "priceCurrency" not in str(ld)


def test_no_seller_listings_has_no_brand_or_manufacturer():
    ld = seo_service.generate_json_ld(_product(), [], "Drives")
    assert "brand" not in ld
    assert "manufacturer" not in ld


# ---------- single listing availability ----------

def test_one_active_listing_positive_stock_is_in_stock():
    ld = seo_service.generate_json_ld(_product(), [_listing(stock=3)], "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "Offer"
    assert offers["availability"] == IN_STOCK
    assert offers["price"] == 500.0
    assert offers["priceCurrency"] == "INR"
    assert offers["seller"]["name"] == "Acme Traders"


def test_one_active_listing_zero_stock_is_out_of_stock():
    ld = seo_service.generate_json_ld(_product(), [_listing(stock=0)], "Drives")
    assert _offers(ld)["availability"] == OUT_OF_STOCK


def test_listing_with_unknown_stock_has_no_availability():
    listing = _listing()
    del listing["stock"]
    ld = seo_service.generate_json_ld(_product(), [listing], "Drives")
    assert "availability" not in _offers(ld)
    assert "InStock" not in str(ld)


def test_listing_with_non_integer_stock_is_not_in_stock():
    ld = seo_service.generate_json_ld(_product(), [_listing(stock="12")], "Drives")
    assert "availability" not in _offers(ld)


def test_listing_with_bool_stock_is_not_treated_as_integer():
    ld = seo_service.generate_json_ld(_product(), [_listing(stock=True)], "Drives")
    assert "availability" not in _offers(ld)


def test_listing_with_unknown_status_is_not_offered_as_in_stock():
    listing = _listing()
    del listing["status"]
    ld = seo_service.generate_json_ld(_product(), [listing], "Drives")
    assert "offers" not in ld
    assert "InStock" not in str(ld)


# ---------- inactive / deleted / unavailable listings ----------

def test_inactive_listing_is_not_in_stock():
    ld = seo_service.generate_json_ld(_product(), [_listing(status="inactive")], "Drives")
    assert "offers" not in ld
    assert "InStock" not in str(ld)


def test_draft_paused_archived_listings_are_not_in_stock():
    for status in ("draft", "paused", "archived"):
        ld = seo_service.generate_json_ld(_product(), [_listing(status=status)], "Drives")
        assert "offers" not in ld, status
        assert "InStock" not in str(ld), status


def test_deleted_listing_is_absent_from_sellers_so_no_offer_claim():
    # Deleted listings are hard-deleted and the server pipeline never
    # passes them in. An empty seller list must make no availability claim.
    ld = seo_service.generate_json_ld(_product(), [], "Drives")
    assert "offers" not in ld
    assert "InStock" not in str(ld)


def test_inactive_listing_does_not_count_as_stock_for_aggregate():
    ld = seo_service.generate_json_ld(
        _product(),
        [_listing(stock=5), _listing(status="inactive", companyName="Other", stock=9)],
        "Drives",
    )
    # Only one listing is active and in stock: the aggregate is a single Offer.
    offers = _offers(ld)
    assert offers["@type"] == "Offer"
    assert offers["availability"] == IN_STOCK


# ---------- multiple sellers ----------

def test_multiple_sellers_different_prices_use_aggregate_offer():
    sellers = [
        _listing(companyName="A", pricingTiers=[{"pricePerUnit": 900.0}], lowestPrice=900.0),
        _listing(companyName="B", pricingTiers=[{"pricePerUnit": 450.5}], lowestPrice=450.5),
        _listing(companyName="C", pricingTiers=[{"pricePerUnit": 700.0}], lowestPrice=700.0),
    ]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "AggregateOffer"
    assert offers["lowPrice"] == 450.5
    assert offers["highPrice"] == 900.0
    assert offers["offerCount"] == 3
    assert offers["availability"] == IN_STOCK
    assert offers["priceCurrency"] == "INR"
    assert "seller" not in offers  # no fabricated single seller on an aggregate


def test_aggregate_availability_is_in_stock_if_any_offer_in_stock():
    sellers = [_listing(companyName="A", stock=0), _listing(companyName="B", stock=4)]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert _offers(ld)["availability"] == IN_STOCK


def test_aggregate_all_out_of_stock_is_out_of_stock():
    sellers = [_listing(companyName="A", stock=0), _listing(companyName="B", stock=0)]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert _offers(ld)["@type"] == "AggregateOffer"
    assert _offers(ld)["availability"] == OUT_OF_STOCK


def test_aggregate_offer_count_counts_only_priced_offers():
    sellers = [
        _listing(companyName="A", pricingTiers=[{"pricePerUnit": 100.0}], lowestPrice=100.0),
        _listing(companyName="B", pricingTiers=[], lowestPrice=None, stock=2),
    ]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    # One priced offer -> single Offer, not an AggregateOffer over a fake price.
    assert offers["@type"] == "Offer"
    assert offers["price"] == 100.0


# ---------- request quote ----------

def test_request_quote_has_no_numeric_price():
    sellers = [_listing(companyName="A", pricingTiers=[], lowestPrice=None, stock=3)]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    offers = _offers(ld)
    assert offers["@type"] == "Offer"
    assert "price" not in offers
    assert "priceSpecification" not in offers
    assert "Request Quote" not in str(offers)
    assert offers["availability"] == IN_STOCK


def test_no_numeric_price_emits_no_price_specification_with_text():
    sellers = [_listing(companyName="A", pricingTiers=[], lowestPrice=None, stock=1)]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert "priceSpecification" not in ld["offers"]
    assert "Request Quote" not in str(ld)


def test_zero_or_negative_price_is_not_a_price():
    sellers = [_listing(companyName="A", pricingTiers=[{"pricePerUnit": 0}], lowestPrice=-5)]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert "price" not in _offers(ld)


# ---------- brand / manufacturer / seller claims ----------

def test_missing_manufacturer_emits_no_brand_or_manufacturer():
    ld = seo_service.generate_json_ld(_product(), [_listing(companyName="Acme")], "Drives")
    assert "brand" not in ld
    assert "manufacturer" not in ld


def test_seller_company_name_is_never_brand_or_manufacturer():
    ld = seo_service.generate_json_ld(_product(), [_listing(companyName="Acme Traders")], "Drives")
    assert "Acme Traders" not in str(ld.get("brand", ""))
    assert "Acme Traders" not in str(ld.get("manufacturer", ""))


def test_actual_manufacturer_is_used_when_set():
    ld = seo_service.generate_json_ld(
        _product(manufacturer="Delta Electronics"), [_listing()], "Drives"
    )
    assert ld["brand"] == {"@type": "Brand", "name": "Delta Electronics"}
    assert ld["manufacturer"] == {"@type": "Organization", "name": "Delta Electronics"}


def test_unverified_seller_is_not_called_verified_supplier():
    ld = seo_service.generate_json_ld(_product(), [_listing(sellerVerified=False)], "Drives")
    assert "Verified Supplier" not in str(ld)
    assert "Verified" not in str(_offers(ld)["seller"])


def test_no_verified_supplier_claim_for_multi_seller_aggregate():
    sellers = [_listing(companyName="A"), _listing(companyName="B", pricingTiers=[{"pricePerUnit": 9.0}])]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert "Verified" not in str(ld)


# ---------- currency and stock information ----------

def test_missing_currency_omits_price_currency_not_assumed_inr():
    listing = _listing()
    del listing["currency"]
    ld = seo_service.generate_json_ld(_product(), [listing], "Drives")
    offers = _offers(ld)
    assert offers["price"] == 500.0
    assert "priceCurrency" not in offers


def test_mixed_currency_omits_price_currency():
    sellers = [
        _listing(companyName="A", currency="INR", pricingTiers=[{"pricePerUnit": 10.0}]),
        _listing(companyName="B", currency="USD", pricingTiers=[{"pricePerUnit": 12.0}]),
    ]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert "priceCurrency" not in _offers(ld)


def test_partially_stated_currency_omits_price_currency():
    sellers = [
        _listing(companyName="A", currency="INR", pricingTiers=[{"pricePerUnit": 10.0}]),
        _listing(companyName="B", pricingTiers=[{"pricePerUnit": 12.0}]),
    ]
    del sellers[1]["currency"]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert "priceCurrency" not in _offers(ld)


def test_missing_stock_information_on_some_listings_does_not_block_others():
    sellers = [
        _listing(companyName="A", stock=4),
        _listing(companyName="B", pricingTiers=[{"pricePerUnit": 1.0}]),
    ]
    del sellers[1]["stock"]
    ld = seo_service.generate_json_ld(_product(), sellers, "Drives")
    assert _offers(ld)["availability"] == IN_STOCK


# ---------- structural validity and preservation ----------

def test_product_json_ld_is_valid_and_keeps_core_fields():
    ld = seo_service.generate_json_ld(_product(), [_listing()], "Drives")
    assert ld["@context"] == "https://schema.org"
    assert ld["@type"] == "Product"
    assert ld["name"] == "VFD"
    assert ld["url"] == f"{SITE}/products/{SLUG}"
    assert ld["category"] == "Drives"
    assert ld["image"] == ["https://img.example/vfd.jpg"]
    assert isinstance(ld["description"], str) and ld["description"]


def test_no_invented_fields_for_unknown_data():
    ld = seo_service.generate_json_ld(_product(), [], None)
    assert ld["category"] == "Industrial Products"
    assert "aggregateRating" not in ld
    assert "review" not in ld
    assert "sku" not in ld
    assert "gtin" not in ld


def test_breadcrumb_json_ld_is_unchanged_in_shape():
    bc = seo_service.generate_breadcrumb_json_ld("VFD", SLUG, "Drives", "drives")
    assert bc["@type"] == "BreadcrumbList"
    assert bc["itemListElement"][-1]["item"] == f"{SITE}/products/{SLUG}"
