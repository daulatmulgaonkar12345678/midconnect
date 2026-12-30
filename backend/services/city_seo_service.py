"""
CITY SEO SERVICE
================
City-based SEO page generation and management.

Enterprise Rule:
City page only exists if sellers exist in that city.

This service:
1. Validates city page eligibility
2. Generates city-specific SEO content
3. Provides city page data
"""

import re
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple
from bson import ObjectId

from services.seller_city import normalize_city as canonical_city, seller_city_expr
from services.publication_eligibility import publishable_seller_match
from services.city_eligibility_service import (
    city_intent_eligibility,
    eligible_cities_for_product,
    valid_price_values,
)

logger = logging.getLogger("city_seo_service")


class CitySEOService:
    """
    City-based SEO page service.
    
    Creates city pages only when:
    1. Product has active sellers in that city
    2. Sufficient search demand (optional)
    
    URL Pattern:
    /products/{product-slug}/{city-slug}
    
    Example:
    /products/industrial-motor-supplier-india/mumbai
    """
    
    SITE_URL = "https://udyogconnect.in"
    
    # Major cities for SEO
    MAJOR_CITIES = [
        "Mumbai", "Delhi", "Bangalore", "Chennai", "Kolkata", "Hyderabad",
        "Pune", "Ahmedabad", "Surat", "Jaipur", "Lucknow", "Kanpur",
        "Nagpur", "Indore", "Thane", "Bhopal", "Visakhapatnam", "Vadodara",
        "Coimbatore", "Ludhiana", "Rajkot", "Faridabad", "Ghaziabad"
    ]
    
    def __init__(self, db):
        self.db = db
    
    @staticmethod
    def normalize_city(city: str) -> str:
        """Normalize city name for matching."""
        if not city:
            return ""
        return city.lower().strip()
    
    @staticmethod
    def generate_city_slug(city: str) -> str:
        """Generate SEO-friendly city slug."""
        if not city:
            return ""
        slug = city.lower().strip()
        slug = re.sub(r'[^a-z0-9\s]', '', slug)
        slug = re.sub(r'\s+', '-', slug)
        return slug.strip('-')
    
    async def check_city_page_eligibility(
        self,
        product_id: ObjectId,
        city: str
    ) -> Tuple[bool, int]:
        """
        Check if a city page has eligible supply for this product.
        Counts DISTINCT eligible sellers using the approved Phase 1 seller
        rules: excludes deleted / deactivated / suspended / banned seller
        accounts and drops listings without a live seller document.
        
        Returns:
            (is_eligible, seller_count)
        """
        normalized_city = self.normalize_city(city)
        
        if not normalized_city:
            return False, 0
        
        # Count DISTINCT eligible sellers in this city via user profile,
        # applying the approved Phase 1 seller rules so the page count can
        # never contradict the sitemap eligibility service.
        pipeline = [
            {"$match": {"productId": product_id, "status": "active", "isActive": True}},
            {"$lookup": {
                "from": "users",
                "localField": "sellerId",
                "foreignField": "_id",
                "as": "seller"
            }},
            {"$unwind": "$seller"},  # inner join: listings without a seller doc are dropped
            # Central seller policy (services.publication_eligibility): the full
            # nine-condition public seller rule, not GST alone. Governance blocks
            # (banned/suspended) are one of those nine conditions.
            {"$match": publishable_seller_match("seller")},
            # Canonical seller city (profile.city, top-level fallback).
            {"$addFields": {"_sellerCity": seller_city_expr("$seller")}},
            {"$match": {"_sellerCity": normalized_city}},
            {"$group": {"_id": "$sellerId"}},
            {"$count": "total"}
        ]
        result = await self.db.sellerListings.aggregate(pipeline).to_list(1)
        seller_count = result[0]["total"] if result else 0
        
        # City page eligible if at least 1 seller
        return seller_count > 0, seller_count
    
    async def get_city_page_data(
        self,
        product_slug: str,
        city: str,
        intent: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Get data for city-specific product page.
        
        Returns None if city page should not exist.
        """
        normalized_city = self.normalize_city(city)
        city_slug = self.generate_city_slug(city)
        
        # Get product (publication policy: only the product record must exist; SEO and
        # lifecycle fields do not restrict public visibility)
        from services.publication_eligibility import with_product_visibility
        product = await self.db.products.find_one(
            with_product_visibility({"slug": product_slug}),
            {
                "_id": 1,
                "name": 1,
                "slug": 1,
                "categoryId": 1,
                "categoryName": 1,
                "seoCategoryVersion": 1,
                "seoTitle": 1,
                "seoDescription": 1
            }
        )
        
        if not product:
            return None
        
        # B4: a city page without eligible supply must not exist — it would force
        # misleading "0 Verified Suppliers" claims. Return None so the route 404s
        # (and the pair stays out of the sitemap, matching Phase 1 eligibility).
        # Pages with real seller availability keep rendering unchanged.
        is_eligible, seller_count = await self.check_city_page_eligibility(
            product["_id"], city
        )
        if not is_eligible or seller_count <= 0:
            return None
        
        # Get city-specific sellers. Public eligibility is the nine-condition
        # rule, so every displayed card is a counted eligible seller.
        sellers = await self.db.sellerListings.aggregate([
            {"$match": {
                "productId": product["_id"],
                "status": "active",
                "isActive": True
            }},
            {"$lookup": {
                "from": "users",
                "localField": "sellerId",
                "foreignField": "_id",
                "as": "seller"
            }},
            {"$unwind": "$seller"},
            # Central seller policy: the nine public conditions.
            {"$match": publishable_seller_match("seller")},
            {"$addFields": {"_sellerCity": seller_city_expr("$seller")}},
            {"$match": {"_sellerCity": normalized_city}},
            {"$project": {
                "_id": 1,
                "sellerId": 1,
                "pricingTiers": 1,
                "moq": 1,
                "leadTime": 1,
                "stock": 1,
                "status": 1,
                "currency": 1,
                "images": {"$slice": ["$images", 2]},
                "companyName": {"$ifNull": ["$seller.profile.businessName", None]},
                "city": "$_sellerCity",
                "badgeType": {"$ifNull": ["$seller.badgeType", "none"]},
                "listingId": {"$toString": "$_id"}
            }},
            {"$limit": 50}
        ]).to_list(50)
        
        # Convert ObjectIds to strings in sellers
        for s in sellers:
            if "_id" in s:
                s["_id"] = str(s["_id"])
            if "sellerId" in s:
                s["sellerId"] = str(s["sellerId"])
        
        # Price stats under the sitemap's rule, NOT a looser local one.
        #
        # The previous version read ``pricePerUnit or price`` and accepted any
        # truthy value, then called float() on it. That diverged from the sitemap
        # (``hasValidPrice``) in three ways, each of which let a page claim a
        # price for a city the sitemap calls price-ineligible:
        #   * the legacy ``price`` field was used as a fallback, which the sitemap
        #     never reads;
        #   * a string such as "1.5" counted, although its stored BSON type is
        #     ``string`` and not numeric;
        #   * a non-positive number counted (only falsy values were skipped), so
        #     0 or -5 set min_price and turned `indexEligible` on.
        # ``valid_price_values`` is the single definition of "a price that counts",
        # shared with the eligibility aggregation, so the displayed prices, the
        # ``priceEligible`` flag and ``indexEligible`` cannot disagree.
        prices = []
        for s in sellers:
            prices.extend(valid_price_values(s.get("pricingTiers")))

        min_price = min(prices) if prices else None
        max_price = max(prices) if prices else None

        # Common vars used by SEO generation and JSON-LD
        product_name = product.get("name", "Product")
        city_title = city.strip().title()

        # Generate city-specific SEO using the programmatic template system.
        # Reuses seo_service wherever possible — no new architecture.
        from services.seo_service import (
            seo_service, SEOService, SUPPORTED_INTENTS, get_template_type,
            get_city_local_data,
        )

        normalized_intent = intent.lower() if intent and intent.lower() in SUPPORTED_INTENTS else None
        template_type = get_template_type(product_slug, city, normalized_intent)

        # --- Intent verdicts for this city ------------------------------------
        # Per-intent eligibility decides which SIBLING links this page may emit.
        # It deliberately does NOT decide whether the page exists: a city with
        # supply serves every intent variant at HTTP 200 and merely marks the
        # ones it cannot support as `indexEligible: false` (P4: indexability is
        # advisory and never changes visibility, HTTP status or usability). Only
        # a city with no eligible supply at all 404s, above.
        #
        # ``INTENT_ELIGIBILITY_FLAG`` is the intent definition the sitemap
        # already enforces (frontend INTENT_ELIGIBILITY_FIELD), reused rather
        # than restated: price needs a numeric anchor, suppliers needs two
        # distinct eligible sellers, buy/wholesale/cheap have no requirement and
        # are therefore never advertised as links.
        pair = await city_intent_eligibility(
            self.db, product["_id"], city, intents=list(SUPPORTED_INTENTS)
        )

        # Seller-backed neighbour cities for the internal-link block, from the SAME
        # aggregation. Replaces the old TOP_CITIES scan, which linked cities this
        # product has no eligible seller in (their endpoints answered 404).
        neighbour_cities = await eligible_cities_for_product(self.db, product["_id"])

        # City-aware, intent-aware title (55-65 chars)
        seo_title = seo_service.generate_seo_title(
            product_name, product.get("categoryName"),
            city=city_title, min_price=min_price, seller_count=seller_count,
            intent=normalized_intent,
        )
        # Fallback for names the builder cannot fit. The floor is the canonical
        # contract's (this used to be a separate 30), so a city title can no
        # longer be served at a length the product approval gate would reject.
        # The 65 cap is this page type's own tighter preference: stricter than
        # the hard 70 maximum is allowed, a lower floor is not.
        if len(seo_title) > 65 or len(seo_title) < SEOService.SEO_TITLE_MIN_LEN:
            fallback = f"{product_name} in {city_title} | UdyogConnect"
            if len(fallback) < SEOService.SEO_TITLE_MIN_LEN:
                # Very short product names: the longer form still fits the cap and
                # reaches the floor, using the builder's own vocabulary.
                longer = f"{product_name} Suppliers in {city_title} | UdyogConnect"
                if SEOService.SEO_TITLE_MIN_LEN <= len(longer) <= 65:
                    fallback = longer
            if len(fallback) > 65:
                max_pn = 65 - len(f" in {city_title} | UdyogConnect") - 3
                fallback = f"{product_name[:max_pn]}... in {city_title} | UdyogConnect"
            seo_title = fallback

        # City-aware, intent-aware description (140-160 chars)
        seo_description = seo_service.generate_seo_description(
            product_name, product.get("categoryName"),
            seller_count, min_price, max_price, city=city_title,
            intent=normalized_intent,
        )

        # Canonical URL — always the main product page (prevents duplicate indexing)
        canonical_url = f"{self.SITE_URL}/products/{product_slug}"

        # P4 (2026-12-19): decide INDEXABILITY, never visibility.
        #
        # A city or intent page is worth indexing only when it carries content a
        # searcher cannot get from the product page itself. Everything else is
        # the same template with a different title -- the classic doorway
        # pattern.
        #
        # This flag is advisory metadata only:
        #   * it never removes a product from /api/products, search or filters;
        #   * it never hides a listing or a seller;
        #   * a non-eligible page still returns HTTP 200 and stays fully usable.
        # The frontend turns `False` into `robots: noindex, follow` and a
        # canonical pointing at the product page; `True` lets the page
        # self-canonicalise. Absent means "unknown" and is treated as not
        # eligible, the safe default.
        # The predicate below is the SAME one the sitemap uses
        # (services/city_eligibility_service.fetch_eligible_pairs): a page is
        # indexable exactly when the sitemap submits it, and vice versa. Two
        # different rules would either index pages we never submit, or submit
        # pages that ask not to be indexed -- both are silent SEO defects.
        #
        #   city page            -> cityEligible      (>=1 eligible seller)
        #   .../price/in/...     -> priceEligible     (>=1 priced listing)
        #   .../suppliers/in/... -> suppliersEligible (>=2 distinct sellers)
        #   buy / wholesale / cheap
        #                        -> never emitted by the sitemap, so never
        #                           indexed: the same body with a different
        #                           title word is a doorway variant.
        if normalized_intent == "price":
            index_eligible = bool(seller_count > 0 and min_price is not None)
        elif normalized_intent == "suppliers":
            index_eligible = bool(seller_count >= 2)
        elif normalized_intent:
            index_eligible = False
        else:
            # City page: real local supply is the whole point of the page.
            index_eligible = bool(seller_count > 0)

        # Specific URL for this page (city page or intent+city page)
        if normalized_intent:
            page_url = f"{self.SITE_URL}/products/{product_slug}/{normalized_intent}/in/{city_slug}"
        else:
            page_url = f"{self.SITE_URL}/products/{product_slug}/in/{city_slug}"
        # Back-compat alias (older code in this file uses `city_page_url`)
        city_page_url = page_url

        # Template-aware content (400-800 words unique per city/intent/template combo)
        seo_content = seo_service.generate_programmatic_content(
            product_name=product_name,
            category_name=product.get("categoryName"),
            specifications=product.get("specifications"),
            seller_count=seller_count,
            available_cities=[city_title] + [c for c in ["Mumbai", "Delhi", "Pune", "Bangalore"] if c != city_title][:4],
            min_price=min_price,
            max_price=max_price,
            city=city_title,
            intent=normalized_intent,
            template_type=template_type,
        )

        # Inject local SEO signals (industrial zones + nearby cities) — city-specific,
        # not AI-generated (to prevent factual errors at scale).
        local = get_city_local_data(city_title)
        zones = local.get("zones", [])
        nearby = local.get("nearby", [])
        if zones or nearby:
            signal_block = f"\n\n## Why Buy {product_name} in {city_title}\n\n"
            if zones:
                signal_block += f"**Top industrial areas in {city_title} serving this product:**\n\n"
                for z in zones:
                    signal_block += f"- {z}\n"
                signal_block += "\n"
            if nearby:
                signal_block += f"**Nearby cities also served from {city_title}:** {', '.join(nearby)}.\n\n"
            signal_block += (
                f"Compare listings from sellers, review prices and MOQs, and request "
                f"quotations for {product_name} in {city_title} on UdyogConnect.\n"
            )
            seo_content += signal_block

        # Other-Cities internal-link block: ONLY cities with eligible supply for
        # this product. There is deliberately no top-city fallback: a city link
        # that is not backed by an eligible seller is a link to a 404.
        #
        # Every eligible neighbour is included, not just the alphabetically
        # convenient ones: restricting to TOP_CITIES silently dropped a city that
        # does have eligible supply (e.g. a tier-2 city), so the page linked fewer
        # cities than the endpoint would serve. Eligibility is the ONLY filter;
        # the current city is excluded and the block stays capped at five.
        other_cities = [
            row["city"] for row in neighbour_cities
            if row["city"] != normalized_city
        ][:5]

        # Build JSON-LD schemas for city page
        city_json_ld = self._build_city_json_ld(
            product_name=product_name,
            product_slug=product_slug,
            city_title=city_title,
            city_slug=city_slug,
            seller_count=seller_count,
            min_price=min_price,
            max_price=max_price,
            category_name=product.get("categoryName"),
            sellers=sellers,
            city_page_url=city_page_url,
        )

        return {
            "product": {
                "_id": str(product["_id"]),
                "name": product_name,
                "slug": product_slug,
                "categoryName": product.get("categoryName")
            },
            "city": {
                "name": city_title,
                "slug": city_slug,
                "normalized": normalized_city
            },
            "sellers": sellers,
            "stats": {
                "sellerCount": seller_count,
                "minPrice": min_price,
                "maxPrice": max_price
            },
            "seo": {
                "title": seo_title,
                "description": seo_description,
                "seoContent": seo_content,
                "canonicalUrl": canonical_url,
                "cityPageUrl": city_page_url,
                "pageUrl": page_url,
                # True only when this page adds information of its own; the
                # frontend maps it to robots/canonical. Advisory, never
                # controlling marketplace visibility.
                "indexEligible": index_eligible,
                "intent": normalized_intent,
                "templateType": template_type,
                "jsonLd": city_json_ld["product"],
                "breadcrumbJsonLd": city_json_ld["breadcrumb"],
                "faqJsonLd": city_json_ld["faq"],
            },
            "internalLinks": {
                "mainProductPage": f"{self.SITE_URL}/products/{product_slug}",
                "categoryPage": f"{self.SITE_URL}/categories/{product.get('categoryName', '').lower().replace(' ', '-')}" if product.get("categoryName") else None,
                "relatedIntents": [
                    {"intent": i, "url": f"{self.SITE_URL}/products/{product_slug}/{i}/in/{city_slug}"}
                    for i in SUPPORTED_INTENTS
                    if i != normalized_intent and pair["intents"].get(i)
                ],
                "otherCities": [
                    {
                        "city": c.title(),
                        "slug": c,
                        "url": f"{self.SITE_URL}/products/{product_slug}/in/{c}",
                    }
                    for c in other_cities
                ],
            },
            "localSignals": {
                "industrialZones": zones,
                "nearbyCities": nearby,
            }
        }
    
    async def get_available_cities_for_product(
        self,
        product_id: ObjectId
    ) -> List[Dict[str, Any]]:
        """
        Get all cities with active sellers for a product.
        
        Used for:
        1. Internal linking
        2. City navigation on product page
        3. Sitemap generation
        """
        pipeline = [
            {"$match": {
                "productId": product_id,
                "status": "active",
                "isActive": True
            }},
            {"$lookup": {
                "from": "users",
                "localField": "sellerId",
                "foreignField": "_id",
                "as": "seller"
            }},
            {"$unwind": "$seller"},
            # Every linked city must have eligible supply: the nine public seller
            # conditions all hold (services.publication_eligibility).
            {"$match": publishable_seller_match("seller")},
            # Canonical seller city: profile.city, top-level city fallback, normalized.
            {"$addFields": {"_sellerCity": seller_city_expr("$seller")}},
            {"$group": {
                "_id": {"$cond": [{"$eq": ["$_sellerCity", ""]}, "other", "$_sellerCity"]},
                "sellerIds": {"$addToSet": "$sellerId"},
                "minPrice": {"$min": {"$arrayElemAt": ["$pricingTiers.pricePerUnit", 0]}}
            }},
            {"$project": {
                "_id": 0,
                "city": "$_id",
                # F1: distinct eligible sellers, never a listing count.
                "sellerCount": {"$size": "$sellerIds"},
                "minPrice": 1,
            }},
            {"$match": {"city": {"$ne": "other"}}},
            {"$sort": {"sellerCount": -1}},
            {"$limit": 20}
        ]
        
        results = await self.db.sellerListings.aggregate(pipeline).to_list(20)
        
        cities = []
        for r in results:
            city_name = r["city"]
            cities.append({
                "name": city_name.title(),
                "slug": self.generate_city_slug(city_name),
                "sellerCount": r["sellerCount"],
                "minPrice": r.get("minPrice")
            })
        
        return cities
    
    def generate_city_seo_content(
        self,
        product_name: str,
        city: str,
        seller_count: int,
        min_price: float = None,
        category_name: str = None
    ) -> str:
        """
        Generate 400-800 word structured SEO content for city page.
        Unique per city — NOT duplicate of main product page.
        """
        city_title = city.title()
        
        content = f"""# {product_name} Suppliers in {city_title}

Looking for reliable {product_name} suppliers in {city_title}? UdyogConnect connects you with {seller_count} sellers offering {product_name} in {city_title} and surrounding areas. Compare listed prices, MOQs and lead times directly with each seller.

## {product_name} Price in {city_title}

"""
        if min_price:
            content += f"""Prices for {product_name} in {city_title} start from ₹{min_price:,.0f}. Pricing varies based on specifications, quantity ordered, and the supplier. Compare quotes from {seller_count} suppliers on UdyogConnect to find the most competitive rates. Bulk orders and long-term contracts often qualify for additional discounts.

"""
        else:
            content += f"""Contact {city_title}-based suppliers directly on UdyogConnect to get the latest pricing for {product_name}. Request quotations from multiple sellers to compare and negotiate the best deal for your requirements.

"""
        
        content += f"""## Why Buy {product_name} from {city_title} Suppliers?

Sourcing {product_name} from local suppliers in {city_title} offers several advantages for businesses:

1. **Faster Delivery**: Local warehouses and manufacturing units mean reduced transit time — often same-day or next-day delivery within {city_title}
2. **Lower Logistics Cost**: Proximity reduces freight charges, especially for bulk industrial orders
3. **After-Sales Support**: On-site service, maintenance support, and easy returns from nearby suppliers
4. **Competitive Pricing**: {seller_count} suppliers competing for your business helps you compare rates
5. **Quality Inspection**: Visit supplier premises for physical quality checks before placing large orders

## {product_name} Applications in {city_title}

{city_title}'s industrial sector uses {product_name} across multiple applications:

- **Manufacturing Units**: Factory production lines, assembly operations, and process automation
- **Construction Projects**: Infrastructure development, commercial buildings, and residential complexes
- **Engineering Workshops**: Fabrication, maintenance, and repair operations
- **OEM & Export**: Original equipment manufacturing and export-oriented production facilities

{city_title} is one of India's key industrial hubs, making it an ideal location to source quality {product_name} at competitive prices.

## How to Source {product_name} in {city_title}

Follow these steps to find the right {product_name} supplier in {city_title} through UdyogConnect:

1. **Browse Sellers**: View {seller_count} {product_name} suppliers listed above
2. **Compare Offers**: Check prices, minimum order quantity (MOQ), lead times, and certifications
3. **Request Quotations**: Send RFQ to multiple suppliers for competitive bidding
4. **Verify & Order**: Check seller ratings, reviews and any GST details shown on each listing before placing your order
5. **Get Delivery**: Enjoy fast local delivery from {city_title}-based suppliers

## About UdyogConnect B2B Marketplace

UdyogConnect is a B2B marketplace for industrial procurement. Listings show each seller's prices, MOQs and availability as they are published. Whether you need {product_name} in {city_title} or any other industrial city, you can compare listed offers on UdyogConnect.

Start sourcing {product_name} from {city_title} suppliers today — compare quotes and place your order on UdyogConnect!
"""
        
        return content

    def _build_city_json_ld(
        self,
        product_name: str,
        product_slug: str,
        city_title: str,
        city_slug: str,
        seller_count: int,
        min_price: Optional[float],
        max_price: Optional[float],
        category_name: Optional[str],
        sellers: List[Dict[str, Any]],
        city_page_url: str,
    ) -> Dict[str, Any]:
        """Build Product + Breadcrumb + FAQ JSON-LD for a city page."""
        from services.seo_service import seo_service as _seo

        # --- Product schema with AggregateOffer scoped to the city ---
        product_schema: Dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": f"{product_name} in {city_title}",
            "description": (
                f"Buy {product_name} from {seller_count} "
                f"{'supplier' if seller_count == 1 else 'suppliers'} in {city_title}. "
                f"Compare prices and get quotes on UdyogConnect."
            )[:500],
            "url": city_page_url,
            "category": category_name or "Industrial Products",
            "areaServed": {
                "@type": "City",
                "name": city_title,
                "containedInPlace": {"@type": "Country", "name": "India"},
            },
        }

        # Offers come from the shared product helpers (seo_service): only
        # status == "active" listings are offered, availability is derived per
        # listing (zero stock -> OutOfStock, unknown -> omitted), and
        # priceCurrency / lowPrice / highPrice are emitted only when every
        # priced listing shares one stated currency. Nothing is assumed to be INR.
        offerable = [s_ for s_ in sellers if s_.get("status") == "active"]
        offers = _seo._build_offers(offerable)
        if offers is not None:
            product_schema["offers"] = offers

        # --- Breadcrumb ---
        breadcrumb_schema = {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "Home", "item": self.SITE_URL},
                {"@type": "ListItem", "position": 2, "name": "Products", "item": f"{self.SITE_URL}/products"},
                {
                    "@type": "ListItem", "position": 3, "name": product_name,
                    "item": f"{self.SITE_URL}/products/{product_slug}"
                },
                {"@type": "ListItem", "position": 4, "name": city_title, "item": city_page_url},
            ],
        }

        # --- FAQ schema scoped to the city ---
        price_text = f"₹{_seo._format_price(min_price)}" if min_price else "varies by seller"
        faq_schema = {
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {
                    "@type": "Question",
                    "name": f"Where can I buy {product_name} in {city_title}?",
                    "acceptedAnswer": {
                        "@type": "Answer",
                        "text": (
                            f"You can buy {product_name} from {seller_count} "
                            f"{'supplier' if seller_count == 1 else 'suppliers'} in "
                            f"{city_title} listed on UdyogConnect. Compare prices, check ratings, "
                            f"and request quotes directly."
                        ),
                    },
                },
                {
                    "@type": "Question",
                    "name": f"What is the price of {product_name} in {city_title}?",
                    "acceptedAnswer": {
                        "@type": "Answer",
                        "text": (
                            f"The price of {product_name} in {city_title} starts from {price_text}. "
                            f"Pricing depends on specifications, order quantity, and supplier. "
                            f"Request quotations from multiple sellers to compare."
                        ),
                    },
                },
                {
                    "@type": "Question",
                    "name": f"How fast is {product_name} delivery in {city_title}?",
                    "acceptedAnswer": {
                        "@type": "Answer",
                        "text": (
                            f"Delivery timelines for {product_name} in {city_title} are set by "
                            f"each supplier and depend on stock and order size. Contact the "
                            f"supplier to confirm the exact lead time for your order."
                        ),
                    },
                },
            ],
        }

        return {"product": product_schema, "breadcrumb": breadcrumb_schema, "faq": faq_schema}


# Factory function
def create_city_seo_service(db):
    """Create city SEO service instance."""
    return CitySEOService(db)
