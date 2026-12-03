"""V20 idempotency and safety regression (no database, no network).

Drives the REAL V20 functions (build_slug_plan, apply_slug_writes,
validate_existing_slug, generate_unique_slug) against an in-memory fake that
implements only the Mongo calls those functions make. A second plan-and-apply
run must be a no-op, valid slugs must never change, and dry-run must never
write. This test cannot reach any real database.
"""
import asyncio
import copy
import os
import sys

from bson import ObjectId

_BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, _BACKEND)

import migrations.V20_backfill_category_slugs as v20  # noqa: E402


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, key, direction=1):
        self._docs = sorted(self._docs, key=lambda d: d[key] if key in d else None)
        return self

    def __aiter__(self):
        async def gen():
            for doc in self._docs:
                yield copy.deepcopy(doc)
        return gen()


class _FakeCategories:
    def __init__(self, docs):
        self.docs = [copy.deepcopy(d) for d in docs]
        self.writes = 0

    def _matches(self, doc, flt):
        for key, cond in flt.items():
            if key == "_id":
                if doc.get("_id") != cond:
                    return False
            elif key == "slug" and isinstance(cond, dict) and "$in" in cond:
                # Mongo: a missing field matches a $in list that contains null.
                value = doc.get("slug", None)
                if value not in cond["$in"]:
                    return False
            else:
                if doc.get(key) != cond:
                    return False
        return True

    def find(self, flt=None, projection=None):
        flt = flt or {}
        return _Cursor([d for d in self.docs if self._matches(d, flt)])

    async def count_documents(self, flt):
        return len([d for d in self.docs if self._matches(d, flt)])

    async def distinct(self, key):
        return [d[key] for d in self.docs if key in d]

    async def find_one(self, flt, projection=None):
        for d in self.docs:
            if self._matches(d, flt):
                return copy.deepcopy(d)
        return None

    async def update_one(self, flt, update):
        for d in self.docs:
            if self._matches(d, flt):
                for k, v in update.get("$set", {}).items():
                    d[k] = v
                self.writes += 1

                class _R:
                    modified_count = 1
                return _R()

        class _R0:
            modified_count = 0
        return _R0()


class _FakeDb:
    def __init__(self, docs):
        self.categories = _FakeCategories(docs)


def _run(coro):
    return asyncio.run(coro)


def _snapshot(db):
    return sorted((str(d["_id"]), d.get("slug", "__absent__")) for d in db.categories.docs)


def test_second_plan_after_apply_is_empty_and_writes_nothing():
    docs = [
        {"_id": ObjectId(), "name": "Cable Glands"},
        {"_id": ObjectId(), "name": "Fans", "slug": None},
        {"_id": ObjectId(), "name": "Pumps", "slug": "pumps"},
    ]
    db = _FakeDb(docs)

    plan, _backup = _run(v20.build_slug_plan(db))
    assert len(plan) == 2, "only the two un-slugged categories are planned"
    _run(v20.apply_slug_writes(db, plan))
    after_first = _snapshot(db)

    plan2, _backup2 = _run(v20.build_slug_plan(db))
    assert plan2 == [], "a second plan must be empty"
    db.categories.writes = 0
    result = _run(v20.apply_slug_writes(db, plan2))
    assert result == {"updated": 0, "conflicts": []}
    assert db.categories.writes == 0
    assert _snapshot(db) == after_first


def test_existing_valid_slugs_are_never_changed():
    docs = [
        {"_id": ObjectId(), "name": "Pumps", "slug": "pumps"},
        {"_id": ObjectId(), "name": "Pumps 2", "slug": "pumps-custom-2"},
        {"_id": ObjectId(), "name": "Valves"},
    ]
    db = _FakeDb(docs)
    before = {str(d["_id"]): d.get("slug") for d in db.categories.docs if "slug" in d}
    plan, _ = _run(v20.build_slug_plan(db))
    _run(v20.apply_slug_writes(db, plan))
    after = {str(d["_id"]): d.get("slug") for d in db.categories.docs if "slug" in d}
    for key, value in before.items():
        assert after[key] == value, f"valid slug {value!r} must be preserved"


def test_dry_run_plan_does_not_write():
    db = _FakeDb([{"_id": ObjectId(), "name": "Cable Glands"}])
    before = _snapshot(db)
    plan, backup = _run(v20.build_slug_plan(db))
    assert plan and backup, "dry-run still computes the plan"
    assert db.categories.writes == 0
    assert _snapshot(db) == before


def test_generated_slugs_are_deterministic_and_unique():
    names = ["Cable Glands", "Cable Glands", "Cable  Glands!"]
    taken = set()
    out = []
    for i, name in enumerate(names):
        slug = v20.generate_unique_slug(name, taken, f"{i:024x}")
        taken.add(slug)
        out.append(slug)
    assert out == ["cable-glands", "cable-glands-2", "cable-glands-3"]
    again = []
    taken2 = set()
    for i, name in enumerate(names):
        s = v20.generate_unique_slug(name, taken2, f"{i:024x}")
        taken2.add(s)
        again.append(s)
    assert again == out


def test_generated_slug_is_never_objectid_like_or_empty():
    oid_name = "0123456789abcdef01234567"
    slug = v20.generate_unique_slug(oid_name, set(), "ffffffffffffffffffffffff")
    assert not v20.is_objectid_like(slug)
    assert v20.SLUG_FORMAT_RE.fullmatch(slug)
    fallback = v20.generate_unique_slug("!!!", set(), "ffffffffffffffffffffffff")
    assert fallback == "category-ffffffff"


def test_invalid_existing_slug_fails_closed_before_any_plan():
    db = _FakeDb([{"_id": ObjectId(), "name": "Pumps", "slug": "Pumps Bad"}])
    try:
        _run(v20.build_slug_plan(db))
    except v20.InvalidExistingSlugs:
        pass
    else:
        raise AssertionError("an invalid existing slug must fail closed")
    assert db.categories.writes == 0
