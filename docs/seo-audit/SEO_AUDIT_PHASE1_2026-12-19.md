# UdyogConnect — Phase 1 SEO Audit (read-only)

**Date:** 2026-12-19
**Branch audited:** `main` @ `d878cd0` (worktree `C:/GitRepos/midconnect-visibility-release`)
**Production measured:** https://udyogconnect.in (apex) — 2026-12-19
**Changes made by this audit:** none to source. One documentation file (this one) added.

---

## 0. Highest-priority constraint — verified intact

| Check | Command | Result |
|---|---|---|
| Visibility release merged into main | `git log --oneline -1 -- services/publication_eligibility.py` | `5371dbe fix: restore public product visibility and decouple SEO lifecycle` |
| Nine public seller gates present | `PUBLIC_SELLER_CONDITION_DESCRIPTIONS` | 9 entries |
| Gate keys returned | `seller_visibility_gates({})` | `sellerRole, gstVerification, gstNumber, gstStatus, sellerStatus, sellerAccount, accountActive, …` |
| No SEO gate on public product paths | grep `category_version_lookup_stages` / `product_is_category_current` over `routers/ services/ server.py` (excluding seo_refresh*, seo_category_events.py) | only a stale `.pyc` hit — **no code gate** |
| Visibility/SEO independence suite | `pytest backend/tests/regression/test_release_visibility_seo_independence_db.py` | **8 passed** |

> Note on an earlier failure: a first run reported `6 failed`. Cause was **MongoDB not listening on 127.0.0.1:27117** (`pymongo.errors.ServerSelectionTimeoutError … WinError 10061`), thrown during test seeding, not product logic. With the disposable `mongod` 7.0.14 started, the suite is 8/8 green. No code defect.

**Conclusion: SEO is already fully decoupled from product visibility. Nothing in this plan touches it.**

---

## 1. Production sitemap — measured, not assumed

`curl https://udyogconnect.in/sitemap.xml` → HTTP 200, 139 `<loc>` entries.

| Type | Claimed baseline | **Actual** | Gap |
|---|---|---|---|
| Static | 8 | 8 | — |
| Category | 9 | **0** | **−9 (100%)** |
| Product | 48 | 48 | — |
| City `/in/<city>` | 1,620 | **36** | −1,584 |
| Price `/price/in/<city>` | 1,620 | **47** (price + suppliers combined) | −1,573 |
| Supplier | 1,620 | **0 dedicated** | −1,620 |
| **Total** | **4,925** | **139** | **−4,786 (97% missing)** |

`www.udyogconnect.in/sitemap.xml` → **307** to apex. Apex is canonical (intended).

**The 4,925 figure is not reachable from this repo — it requires a running instance with data.** The numbers above are the live sitemap, so they are the true current state.

---

## 2. Confirmed defects (with code references)

### D1 — Categories have no slug; zero category URLs are indexable ★ critical
- `GET /api/categories` returns 9 categories. Response keys: `_id, description, icon, image, listingCount, name`. **No `slug` field on any of the 9.**
- `frontend/src/lib/sitemapUrls.ts:47` `CATEGORY_SLUG_FORMAT_RE` and `:90 buildCategorySitemapRecords` emit only **persisted** slugs; a category without one is excluded (by design, correctly).
- ⇒ `sitemap.ts` emits **0** `/categories/*` URLs.
- `frontend/src/app/categories/page.tsx:50-52` falls back to `/categories/${category._id}` when no slug exists.
- Measured: `/categories/cleaning-products` → **404**; `/categories/69ad66b0122cd6fb5d8847d6` → **HTTP 200 with `<title>Redirecting...</title>`, no canonical, no robots** — a **soft-404**.
- Source: `categories/[slug]/page.tsx:67` returns `{ title: 'Redirecting...' }` for any 24-hex id, and `:134` attempts a client-side lookup. `category/[id]/page.tsx` → 404 for the same id.

### D2 — `/categories` index page is client-rendered and has no metadata ★ high
- `frontend/src/app/categories/page.tsx:1` is `'use client'` with `useState/useEffect`.
- Measured HTML: **0** `href="/categories/…"` links, no category names in the source, **no canonical**, title falls back to the generic `UdyogConnect - India's Industrial Marketplace`.
- Consequence: the only hub that should distribute PageRank into category pages ships an empty shell to Googlebot.

