"""
P0.3 listing field consistency — `is_active` (canonical) vs `isActive` (mirror).

Drives the REAL SellerListingRepository status methods against an in-memory
fake collection (no database). Asserts every status-changing path leaves the
two fields equal, so readers that filter on either field agree.
"""
import asyncio
import sys as _sys
from pathlib import Path as _Path
from types import SimpleNamespace

from bson import ObjectId

_BACKEND = _Path(__file__).resolve().parents[2]
if str(_BACKEND) not in _sys.path:
    _sys.path.insert(0, str(_BACKEND))

from repositories.seller_listing_repository import SellerListingRepository  # noqa: E402


class _FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def _match(self, doc, query):
        for k, v in query.items():
            if k == "_id" or k == "sellerId":
                if doc.get(k) != v:
                    return False
            elif doc.get(k) != v:
                return False
        return True

    def _apply(self, doc, update):
        for k, v in update.get("$set", {}).items():
            doc[k] = v

    async def find_one(self, query):
        for d in self.docs:
            if self._match(d, query):
                return dict(d)
        return None

    async def find_one_and_update(self, query, update, return_document=False):
        for d in self.docs:
            if self._match(d, query):
                self._apply(d, update)
                return dict(d)
        return None

    async def update_one(self, query, update):
        for d in self.docs:
            if self._match(d, query):
                self._apply(d, update)
                return SimpleNamespace(modified_count=1, matched_count=1)
        return SimpleNamespace(modified_count=0, matched_count=0)

    async def update_many(self, query, update):
        n = 0
        for d in self.docs:
            if self._match(d, query):
                self._apply(d, update)
                n += 1
        return SimpleNamespace(modified_count=n)

    async def delete_one(self, query):
        return SimpleNamespace(deleted_count=0)


def _repo(status, seller):
    doc = {
        "_id": ObjectId(),
        "sellerId": seller,
        "status": status,
        "is_active": status == "active",
        "isActive": status == "active",
    }
    fake = _FakeCollection([doc])
    repo = SellerListingRepository.__new__(SellerListingRepository)
    repo.collection = fake
    return repo, fake.docs[0]


def _assert_mirror(doc):
    assert doc["isActive"] is doc["is_active"], (
        f"contradictory listing fields: status={doc.get('status')!r} "
        f"is_active={doc.get('is_active')!r} isActive={doc.get('isActive')!r}"
    )
    assert doc["is_active"] == (doc["status"] == "active")


def test_toggle_status_keeps_both_fields_equal_in_both_directions():
    seller = ObjectId()
    repo, doc = _repo("active", seller)
    asyncio.run(repo.toggle_status(str(doc["_id"])))
    assert doc["status"] == "inactive"
    _assert_mirror(doc)
    asyncio.run(repo.toggle_status(str(doc["_id"])))
    assert doc["status"] == "active"
    _assert_mirror(doc)


def test_archive_via_delete_clears_both_fields():
    seller = ObjectId()
    repo, doc = _repo("active", seller)
    ok = asyncio.run(repo.delete(str(doc["_id"]), hard_delete=False))
    assert ok is True
    assert doc["status"] == "archived"
    assert doc["is_active"] is False and doc["isActive"] is False


def test_bulk_status_update_keeps_both_fields_equal():
    seller = ObjectId()
    repo, doc = _repo("active", seller)
    count = asyncio.run(repo.bulk_update_status(str(seller), "paused"))
    assert count == 1
    assert doc["status"] == "paused"
    _assert_mirror(doc)
    asyncio.run(repo.bulk_update_status(str(seller), "active"))
    _assert_mirror(doc)
    assert doc["is_active"] is True
