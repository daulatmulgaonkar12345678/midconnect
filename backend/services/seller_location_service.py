"""
SELLER LOCATION SERVICE
========================

Manages:
1. activeSellerCities collection - Cities where sellers are onboarded
2. Location autocomplete - Returns only seller-validated cities
3. Nearby city suggestions - When no sellers in searched location
4. Geo proximity calculations

ARCHITECTURE:
- Buyers can ONLY search cities where sellers exist
- No dead zone searches
- Trust-building location system
"""

import asyncio
import logging
from typing import Optional, List, Dict, Any, Set, Tuple
from dataclasses import dataclass
from bson import ObjectId
from datetime import datetime, timezone

from services.pincode_geocode_service import geocode_service, GeoLocation, MAJOR_CITY_COORDINATES, STATE_COORDINATES
from services.publication_eligibility import publishable_seller_match
from services.seller_city import normalized_text_expr, resolve_seller_city, seller_city_expr

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Canonical seller location + public eligibility
# ---------------------------------------------------------------------------
# Buyer-facing location discovery applies the SAME rule as product discovery
# (services.publication_eligibility): a listing satisfies status == "active" and
# isActive is True, its seller document exists in `users`, and that seller
# satisfies all nine public conditions (`seller_visibility_gates`, via
# `publishable_seller_match`). `sellerStatus` is not read; governance blocks and
# account lifecycle state are.
#
# The location itself is the SELLER's canonical city/state
# (services.seller_city: users.profile.city, trimmed+lowercased, with top-level
# users.city only as a fallback for legacy records). Listing-level city/state is
# never an authority, so one seller can never be counted in two cities.


def normalize_state(value: Any) -> str:
    """Trim and lowercase a state value. Non-strings and blanks become ''."""
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def resolve_seller_state(seller: Optional[Dict[str, Any]]) -> str:
    """Canonical normalized state for a seller document ('' when none).

    Mirrors ``resolve_seller_city``: ``profile.state`` first, top-level
    ``state`` as the legacy fallback. Without the fallback a legacy seller whose
    city resolves from the top level would keep a city but lose its state, and
    would silently drop out of every state-grouped count.
    """
    if not seller:
        return ""
    profile = seller.get("profile") or {}
    canonical = normalize_state(
        profile.get("state") if isinstance(profile, dict) else None
    )
    if canonical:
        return canonical
    return normalize_state(seller.get("state"))


def seller_state_expr(seller_path: str = "$seller") -> Dict[str, Any]:
    """Aggregation expression: normalized canonical seller state, or ''.

    Same shape and safety properties as ``seller_city_expr`` (it reuses the
    shared ``normalized_text_expr``): non-strings and nulls become '' rather
    than failing the pipeline.
    """
    profile_state = normalized_text_expr(f"{seller_path}.profile.state")
    top_state = normalized_text_expr(f"{seller_path}.state")
    return {"$cond": [
        {"$gt": [{"$strLenCP": profile_state}, 0]},
        profile_state,
        top_state,
    ]}


def _eligible_listing_stages() -> List[Dict[str, Any]]:
    """Pipeline prefix shared by every location count.

    Active listing -> seller join (inner: a listing with no seller document is
    dropped) -> the central seller policy (the nine public conditions).
    """
    return [
        {"$match": {"status": "active", "isActive": True}},
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller",
        }},
        {"$unwind": "$seller"},
        {"$match": publishable_seller_match("seller")},
    ]


def _canonical_location_stages() -> List[Dict[str, Any]]:
    """Add the canonical seller city/state after ``_eligible_listing_stages``."""
    return [{"$addFields": {
        "sellerCity": seller_city_expr("$seller"),
        "sellerState": seller_state_expr("$seller"),
    }}]


@dataclass
class LocationSuggestion:
    """Structured location suggestion for autocomplete"""
    label: str
    type: str  # 'city', 'state', 'pincode', 'pan_india'
    city: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None
    coordinates: Optional[List[float]] = None  # [lng, lat]
    seller_count: int = 0