### D3 — Product pages: descriptive content and internal links are client-only ★ critical
- `frontend/src/app/products/[slug]/(main)/ProductPageClient.tsx:1` is `'use client'`; the server shell `(main)/page.tsx` renders only a hero.
- Measured server HTML of a live product page: **111 visible words**, `seo-content` **absent**, `href` to other products **0**, to `/categories/*` **0**, to `/in/<city>` **0**, intent links **0**.
- The 400–800-word `seoContent` and `internalLinks` (category, similar products, city pages, intent pages) only appear after hydration.
- Positive: canonical, `robots: index,follow`, title, `Product` + `AggregateOffer` + `BreadcrumbList` + `FAQPage` + `Organization` JSON-LD **are** in the server HTML.

### D4 — Canonical disagreement on city and intent pages ★ high
- Backend `services/city_seo_service.py:265` — `canonical_url = f"{SITE_URL}/products/{product_slug}"` with comment *"always the main product page (prevents duplicate indexing)"*; emitted as `seo.canonicalUrl` (`:347`).
- Frontend **ignores it**:
  - `products/[slug]/in/[city]/page.tsx:18-25` uses `data.seo?.pageUrl || data.seo?.cityPageUrl` — the **city URL** — as canonical.
  - `products/[slug]/[intent]/in/[city]/page.tsx:28-36` uses `data.seo?.pageUrl` — the **intent URL** — and always `robots: { index: true }` (`:45`).
- Measured: `/products/acdb-…/in/mumbai` canonical = itself (not the product page); title `Top ACDB in Mumbai (2026)`, robots `index, follow`.
- Result: near-duplicate city × intent pages self-canonicalise and are indexed, contradicting the backend's stated intent. Classic doorway risk. Only `price` and `suppliers` are in the sitemap, but all 5 intents (`price, buy, suppliers, wholesale, cheap`) are crawlable via on-page links (`seo_service.py:1413`, 15 links/product).

### D5 — `/products` listing has no canonical ★ medium
- `frontend/src/app/products/page.tsx:6-9` — static `metadata`, **no `alternates.canonical`**. Measured: no canonical tag. 48 product links are server-rendered (good).

### D6 — Supplier/seller pages are not indexable by design, but not excluded either ★ medium
- No `/suppliers/<x>` public route exists. The nearest is `seller-catalog/[slug]/page.tsx` (has `generateMetadata`, no canonical/noindex policy verified in sitemap) and `ep/[slug]`.
- **Neither appears in the sitemap**, and neither is a "supplier page" in the sense of the 1,620 baseline. The 1,620 "supplier" URLs in the baseline most likely meant the `suppliers` *intent* URLs, not seller pages.

### D7 — Price/supplier page types: no fabricated data (good), but thin coverage
- `city_seo_service.py:461` emits real price text only when `min_price` exists (`Prices for … start from ₹{min_price}`). No invented prices. `test_seo_jsonld_correctness.py` already asserts no invented `offers`/`availability`/brand/rating.
- Coverage is 47 intent URLs, not 3,240 — because intent pages require an eligible seller-backed (product, city) pair.

### D8 — Stale docstring in `server.py` ★ low
- `server.py:14252-14257` documents `mode=all` as *"every active product × TOP_CITIES … new products get indexable city URLs day 1"*, but the implementation below it calls `fetch_eligible_pairs` (seller-backed only). Contradictory documentation.

---

## 3. Files that will need changes (proposed scope)

| # | File | Change | Defect |
|---|---|---|---|
| 1 | `backend/services/seo_service.py` or a new `category_slug_service.py` | Deterministic read-only name→slug resolver | D1 |
| 2 | `backend/server.py` (`/api/categories`) | Include derived `slug` in the response (additive field) | D1 |
| 3 | `frontend/src/app/categories/page.tsx` | Server component: `generateMetadata`, canonical, SSR category links | D2 |
| 4 | `frontend/src/app/categories/[slug]/page.tsx` | 308-redirect ObjectId URLs to slug; 404 when unresolvable (kill soft-404) | D1 |
| 5 | `frontend/src/app/products/[slug]/(main)/page.tsx` | Server-render `seoContent` + `InternalLinksSection` | D3 |
| 6 | `frontend/src/app/products/[slug]/[intent]/in/[city]/page.tsx` | Honour backend canonical / add index-eligibility flag | D4 |
| 7 | `frontend/src/app/products/[slug]/in/[city]/page.tsx` | Honour backend canonical when content is not unique | D4 |
| 8 | `backend/services/city_seo_service.py` | Emit `indexEligible` per page (additive) | D4 |
| 9 | `frontend/src/app/products/page.tsx` | Add canonical + pagination-aware metadata | D5 |
| 10 | `backend/server.py` | Correct the `mode=all` docstring | D8 |
| 11 | `backend/tests/regression/*`, `frontend/tests/seo/*` | Regression tests per change | all |

