"""
Public reader vs seller-owned catalog views — access and publication contract.

- Public buyer views (seller catalog, city pages) show only PUBLICLY ELIGIBLE supply.
  They apply the central product visibility stage and the publication predicates.
- The seller-owned listing view (GET /seller/listings) shows the seller's OWN listings
  regardless of public eligibility, but only to an authenticated, verified seller and only
  for that seller's own records (owner-scoped query).

Pure tests (no database): inspect the real pipeline builders and route source.
"""
import os
import re
import sys

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)

from services import publication_eligibility as pe  # noqa: E402
from routers import seller_catalog_router as scr  # noqa: E402


def _flat(obj) -> str:
    return repr(obj)


# ----------------------------------------------------------- public: seller catalog

def test_public_seller_catalog_stages_apply_product_visibility():
    from bson import ObjectId
    stages = scr._public_listing_stages(ObjectId())
    text = _flat(stages)
    # The public stage (SEO approved, not deleted/deactivated) must be applied.
    assert _flat(pe.product_visibility_stage("product")) in text


def test_public_seller_catalog_requires_active_listing():
    from bson import ObjectId
    first = scr._public_listing_stages(ObjectId())[0]
    assert first["$match"]["status"] == "active"
    assert first["$match"]["isActive"] is True


def test_public_seller_catalog_gates_seller_at_route_level():
    """The storefront gate is the public predicate (gst.verified), not authorization."""
    src = open(os.path.join(_BACKEND, "routers", "seller_catalog_router.py"), encoding="utf-8").read()
    assert "seller_is_publicly_visible(seller)" in src
    assert "seller_is_publishable(seller)" not in src, (
        "governance flags must not gate the public storefront"
    )
    assert "Seller not found" in src


# ----------------------------------------------------------- public: city pages

def test_city_eligibility_uses_central_publication_predicates():
    src = open(os.path.join(_BACKEND, "services", "city_seo_service.py"), encoding="utf-8").read()
    assert "publishable_seller_match" in src
    # The seller rule comes ONLY from the central helper. A local pre-filter on the
    # same fields would drift from the policy (and was removed in P0).
    assert 'seller.accountStatus' not in src
    assert 'seller.sellerStatus' not in src


def test_city_page_product_lookup_is_publicly_visible_only():
    src = open(os.path.join(_BACKEND, "services", "city_seo_service.py"), encoding="utf-8").read()
    assert "with_product_visibility" in src
    # The category SEO version is not a public visibility condition.
    assert "product_is_category_current" not in src


def test_city_page_returns_none_without_eligible_supply():
    src = open(os.path.join(_BACKEND, "services", "city_seo_service.py"), encoding="utf-8").read()
    assert "if not is_eligible or seller_count <= 0:" in src
    assert "return None" in src


# ------------------------------------------------ seller-owned: /seller/listings

def _route_source_of_get_my_listings() -> str:
    src = open(os.path.join(_BACKEND, "seller_products.py"), encoding="utf-8").read()
    start = src.index("async def get_my_listings(")
    end = src.index("@router.", start + 1)
    return src[start:end]


def test_seller_listings_are_owner_scoped():
    body = _route_source_of_get_my_listings()
    assert 'query = {"sellerId": seller_oid}' in body


def test_seller_listings_require_verified_seller_auth():
    body = _route_source_of_get_my_listings()
    # The handler's own signature must depend on a seller-side admission guard.
    #
    # `require_verified_seller` admits an employee only via `manage_listings` or
    # `manage_inventory` - both the inventory **edit** bit - which made seller
    # reads demand write authority. Reads now use `require_seller_account`, which
    # keeps every gate that dependency applies (role, employee lifecycle, employer
    # eligibility, deleted account) and drops only the permission clause, because
    # the route then asks `_resolve_actor_scope` for `view_listings`. The intent of
    # this test - no unauthenticated or non-seller access - is unchanged; writers
    # still use `require_verified_seller` (pinned separately below).
    assert "seller: dict = Depends(require_seller_account)" in body
    assert "_resolve_actor_scope(seller, \"view_listings\")" in body


def test_seller_writes_still_require_verified_seller_admission():
    """The write admission bar is unchanged: publishing still uses the
    permission-gated `require_verified_seller` dependency."""
    src = open(os.path.join(_BACKEND, "seller_products.py"), encoding="utf-8").read()
    start = src.index("async def publish_listing(")
    end = src.index("@router.", start + 1)
    body = src[start:end]
    assert "seller: dict = Depends(require_verified_seller)" in body
    assert "_resolve_actor_scope(seller, \"manage_listings\")" in body


def test_seller_listings_do_not_apply_public_product_visibility():
    # The owner's own view must not hide unpublished listings: no public visibility stage.
    body = _route_source_of_get_my_listings()
    assert "with_product_visibility" not in body
    assert "product_visibility_stage" not in body
    assert "seller_is_publishable" not in body


def test_seller_scope_is_never_widened_to_other_sellers():
    body = _route_source_of_get_my_listings()
    # Only the authenticated seller's own id is used; no client-supplied seller id.
    assert "sellerId" in body
    assert not re.search(r"sellerId.*Query\(", body)