class SellerLocationService:
    """
    Manages seller locations and provides location autocomplete.
    
    Key Features:
    - Only returns cities where sellers exist
    - Provides nearby suggestions for empty cities
    - Maintains activeSellerCities collection
    """
    
    # Sibling collection used to build the replacement city snapshot before it
    # is swapped into place. Same database, so the swap is one metadata
    # operation; it carries only the `_id` index, exactly like the live
    # collection, so a rebuild neither creates nor drops an index.
    REBUILD_TEMP_COLLECTION = "activeSellerCities_rebuild_tmp"

    def __init__(self, db):
        self.db = db
        # Two rebuilds running in the same process would share the sibling
        # collection below: the second run drops the first run's verified
        # snapshot before the first has swapped it in. Serialise them in this
        # process. (Rebuilds from separate processes are not coordinated; each
        # swap is atomic, so the collection still ends on one complete
        # snapshot, never a mix.)
        self._rebuild_lock = asyncio.Lock()

    # ==================== ACTIVE SELLER CITIES ====================
    
    async def update_seller_city(self, city: str, state: str, increment: int = 1):
        """
        Recompute the seller count for one city.

        Kept under its original name and signature for the existing publish
        call site, but it no longer increments: `increment` is ignored and the
        stored count is recomputed from the same definition the rebuild uses
        (DISTINCT sellers with at least one active listing, located by the
        seller's own profile city/state).

        Incrementing could not be made idempotent: a repeated publish inflated
        the count, and unpublish, archive and account deletion never decremented
        it at all, so the stored count drifted away from both the rebuild and
        what the dropdown advertised.
        """
        await self.refresh_city_counts([(city, state)])

    @staticmethod
    def _city_key(city, state) -> Tuple[str, str]:
        """Normalised identity of a city record - the same one the rebuild uses."""
        return (
            city.strip().title() if isinstance(city, str) else "",
            state.strip().title() if isinstance(state, str) else "",
        )

    async def _count_distinct_sellers_in_city(self, city: str, state: str) -> int:
        """Distinct PUBLICLY ELIGIBLE sellers in one city - the rebuild's definition.

        One rule, the same one product discovery uses: an active, active-flagged
        listing whose seller exists and whose ``gst.verified`` is the Boolean
        true, located by the seller's own canonical city/state. Two listings or
        five variants from one seller count once. Governance, subscription,
        profile completion, product lifecycle and SEO state are NOT conditions.
        """
        city_key, state_key = self._city_key(city, state)
        if not city_key or not state_key:
            return 0
        pipeline = [
            *_eligible_listing_stages(),
            *_canonical_location_stages(),
            {"$match": {
                "sellerCity": city_key.lower(),
                "sellerState": state_key.lower(),
            }},
            {"$group": {"_id": "$sellerId"}},
            {"$count": "total"},
        ]
        rows = await self.db.sellerListings.aggregate(pipeline).to_list(1)
        return int(rows[0]["total"]) if rows else 0

    async def _count_pan_india_sellers(self) -> int:
        """Distinct PUBLICLY ELIGIBLE sellers across all of India.

        Same rule as every city count, without a location filter. Used by the
        "Pan India" suggestion, which previously advertised a raw listing count
        (including inactive and unverified sellers).
        """
        pipeline = [
            *_eligible_listing_stages(),
            {"$group": {"_id": "$sellerId"}},
            {"$count": "total"},
        ]
        rows = await self.db.sellerListings.aggregate(pipeline).to_list(1)
        return int(rows[0]["total"]) if rows else 0

    async def refresh_city_counts(self, pairs) -> None:
        """Recompute and store the count for each (city, state) pair given.

        Idempotent by construction: the stored value is derived from the current
        listings, never adjusted by a delta, so a repeated event cannot inflate
        it and no count can go negative. A pair with no sellers any more has its
        record removed; only the records for the pairs being refreshed are
        touched. Records already in the collection are matched on the normalised
        identity, so a legacy un-normalised row is corrected rather than
        duplicated.
        """
        wanted = {self._city_key(city, state) for city, state in pairs}
        wanted = {pair for pair in wanted if pair[0] and pair[1]}
        if not wanted:
            return

        now = datetime.now(timezone.utc)
        existing = await self.db.activeSellerCities.find({}).to_list(None)
        for city, state in sorted(wanted):
            count = await self._count_distinct_sellers_in_city(city, state)
            matching = [
                doc for doc in existing
                if self._city_key(doc.get("city"), doc.get("state")) == (city, state)
            ]

            if count <= 0:
                if matching:
                    await self.db.activeSellerCities.delete_many(
                        {"_id": {"$in": [doc["_id"] for doc in matching]}}
                    )
                continue

            coordinates = None
            location = geocode_service.get_coordinates_by_city(city)
            if location:
                coordinates = [location.longitude, location.latitude]
            values = {
                "city": city,
                "state": state,
                "sellerCount": count,
                "coordinates": coordinates,
                "updatedAt": now,
            }

            if matching:
                await self.db.activeSellerCities.update_one(
                    {"_id": matching[0]["_id"]}, {"$set": values}
                )
                duplicates = [doc["_id"] for doc in matching[1:]]
                if duplicates:
                    await self.db.activeSellerCities.delete_many(
                        {"_id": {"$in": duplicates}}
                    )
            else:
                await self.db.activeSellerCities.insert_one(
                    {**values, "createdAt": now}
                )

    async def refresh_counts_for_seller(self, seller_oid, previous=None) -> None:
        """Recompute the counter for a seller's city (and their previous one).

        `previous` carries the old (city, state) pairs when a seller's tracked
        location changes, so the city they left is recomputed too. A failure is
        logged and swallowed: a city counter must never break the business
        operation that triggered it.
        """
        seller = await self.db.users.find_one(
            {"_id": seller_oid},
            {"profile.city": 1, "profile.state": 1, "city": 1, "state": 1},
        )
        # Canonical location, so a legacy seller whose only city is the top-level
        # field still refreshes the right record instead of being skipped.
        pairs = [(resolve_seller_city(seller), resolve_seller_state(seller))]
        pairs.extend(previous or [])
        try:
            await self.refresh_city_counts(pairs)
        except Exception as exc:  # noqa: BLE001 - never break the caller
            logger.warning(
                "activeSellerCities refresh failed for seller %s: %s", seller_oid, exc
            )
    
    async def rebuild_active_seller_cities(self, allow_empty: bool = False) -> int:
        """
        Rebuild the activeSellerCities collection without ever exposing a partial
        snapshot.

        The replacement snapshot is aggregated into memory and published
        separately; the live collection is replaced only once the replacement is
        complete and verified. On any failure the live collection keeps exactly
        what it held before (never empty, never half rebuilt).

        Args:
            allow_empty: publish an empty snapshot even though the live
                collection is not empty. Refused by default, because an empty
                aggregation is far more likely to be a broken join than a real
                "no sellers anywhere" outcome.
        """
        logger.info("Rebuilding activeSellerCities (build-then-swap)...")

        async with self._rebuild_lock:
            return await self._rebuild_active_seller_cities_locked(allow_empty)

    async def _rebuild_active_seller_cities_locked(self, allow_empty: bool) -> int:
        documents = await self._build_active_city_documents()

        if not documents and not allow_empty:
            current = await self.db.activeSellerCities.count_documents({})
            if current:
                raise RuntimeError(
                    "Rebuild produced no cities while activeSellerCities holds "
                    f"{current} records. Refusing to replace live data; pass "
                    "allow_empty=True to publish an empty snapshot."
                )

        count = await self._swap_in_active_city_snapshot(documents)
        logger.info(f"Rebuilt activeSellerCities: {count} cities with active sellers")
        return count

    async def _build_active_city_documents(self) -> List[Dict[str, Any]]:
        """
        Build the replacement city snapshot in memory. Reads only, never writes.

        COUNT SEMANTICS (the one definition the rebuild applies):
        `sellerCount` is the number of DISTINCT PUBLICLY ELIGIBLE SELLERS with an
        active listing in the city, located by the seller's own canonical
        city/state. It is not a listing count: two listings from one seller in
        one city count once, and five variants of one product count once.

        Eligibility is the central public policy
        (services.publication_eligibility): the seller document must exist and
        its ``gst.verified`` must be the Boolean true. An unverified seller is
        therefore not advertised to buyers as a supplier in that city, which is
        the same conclusion every product discovery path reaches. This matches
        the distinct-seller definition the public product cards use
        (services/seller_stats_service.py) and what the dropdown and
        `check_sellers_in_location` advertise to buyers.
        """
        pipeline = [
            *_eligible_listing_stages(),
            *_canonical_location_stages(),
            {"$match": {
                "sellerCity": {"$nin": ["", None]},
                "sellerState": {"$nin": ["", None]},
            }},
            {"$group": {
                "_id": {"city": "$sellerCity", "state": "$sellerState"},
                "sellerIds": {"$addToSet": "$sellerId"},
            }},
        ]

        results = await self.db.sellerListings.aggregate(pipeline).to_list(None)

        # Merge on the NORMALISED (city, state) pair. Raw profile values differ
        # in case and spacing between sellers ("pune", " Pune"), and one city
        # must end up as exactly one record, so the normalised key is the
        # identity here and the seller-id sets are unioned per key.
        merged: Dict[Tuple[str, str], Set[Any]] = {}
        for r in results:
            city = (r["_id"].get("city") or "").strip().title()
            state = (r["_id"].get("state") or "").strip().title()
            if not city or not state:
                continue
            merged.setdefault((city, state), set()).update(r.get("sellerIds") or [])

        now = datetime.now(timezone.utc)
        documents: List[Dict[str, Any]] = []
        for city, state in sorted(merged):
            coords = None
            location = geocode_service.get_coordinates_by_city(city)
            if location:
                coords = [location.longitude, location.latitude]
            documents.append({
                "city": city,
                "state": state,
                "sellerCount": len(merged[(city, state)]),
                "coordinates": coords,
                "createdAt": now,
                "updatedAt": now,
            })
        return documents

    async def _swap_in_active_city_snapshot(self, documents: List[Dict[str, Any]]) -> int:
        """
        Publish a fully built snapshot into activeSellerCities.

        Strategy: write the snapshot to a sibling collection in the same
        database, verify it, then swap it into place with a single
        `renameCollection` with `dropTarget: true`. That swap is one metadata
        operation, so readers see either the old snapshot or the new one, never
        a mix. The sibling carries only the `_id` index, exactly like the live
        collection, so a rebuild creates or drops no index.

        If `renameCollection` is unavailable on the deployment (permissions or
        a topology that refuses it), the swap falls back to a copy that
        snapshots the live documents first and restores them if the copy fails.
        """
        live = self.db.activeSellerCities
        temp_name = self.REBUILD_TEMP_COLLECTION
        temp = self.db[temp_name]

        # A stale sibling from an interrupted run is discarded here. The live
        # collection is not touched by this cleanup.
        try:
            await temp.drop()
        except Exception as drop_error:  # pragma: no cover - defensive
            logger.warning(f"Could not drop stale {temp_name}: {drop_error}")

        try:
            if documents:
                await temp.insert_many(documents, ordered=True)
            written = await temp.count_documents({})
            if written != len(documents):
                raise RuntimeError(
                    "replacement snapshot incomplete: "
                    f"wrote {written} of {len(documents)} city records"
                )
        except Exception:
            # Never publish a partial snapshot. The live collection was never
            # touched, so it still holds the previous complete snapshot.
            try:
                await temp.drop()
            except Exception:  # pragma: no cover - defensive
                pass
            raise

        try:
            await self._rename_collection(temp_name, live.name)
        except Exception as rename_error:
            logger.warning(
                "renameCollection swap unavailable (%s); using the "
                "rollback-protected copy instead", rename_error,
            )
            await self._copy_snapshot_with_rollback(documents, temp)

        return await live.count_documents({})

    async def _rename_collection(self, source: str, target: str) -> None:
        """Swap `source` into `target` in one metadata operation.

        `renameCollection` is an admin-database command; `dropTarget: true`
        drops the previous target as part of the same operation, so readers see
        the old snapshot or the new one, never a mix.
        """
        await self.db.client.get_database("admin").command({
            "renameCollection": f"{self.db.name}.{source}",
            "to": f"{self.db.name}.{target}",
            "dropTarget": True,
        })

    async def _copy_snapshot_with_rollback(
        self, documents: List[Dict[str, Any]], temp
    ) -> None:
        """
        Fallback publish path for deployments that refuse `renameCollection`.

        The previous live snapshot is read first and restored verbatim if
        anything fails, so a failure leaves the collection exactly as it was.
        The verified replacement is kept in the sibling collection when even the
        restore fails, so no data is lost.
        """
        live = self.db.activeSellerCities
        previous = await live.find({}).to_list(None)

        try:
            await live.delete_many({})
            if documents:
                await live.insert_many(documents, ordered=True)
            written = await live.count_documents({})
            if written != len(documents):
                raise RuntimeError(
                    "replacement snapshot incomplete: "
                    f"wrote {written} of {len(documents)} city records"
                )
        except Exception as copy_error:
            try:
                await live.delete_many({})
                if previous:
                    await live.insert_many(previous, ordered=False)
            except Exception as rollback_error:
                logger.error(
                    "activeSellerCities rebuild failed AND the restore failed; "
                    "the verified replacement is retained in %s. live error=%s "
                    "restore error=%s",
                    temp.name, copy_error, rollback_error,
                )
                raise RuntimeError(
                    f"rebuild failed ({copy_error}) and the previous snapshot "
                    f"could not be restored ({rollback_error}); the verified "
                    f"replacement is retained in {temp.name}"
                ) from copy_error
            logger.error(
                "activeSellerCities rebuild failed (%s); previous snapshot "
                "restored, live collection unchanged", copy_error,
            )
            raise copy_error

        try:
            await temp.drop()
        except Exception:  # pragma: no cover - defensive
            pass
    async def get_cities_with_sellers(self, limit: int = 20) -> List[Dict[str, Any]]:
        """
        Get all cities with active sellers (no query required).
        
        Used by the location dropdown to show options immediately.
        Returns cities sorted by seller count (most sellers first).
        """
        try:
            cities = await self.db.activeSellerCities.find(
                {"sellerCount": {"$gt": 0}}
            ).sort("sellerCount", -1).limit(limit).to_list(limit)
            
            return cities
        except Exception as e:
            logger.error(f"Error fetching active cities: {e}")
            return []
    
    # ==================== LOCATION AUTOCOMPLETE ====================
    
    async def get_location_suggestions(
        self,
        query: str,
        limit: int = 10,
        include_states: bool = True,
        include_pan_india: bool = True
    ) -> List[LocationSuggestion]:
        """
        Get location suggestions for autocomplete.
        
        ONLY returns cities where sellers exist (from activeSellerCities).
        
        Args:
            query: User input (e.g., "pu", "411", "maha")
            limit: Max suggestions
            include_states: Include state-level options
            include_pan_india: Include "Pan India" option
        
        Returns:
            List of structured location suggestions
        """
        suggestions = []
        query_lower = query.lower().strip()
        
        if not query_lower:
            return suggestions
        
        # 1. Check if it's a pincode (all digits, 6 chars)
        if query_lower.isdigit():
            pincode_suggestions = await self._get_pincode_suggestions(query_lower, limit)
            suggestions.extend(pincode_suggestions)
        
        # 2. Search active seller cities
        city_suggestions = await self._get_city_suggestions(query_lower, limit)
        suggestions.extend(city_suggestions)
        
        # 3. Search states (if enabled)
        if include_states:
            state_suggestions = self._get_state_suggestions(query_lower, limit)
            suggestions.extend(state_suggestions)
        
        # 4. Add Pan India option if query matches
        # `and` binds tighter than `or`, so the original single-expression form
        # evaluated as `(include_pan_india and 'pan' in q) or 'india' in q or
        # 'all' in q` — the opt-out was bypassed for "india" and "all".
        if include_pan_india and any(
            term in query_lower for term in ("pan", "india", "all")
        ):
            suggestions.append(LocationSuggestion(
                label="Pan India (All Locations)",
                type="pan_india",
                seller_count=await self._count_pan_india_sellers(),
            ))
        
        # Deduplicate and sort by seller count
        seen = set()
        unique = []
        for s in suggestions:
            key = (s.type, s.city, s.state, s.pincode)
            if key not in seen:
                seen.add(key)
                unique.append(s)
        
        unique.sort(key=lambda x: x.seller_count, reverse=True)
        
        return unique[:limit]
    
    async def _get_pincode_suggestions(self, query: str, limit: int) -> List[LocationSuggestion]:
        """Get suggestions for pincode input."""
        suggestions = []
        
        # Find cities with matching pincodes in seller data
        pipeline = [
            *_eligible_listing_stages(),
            {"$match": {
                "seller.profile.pincode": {"$regex": f"^{query}"}
            }},
            *_canonical_location_stages(),
            {"$group": {
                "_id": {
                    "pincode": "$seller.profile.pincode",
                    "city": "$sellerCity",
                    "state": "$sellerState",
                },
                "sellerIds": {"$addToSet": "$sellerId"},
            }},
            {"$project": {"sellerCount": {"$size": "$sellerIds"}}},
            {"$sort": {"sellerCount": -1, "_id.pincode": 1}},
            {"$limit": limit},
        ]

        results = await self.db.sellerListings.aggregate(pipeline).to_list(limit)

        for r in results:
            pincode = r["_id"]["pincode"]
            city = (r["_id"].get("city") or "").strip().title()
            state = (r["_id"].get("state") or "").strip().title()
            
            if pincode:
                # Get coordinates from pincode
                location = geocode_service.get_coordinates_by_pincode(pincode)
                coords = [location.longitude, location.latitude] if location else None
                
                suggestions.append(LocationSuggestion(
                    label=f"{pincode} - {city or 'Unknown'}, {state or 'Unknown'}",
                    type="pincode",
                    city=city,
                    state=state,
                    pincode=pincode,
                    coordinates=coords,
                    seller_count=r["sellerCount"],
                ))
        
        return suggestions
    
    async def _get_city_suggestions(self, query: str, limit: int) -> List[LocationSuggestion]:
        """Get city suggestions from activeSellerCities AND directly from seller listings."""
        suggestions = []
        seen_cities = set()
        
        # 1. Search cities from activeSellerCities collection
        cities = await self.db.activeSellerCities.find({
            "$or": [
                {"city": {"$regex": query, "$options": "i"}},
                {"state": {"$regex": query, "$options": "i"}}
            ],
            "sellerCount": {"$gt": 0}
        }).sort("sellerCount", -1).limit(limit).to_list(limit)
        
        for c in cities:
            city_key = (c['city'], c['state'])
            if city_key not in seen_cities:
                seen_cities.add(city_key)
                suggestions.append(LocationSuggestion(
                    label=f"{c['city']}, {c['state']}",
                    type="city",
                    city=c["city"],
                    state=c["state"],
                    coordinates=c.get("coordinates"),
                    seller_count=c["sellerCount"]
                ))
        
        # 2. Also search directly in seller listings (in case activeSellerCities is stale)
        # This ensures new sellers' locations show up immediately
        listings_pipeline = [
            *_eligible_listing_stages(),
            *_canonical_location_stages(),
            {"$match": {"$or": [
                {"sellerCity": {"$regex": query, "$options": "i"}},
                {"sellerState": {"$regex": query, "$options": "i"}},
            ]}},
            {"$match": {"sellerCity": {"$nin": ["", None]}}},
            {"$group": {
                "_id": {"city": "$sellerCity", "state": "$sellerState"},
                "sellerIds": {"$addToSet": "$sellerId"},
            }},
            {"$project": {"sellerCount": {"$size": "$sellerIds"}}},
            {"$sort": {"sellerCount": -1, "_id.city": 1}},
            {"$limit": limit},
        ]
        
        listing_cities = await self.db.sellerListings.aggregate(listings_pipeline).to_list(limit)
        
        for lc in listing_cities:
            city = (lc["_id"].get("city") or "").strip().title()
            state = (lc["_id"].get("state") or "").strip().title()
            city_key = (city, state)
            
            if city and state and city_key not in seen_cities:
                seen_cities.add(city_key)
                # Try to get coordinates from known city data
                coords = None
                if state and state.lower() in [s.lower() for s in STATE_COORDINATES.keys()]:
                    for s, c in STATE_COORDINATES.items():
                        if s.lower() == state.lower():
                            coords = c
                            break
                
                suggestions.append(LocationSuggestion(
                    label=f"{city}, {state}",
                    type="city",
                    city=city,
                    state=state,
                    coordinates=coords,
                    seller_count=lc["sellerCount"],
                ))
        
        return suggestions
    
    def _get_state_suggestions(self, query: str, limit: int) -> List[LocationSuggestion]:
        """Get state suggestions from static list."""
        suggestions = []
        
        for state, coords in STATE_COORDINATES.items():
            if query in state.lower():
                suggestions.append(LocationSuggestion(
                    label=state.title(),
                    type="state",
                    state=state.title(),
                    coordinates=[coords[1], coords[0]],  # [lng, lat]
                    seller_count=0  # Will be populated from DB if needed
                ))
        
        return suggestions[:limit]
    
    # ==================== NEARBY SUGGESTIONS ====================
    
    async def get_nearby_cities(
        self,
        city: str = None,
        state: str = None,
        pincode: str = None,
        limit: int = 5
    ) -> List[LocationSuggestion]:
        """
        Get nearby cities with active sellers.
        
        Used when buyer searches a city without sellers.
        
        "No sellers onboarded yet in Nashik.
         Showing nearby cities: Pune, Mumbai, Aurangabad"
        """
        # Get coordinates for the searched location
        target_coords = None
        
        if pincode:
            location = geocode_service.get_coordinates_by_pincode(pincode)
            if location:
                target_coords = (location.latitude, location.longitude)
        
        if not target_coords and city:
            location = geocode_service.get_coordinates_by_city(city)
            if location:
                target_coords = (location.latitude, location.longitude)
        
        if not target_coords:
            # Can't calculate distance, return top cities by seller count
            cities = await self.db.activeSellerCities.find(
                {"sellerCount": {"$gt": 0}}
            ).sort("sellerCount", -1).limit(limit).to_list(limit)
            
            return [
                LocationSuggestion(
                    label=f"{c['city']}, {c['state']}",
                    type="city",
                    city=c["city"],
                    state=c["state"],
                    coordinates=c.get("coordinates"),
                    seller_count=c["sellerCount"]
                )
                for c in cities
            ]
        
        # Get all active seller cities and calculate distance
        cities = await self.db.activeSellerCities.find(
            {"sellerCount": {"$gt": 0}, "coordinates": {"$ne": None}}
        ).to_list(None)
        
        # Calculate distance for each
        cities_with_distance = []
        for c in cities:
            if c.get("coordinates"):
                # coordinates are [lng, lat]
                city_coords = (c["coordinates"][1], c["coordinates"][0])
                distance = geocode_service.calculate_distance_km(
                    target_coords[0], target_coords[1],
                    city_coords[0], city_coords[1]
                )
                cities_with_distance.append((c, distance))
        
        # Sort by distance
        cities_with_distance.sort(key=lambda x: x[1])
        
        # Return closest cities
        return [
            LocationSuggestion(
                label=f"{c['city']}, {c['state']} ({int(dist)} km away)",
                type="city",
                city=c["city"],
                state=c["state"],
                coordinates=c.get("coordinates"),
                seller_count=c["sellerCount"]
            )
            for c, dist in cities_with_distance[:limit]
        ]
    
    async def check_sellers_in_location(
        self,
        city: str = None,
        state: str = None,
        pincode: str = None
    ) -> Dict[str, Any]:
        """
        Check if sellers exist in a location.
        
        Returns:
            {
                "hasSellers": bool,
                "sellerCount": int,
                "nearbyAlternatives": [...] if no sellers
            }
        """
        seller_count = 0
        
        if city:
            result = await self.db.activeSellerCities.find_one({
                "city": {"$regex": f"^{city}$", "$options": "i"},
                "sellerCount": {"$gt": 0}
            })
            if result:
                seller_count = result["sellerCount"]
        elif state:
            # Count all cities in state
            pipeline = [
                {"$match": {"state": {"$regex": f"^{state}$", "$options": "i"}}},
                {"$group": {"_id": None, "total": {"$sum": "$sellerCount"}}}
            ]
            result = await self.db.activeSellerCities.aggregate(pipeline).to_list(1)
            if result:
                seller_count = result[0]["total"]
        
        if seller_count > 0:
            return {
                "hasSellers": True,
                "sellerCount": seller_count,
                "nearbyAlternatives": []
            }
        
        # No sellers - get nearby alternatives
        nearby = await self.get_nearby_cities(city=city, state=state, pincode=pincode)
        
        return {
            "hasSellers": False,
            "sellerCount": 0,
            "message": f"No sellers onboarded yet in {city or state or pincode}",
            "nearbyAlternatives": [
                {
                    "label": n.label,
                    "city": n.city,
                    "state": n.state,
                    "sellerCount": n.seller_count
                }
                for n in nearby
            ]
        }


# Factory function to create service
def create_seller_location_service(db):
    return SellerLocationService(db)