---

## 4. Proposed changes and expected benefit

**P1 (critical) — Category slug resolution, code-only, no DB migration.**
Derive slugs deterministically (`name → lowercase, non-alnum → '-', collapse`) behind an explicit uniqueness check; expose as an additive `slug` field on `/api/categories`; have `/categories/<ObjectId>` 308 to `/categories/<slug>`. Removes the need to write to `category` documents, so no migration is required and nothing about products changes.
*Benefit:* category pages enter the sitemap (0 → 9) and become reachable. Category hubs are the strongest internal-linking surface on a B2B catalogue.

**P2 — Make `/categories` an SSR page** with `generateMetadata`, self-canonical and server-rendered category links.
*Benefit:* Googlebot gets crawlable links to every category without executing JS.

**P3 — Server-render product body content.** Move `seoContent` and `InternalLinksSection` into the server shell (data is already fetched server-side for the hero, so this is a render move, not a new fetch).
*Benefit:* 111 → 400+ words per product in the crawled HTML, plus real internal links to category, city and similar products. Largest single ranking lever.

**P4 — Align canonical policy on city/intent pages.** Add `indexEligible` to the backend payload; frontend self-canonicalises only when `indexEligible === true`, otherwise emits `rel=canonical` to the product page and `robots: noindex,follow`. Sitemap already emits only `price`/`suppliers`; keep that.
*Benefit:* consolidates duplicate signals onto the product page, removes doorway exposure, keeps every URL live and buyer-reachable. **Indexability only — no product is hidden from the marketplace or from `/api/products`.**

**P5 — `/products` canonical + pagination.** Add self-canonical; if paginated, `?page=n` self-canonical with `rel=prev/next` semantics or canonical-to-page-1 only when content duplicates.

**P6 — Optional: seller-catalog pages** get real metadata and enter the sitemap only if the seller passes the existing 9-gate public policy (read-only reuse; no new condition).

---

## 5. Product visibility impact assessment

| Change | Effect on `/api/products`, search, filters, detail API | Effect on which products are publicly visible |
|---|---|---|
| P1 category slug | none | none |
| P2 `/categories` SSR | none | none |
| P3 product SSR content | none (seoContent already in the `/seo` payload) | none |
| P4 canonical/noindex | none | **none — URL stays live and indexable-by-choice; product page unchanged** |
| P5 `/products` canonical | none | none |
| P6 seller-catalog metadata | none | none (reuses existing 9 gates read-only) |

No change touches `publication_eligibility.py`, `publication_decision.py`, `enterprise_products.py`, GST/verification rules, or any visibility query. Sitemap inclusion remains a **separate** concern from marketplace visibility, exactly as required.

---

## 6. Regression test plan

1. Re-run `test_release_visibility_seo_independence_db.py` (8 tests) — must stay 8/8.
2. Re-run `test_seo_jsonld_correctness.py` — no invented price/availability/brand/rating.
3. New: category slug derivation is deterministic and collision-safe; `/categories/<ObjectId>` 308s; unresolvable → 404.
4. New: `/categories` server HTML contains N `href="/categories/…"` links and a canonical.
5. New: product server HTML contains `seo-content` and ≥1 internal product link (SSR assertion, no JS).
6. New: intent/city page emits `noindex` when `indexEligible !== true`, self-canonical when `true`.
7. New: sitemap emits 0 intent URLs for non-eligible pairs (existing `sitemap-truncation`/`sitemap-lastmod` still green).
8. Before/after: `curl /api/products` and `/api/products/{id}` byte-compare (same DB, same context).

---

## 7. Limits of this audit

- Production counts are live HTTP measurements (2026-12-19), not a DB query — no production DB access was used.
- Frontend `npm run test:seo` was **not** executed: `frontend/node_modules` is absent.
- No Core Web Vitals / CrUX data was measured; no Search Console or analytics access.
- "1,620 supplier pages" in the baseline could not be matched to any route in this codebase.
