# SEO Version Migration Hardening — D2 and D3

Branch `feature/seo-product-visibility`. No commit, push, merge or deploy.
SEO status and version remain independent of public product visibility.

## D2 — non-numeric `seoVersion` compatibility

**Defect.** MongoDB `$lt` orders by BSON type rank before value, and every string
sorts above every number. `_version_gap_clause()` compared the raw field against
the numeric `SEO_VERSION`, so a product holding `"1"` was never `< 8` and was
stranded forever. The worker's `should_regenerate_seo()` had the mirror defect in
Python: `"1" < 8` raises `TypeError`.

**Fix.** Both sides compare a normalised numeric view.

| Location | Expression |
|---|---|
| `seo_refresh_reconciler._version_number_expr` | `{"$convert": {"input": "$<field>", "to": "double", "onError": 0, "onNull": 0}}` |
| `seo_service.seo_version_number` | `float()` for int/float/numeric string; `0.0` for None, bool, unparseable, other types |

`onError: 0` and `onNull: 0` mean a malformed or absent version becomes 0 — the
existing fail-closed "never versioned" state — and can never fail the query.
Product documents are not rewritten; the conversion is read-only.

**Before / after**, with `SEO_VERSION = 8`:

| Stored `seoVersion` | Before | After |
|---|---|---|
| `1` (int) | outdated | outdated |
| `2.5` (double) | outdated | outdated |
| `"1"` (string) | **not outdated — stranded** | outdated |
| `"8"` (string) | not outdated | not outdated |
| `"not-a-version"` | not outdated | outdated (fail closed) |
| `null` | outdated | outdated |
| missing | outdated | outdated |
| `99` (future) | not outdated | not outdated |

## D1 — rejected products: outdated but conditionally retryable

`seoVersion` advances only when validation returns APPROVED. `seoAttemptedVersion`
records the version that was attempted, successful or not.

A rejected product therefore keeps an old `seoVersion` and is genuinely outdated,
but `seoAttemptedVersion` equals the deployed version, which suppresses the
version-gap branch of `_stale_filter()`. It is **not** re-enqueued on every tick.
There is no reconciliation loop and no unbounded retry for rejected content.

It becomes eligible again only when:

1. its source data changes — the pre-existing freshness branch
   (`$updatedAt > $seoFreshAt`) picks it up; or
2. a newer `SEO_VERSION` is released — the attempted version falls behind again.

## D3 — failure classification

`failureClass` is recorded on the job (`seo_refresh_jobs`). It is informational:
it never drives the retry decision, which stays entirely in
`fail_retryable` / `fail_permanent`.

| Class | Cause | Retry behaviour |
|---|---|---|
| `permanent` | product deleted or malformed id, product has no name, unsupported entity type | `FAILED` immediately, `nextAttemptAt: null`; `failureReason` names the cause |
| `transient` | database/network fault, unknown exception, source changed mid-generation | unchanged bounded backoff (`30s * 2^(n-1)`, capped at 6h, `MAX_ATTEMPTS = 5`), then `FAILED` with `retryExhausted: true` |
| `quality_rejected` | generation ran and the quality gate rejected the text | job `COMPLETED`; `REJECTED` status and `seoAttemptedVersion` persisted on the product; never retried |

Soft-deleted products (`isDeleted: true` or `deletedAt` set) are excluded from
`_stale_filter()`, so they no longer create a job per tick, and a job already open
when the product is deleted closes with `outcome: "SOURCE_SOFT_DELETED"`.

Retry limits were not changed.
