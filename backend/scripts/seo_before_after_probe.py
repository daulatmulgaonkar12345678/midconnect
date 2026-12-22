"""Before/after probe on ONE identical fixture set (P1–P5 verification).

Runs the same seeded database through the current code and prints the numbers
the release report needs:

  * how many products are publicly visible (`/api/products`);
  * how many categories are returned and how many carry an indexable slug;
  * how many city / intent city URLs are eligible;
  * what canonical + indexability verdict a city page and an intent page get.

The fixture is deterministic, so two runs (base commit vs branch) differ only
by CODE, never by data. Nothing is written outside a disposable database that
is dropped at the end.

Usage:
    python backend/scripts/seo_before_after_probe.py [--json]
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "tests"))

URL = os.getenv("PHASE1_TEST_MONGO_URL", "mongodb://127.0.0.1:27117")
DB_NAME = os.getenv("PHASE1_TEST_DB_NAME", "midconnect_phase1_test")

NINE = {
    "roles": ["seller"],
    "gst": {"number": "27AAAAA0000A1Z5", "status": "verified", "verified": True},
    "status": "active",
    "accountStatus": "active",
    "isActive": True,
    "deletedAt": None,
    "isBanned": False,
    "isSuspended": False,
}

# Deterministic fixture: 3 categories, one of which has NO stored slug (the
# production shape that produced zero indexable categories).
CATEGORIES = [
    ("Electrical Equipment & Supplies", None),
    ("Cleaning products", None),
    ("Metals & Industrial Raw Materials", "metals-industrial-raw-materials"),
]
# (product name, slug, category index, city, price or None)
PRODUCTS = [
    ("ACDB Panel", "acdb-panel", 0, "Pune", 500),
    ("Cable Drums", "cable-drums", 0, "Mumbai", 800),
    ("Dishwash Liquid", "dishwash-liquid", 1, "Pune", 120),
    ("MS Angle", "ms-angle", 2, "Delhi", 65),
]


async def build(db):
    from bson import ObjectId

    seller = ObjectId()
    await db.users.insert_one({"_id": seller, **NINE,
                               "profile": {"businessName": "Probe Seller", "city": "Pune"}})
    cat_ids = []
    for name, slug in CATEGORIES:
        cid = ObjectId()
        doc = {"_id": cid, "name": name}
        if slug:
            doc["slug"] = slug
        await db.categories.insert_one(doc)
        cat_ids.append(cid)

    for name, slug, ci, city, price in PRODUCTS:
        pid = ObjectId()
        await db.products.insert_one({
            "_id": pid, "name": name, "slug": slug, "categoryId": cat_ids[ci],
            "categoryName": CATEGORIES[ci][0], "isActive": True,
            "description": f"{name} supplied to Indian industry.",
        })
        listing = {
            "_id": ObjectId(), "productId": pid, "sellerId": seller,
            "categoryId": cat_ids[ci], "status": "active", "isActive": True,
            "productName": name, "city": city,
        }
        if price is not None:
            listing["pricePerUnit"] = price
            listing["pricingTiers"] = [{"minQty": 1, "pricePerUnit": price}]
        await db.sellerListings.insert_one(listing)


async def measure():
    import httpx
    from motor.motor_asyncio import AsyncIOMotorClient

    iso = DB_NAME + "_" + uuid.uuid4().hex[:8]
    os.environ["MONGO_URL"] = URL
    os.environ["DB_NAME"] = iso
    os.environ.setdefault("ENVIRONMENT", "test")

    mongo = AsyncIOMotorClient(URL, serverSelectionTimeoutMS=5000)
    db = mongo[iso]
    await build(db)
    try:
        import server
        server.db = db
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            out = {}

            products = (await c.get("/api/products")).json()
            items = products if isinstance(products, list) else products.get("products", [])
            out["visibleProducts"] = len(items)

            cats = (await c.get("/api/categories")).json()
            out["categories"] = len(cats)
            out["categoriesWithSlug"] = sum(1 for r in cats if r.get("slug"))
            out["categorySlugs"] = sorted((r.get("slug") or "") for r in cats)

            city_urls, intent_urls = [], []
            for name, slug, ci, city, price in PRODUCTS:
                for intent in (None, "price", "suppliers"):
                    q = f"?intent={intent}" if intent else ""
                    r = await c.get(f"/api/products/{slug}/city/{city.lower()}{q}")
                    if r.status_code != 200:
                        continue
                    seo = r.json().get("seo") or {}
                    if intent is None:
                        city_urls.append(slug)
                    elif seo.get("indexEligible") is True:
                        intent_urls.append(f"{slug}/{intent}/{city.lower()}")
                    if (slug, city, intent) == ("acdb-panel", "Pune", None):
                        out["sampleCity"] = {
                            "canonicalUrl": seo.get("canonicalUrl"),
                            "pageUrl": seo.get("pageUrl"),
                            "indexEligible": seo.get("indexEligible"),
                        }
                    if (slug, city, intent) == ("acdb-panel", "Pune", "price"):
                        out["sampleIntent"] = {
                            "canonicalUrl": seo.get("canonicalUrl"),
                            "pageUrl": seo.get("pageUrl"),
                            "indexEligible": seo.get("indexEligible"),
                        }
            out["cityUrls"] = len(city_urls)
            out["indexEligibleIntentUrls"] = len(intent_urls)
            return out
    finally:
        await mongo.drop_database(iso)
        mongo.close()


def main():
    result = asyncio.run(measure())
    if "--json" in sys.argv:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for k, v in result.items():
            print(f"{k}: {v}")


if __name__ == "__main__":
    main()
