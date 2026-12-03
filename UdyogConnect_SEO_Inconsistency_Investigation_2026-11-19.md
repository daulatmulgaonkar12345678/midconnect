# UdyogConnect SEO Inconsistency Investigation Report
**Date:** 2026-11-19 (investigation; all live probes 2026-11-19 ~11:15–11:35 UTC unless noted)
**Scope:** READ-ONLY investigation. No source files, database records, git state, or external configuration were modified. The only file created is this report.
**Repo state at investigation:** branch `main`, HEAD `1361da5` ("Improve SEO architecture, sitemap integrity, and supplier accuracy"), working tree clean except `.exvisit/` (untouched).
**Website:** https://www.udyogconnect.in/ (canonical host per live redirects: `https://udyogconnect.in`, apex)

---

## A. Executive Summary

UdyogConnect's SEO health is **structurally improving but materially inconsistent** between what the codebase now emits, what production serves, and what Google has in its index.

**Verified, most important issues:**

1. **Domain signal split (HIGH):** The canonical host is the apex domain (`https://udyogconnect.in`): every `www` URL 307-redirects to apex, robots.txt and the live sitemap both declare apex. However, server-rendered HTML on key pages (base product page, city page) still carries **www-host canonical URLs and og:url** — served from a stale ISR/SEO cache generated before the apex switch. Canonical tags disagree with redirects, sitemap and robots.txt on the same page. This is the single most likely cause of GSC's "duplicate without user-selected canonical / alternate page with canonical" population.
2. **`/_next/image` returns HTTP 402 sitewide (CRITICAL):** Next.js image optimization on Vercel fails (402 = image optimization quota/billing state); the direct Cloudinary source returns 200. Every Next-optimized image on product pages is broken, images render as broken placeholders, and Google cannot see valid product images — a direct cause of Product-snippet "missing image" class warnings, crawl waste, and the absence of Core Web Vitals field data.
3. **Base product pages are 100% client-rendered shells (HIGH):** `/products/{slug}` initial HTML has 0 `<h1>`, a "Loading product..." placeholder, and all content arrives only after hydration ('use client' 1,676-line page.tsx). Google must execute JS to see price, availability and offers — the classic root cause of Product snippets "missing field price/availability/image" invalid items and Merchant-listings validation failures.
4. **Merchant-listing-ineligible schema on an enquiry marketplace (HIGH, data-model dependent):** Product JSON-LD (backend `seo_service.py`, `city_seo_service.py`) emits `Offer`/`AggregateOffer` with `availability: InStock` hardcoded, a `PriceSpecification` with `"Request Quote"` (invalid price value), `seller: "Verified Suppliers on UdyogConnect"`, `brand: "Various Manufacturers"`, and no GTIN/MPN/shipping/returns. UdyogConnect has no checkout; these are enquiry-only marketplace pages. 211 Merchant-listing invalid items are therefore **structurally expected** and cannot be fixed by fabricating merchant attributes.
5. **Sitemap / index inventory mismatch (MEDIUM–HIGH):** Live sitemap is 189 clean, apex-hosted, eligibility-gated URLs, but GSC knows ~8,868 URLs (3,066 indexed / 5,802 not indexed). The gap is dominated by **legacy Google-held inventory** (thousands of unqualified www-host city/intent URLs published by earlier sitemap versions, plus legacy singular `/product/` URLs now 307-redirected). Most of the 5,802 is *not* a current defect — it is Google processing a pruned, redirected legacy inventory.
6. **Category slug duplication in sitemap (MEDIUM):** 81 `/categories/*` URLs vs 10 real categories — the slug generator emits variant/duplicate slugs.
7. **Residual count-semantics bugs (MEDIUM):** "14 sellers found" heading mislabels 14 listings from 1 seller (F1 chip says "1 Seller" correctly); duplicate tiered listing records inflate `offerCount`, variant counts and price spreads.
8. **Seller-catalog pages lack SSR content signals (MEDIUM):** `/seller-catalog/r-s-enterprises` returns 200 with SSR title but 0 canonical, 0 JSON-LD, 0 H1 in raw HTML — CSR-only body. Its −76% impressions trend cannot be attributed to a technical defect from repo evidence alone (no GSC export available); CSR thinness and stale/redirected legacy inventory are plausible contributing factors, unproven.

**What is verified correct:** apex↔www redirects (single 307 hop), trailing-slash 308, legacy `/product/` → `/products/` redirect, robots.txt allow/disallow rules, sitemap eligibility gating and fail-loud behavior, F1–F3 backend fixes live (zero-supply city 404, seller-count single source, sitemap gating), city-page renderer SSR with single H1 and visible FAQ.

**What cannot be verified from the repository:** item-level GSC error reasons for the 209/211 reports, per-URL indexing categories, the exact −76% attribution for r-s-enterprises, and search-performance metrics (no GSC exports were provided/accessible). Section 8 conclusions are deliberately evidence-limited.

---

## B. Findings Table

| ID | Issue | Evidence | Root Cause | Severity | Impact | Confidence |
|---|---|---|---|---|---|---|
| F-01 | `/_next/image` returns HTTP 402 sitewide while direct Cloudinary sources return 200 | curl `/_next/image?url=...` → 402 on ~60+ resources of the VFD page; direct image URL → 200; broken-image placeholders in rendered screenshots | Vercel image-optimization quota/billing state; no repo-side code defect in `next.config.ts` patterns themselves | **Critical** | All product images invisible to Google + users; Product snippets "missing image"; CWV field data absent; crawl waste | Verified (live probe) |
| F-02 | Base product page `/products/{slug}` raw HTML: 0 H1, "Loading product...", all content CSR-only | curl of raw HTML: 39KB, `robots: index,follow`, SSR JSON-LD present (from `(main)/layout.tsx`) but page body is placeholder; hydrated render full; `page.tsx` is 'use client', 1,676 lines | Page component is client-side; only layout-injected JSON-LD is SSR | **High** | Google must render JS to see price/availability/offers → Product snippet warnings, slow/soft indexing of 48 product pages | Verified (raw HTML + hydrated render) |
| F-03 | Canonical/og:url on live product & city pages use **www** host while redirects, sitemap, robots.txt use **apex** | Raw HTML of `/products/vfd-…-supplier-india` and `/products/…/in/noida`: canonical `https://www.udyogconnect.in/...`; robots.txt + 189-URL sitemap: 100% apex | Stale ISR cache (`revalidate 3600` + long-lived cached SEO payloads) generated before apex switch; partial propagation of apex change | **High** | Conflicting canonical signals → GSC "Alternate page with canonical"/"Duplicate" clusters; dilutes apex consolidation | Verified (live HTML vs live sitemap/robots) |
| F-04 | Merchant-listing-ineligible Product JSON-LD on enquiry-only marketplace pages | Backend `/api/products/{slug}/seo`: `AggregateOffer` (INR, offerCount=14, availability InStock, seller org), city service: `PriceSpecification` with "Request Quote" (invalid price), availability hardcoded `InStock`, no GTIN/MPN/shipping/returns; site has no checkout | Product/Offer schema emitted for pages that are not direct merchant offers | **High** | 211 Merchant listings invalid is the expected outcome; cannot be fixed by data fabrication | Verified (backend payloads + code) |
| F-05 | Product JSON-LD semantic mismatch: `brand: "Various Manufacturers"`, seller = platform org name, offerCount/variants inflated by duplicate tiered listings | Backend seo payload: sellersByCity only Noida, same company 14 listings (price tiers ₹6k–₹12k) counted as 14 offers/variants; enterprise payload shows 1 seller, 14 pricing-tier listings | Listing-vs-offer modeling; duplicate listing records | **Medium** | Google sees one "product" with contradictory brand/seller/offer data → warnings; misleading buyer-facing variant counts | Verified (payload comparison) |
| F-06 | Sitemap ↔ Google inventory mismatch: 189 live URLs vs ~8,868 known to GSC (3,066 indexed / 5,802 not) | Live sitemap census: 189 URLs, 100% apex, no www, no legacy `/product/`; GSC totals user-reported | Legacy www sitemap versions previously published thousands of unqualified city/intent URLs; current sitemap is pruned/gated; Google still holds old inventory | **High (scale), Low (defect)** | 5,802 not-indexed is mostly legacy decay, not current-site defects; inflates GSC alarm surface | Verified inventory; GSC split user-reported (unverifiable) |
| F-07 | Sitemap category duplication: 81 `/categories/*` URLs vs 10 real categories | Sitemap census: 10 real categories → ~71 thin/duplicate slug variants | Slug normalization in sitemap generation emits variant slugs | **Medium** | Thin/duplicate category URLs compete with correct ones; wasted crawl | Verified (sitemap census) |
| F-08 | Sitemap omissions: `/tools/` calculators (10 SSR pages) and seller-catalog pages absent | Sitemap census: no `/tools/`, no `/seller-catalog/` | Sitemap builder URL-set does not include these route families | **Medium** | Tool pages (SSR, useful) and supplier pages under-discovered | Verified |
| F-09 | `/ep/[slug]` dead route: HTTP 200, zero internal links, not in sitemap, not disallowed | Live probe: `/ep/vfd` and `/ep/full-slug` → 200; grep shows no internal links to `/ep/` | Orphaned legacy route retained after `/products/` consolidation | **Low** | Duplicate URL family can be crawled; no canonical differentiation | Verified |
| F-10 | Seller-catalog pages: 200, SSR title only; 0 canonical, 0 JSON-LD, 0 H1 in raw HTML (CSR body) | Raw HTML probe of `/seller-catalog/r-s-enterprises` | CSR-only supplier page; no SEO metadata beyond title | **Medium** | Supplier pages weakly eligible; contributes to r-s-enterprises volatility (contribution unproven) | Verified (HTML structure); ranking attribution unknown |
| F-11 | Residual count labeling bug: page heading "14 sellers found" vs chip "1 Seller" | Hydrated render of VFD page: listing header says "14 sellers found" (`page.tsx:1270`); F1 chip correct | Listing header label not covered by F1 single-source fix | **Medium** | Buyer-facing mislabel; same figure may leak into quality signals | Verified (rendered text; resolved to exact source line) |
| F-12 | Homepage: no canonical, no og:url, 0 JSON-LD scripts in raw HTML | Raw HTML probe of `https://udyogconnect.in/` | Homepage metadata not fully SSR-emitted | **Medium** | Homepage is top brand query landing ("udyog connect"); missing Organization/WebSite schema and canonical weakens entity anchoring | Verified |
| F-13 | Duplicate H1s on city pages (2×H1 in raw HTML) | City page raw HTML: 2 `<h1>` elements | Renderer + page template both emit H1 after B-series changes | **Low** | Heading clarity; minor quality signal | Verified |
| F-14 | Render backend cold-start (~50s): first curl hit timed out; sitemap generation is fail-loud on backend fetch | `curl https://midconnect.onrender.com/api/products/vfd/seo` first attempt → 000 timeout; retry 200 | Render free-tier spin-down; `sitemap.ts` `fetchSitemapJson` fails loudly if backend asleep | **Medium** | Sitemap route/build can 500 during cold starts; intermittent crawl failures | Verified (timeout observed); frequency unknown |
| F-15 | GSC reports: 209 Product snippets invalid, 211 Merchant listings invalid, 48 clicks / 2.58K impressions, seller-catalog −76% | User-provided GSC snapshot; **no exports present in repo/attachments** | Not verifiable from repo | n/a | n/a | Unverifiable — explicitly not treated as evidence |

Legend: Severity Critical/High/Medium/Low. Confidence: Verified = direct probe or code read; Unverifiable = no repo evidence.

---

## C. Root Cause Analysis (verified issues)

### C1. F-01 — `/_next/image` 402 (Critical)
- **Files:** `frontend/next.config.ts` (image remotePatterns), all components using `next/image`.
- **Current behavior:** Every `/​_next/image?url=<cloudinary>` request returns **HTTP 402**; the underlying Cloudinary URL returns 200.
- **Why problematic:** 402 from the Vercel image optimizer indicates the image-optimization feature is not available (quota/billing). Google receives no renderable product image → Product snippets image requirement fails on every product page; LCP destroyed; CWV field data absent (matches GSC "no Core Web Vitals data").
- **Impact:** Direct causal chain to Product-snippet invalid items, image eligibility failures, and missing CWV data. **This is likely the highest-leverage single fix.**
- **Remediation direction (not implemented):** Restore Vercel image optimization (billing/quota) or switch `next.config.ts` `images.unoptimized`/loader to direct Cloudinary delivery with width/height attributes to prevent CLS.
- **Verification:** `curl -s -o /dev/null -w '%{http_code}' "<prod>/​_next/image?url=<img>&w=640&q=75"` → 200; Rich Results Test shows valid image.

### C2. F-02 — CSR-only base product pages (High)
- **Files:** `frontend/src/app/products/[slug]/(main)/page.tsx` ('use client', ~1,676 lines); SSR JSON-LD comes from `(main)/layout.tsx` (fetches `/api/products/{slug}/seo`, `revalidate 3600`, injects Product/AggregateOffer/Breadcrumb/FAQ/Organization scripts).
- **Current behavior:** Raw HTML: 39KB, correct title/robots, JSON-LD present, but body = "Loading product..."; 0 H1. Hydrated: full content, chips "1 Seller | 14 Variants | From ₹5,000".
- **Why problematic:** Google must run JS to see price/availability/brand/seller; delayed or failed rendering is the standard cause of Product snippets "missing field" invalid items and of soft/low indexing quality on product pages.
- **Remediation direction:** Server-render the product core (name, H1, price range, seller count, description) in the page or move the fetching to the existing layout-level server fetch; hydrate only interactive widgets (compare, calculators, enquiry). This aligns with the accepted B1 server-rendering proposal (`UdyogConnect_B1_ServerRendering_Architecture_Proposal_2026-11-18.md`).
- **Verification:** Raw `curl` of `/products/{slug}` shows `<h1>`, price, availability visible without JS; `npm --prefix frontend run test:seo` extended with an SSR-content assertion.

### C3. F-03 — www/apex canonical split on live HTML (High)
- **Files:** `frontend/src/lib/siteUrl.ts` (SITE_URL = apex, SSOT, correct at HEAD); `frontend/src/app/sitemap.ts` and `frontend/src/app/robots.ts` (apex, correct); canonical/og emitted from cached SEO payloads and Next metadata produced pre-switch.
- **Current behavior:** Redirects (www 307 → apex, all paths, single hop), robots.txt (`Sitemap: https://udyogconnect.in/sitemap.xml`) and sitemap (189 URLs, 100% apex) all agree on **apex**; but raw HTML canonical + og:url on the probed product and city pages say **www**.
- **Why problematic:** A page that 307-redirects www→apex but whose HTML declares a www canonical creates a self-contradicting signal set: Google may cluster URLs under the wrong host, producing "alternate page with canonical"/"duplicate" entries pointing at a host the site redirects away from.
- **Root cause:** Stale ISR/cache (`revalidate 3600` layout fetch + cached backend payload `canonicalUrl`) generated before the apex change; HEAD code is correct, so this is a cache/deploy-propagation issue, not a code defect.
- **Remediation direction:** Force revalidation/purge (bump `SEO_VERSION` in `backend/services/seo_service.py` — currently 8 — and/or redeploy backend + frontend so caches regenerate), then confirm every indexed-eligible URL's HTML canonical is apex.
- **Verification:** `curl` each sitemap URL → parse `<link rel=canonical>`; expect 100% apex; frontend/tests/seo/canonical-domain.test.mjs already locks the local contract.

### C4. F-04 — Merchant listings ineligible by design (High, data-dependent)
- **Files:** `backend/services/seo_service.py` (SEO_VERSION 8; Product+AggregateOffer builder), `backend/services/city_seo_service.py` (city Product JSON-LD: AggregateOffer only when seller_count>1, else single Offer, else `PriceSpecification` "Request Quote"; availability hardcoded `InStock`).
- **Current behavior:** Enquiry-only marketplace pages emit `Offer`/`AggregateOffer` with `priceCurrency: INR`, `availability: InStock`, `seller: "Verified Suppliers on UdyogConnect"`, no GTIN/MPN, no shipping, no returns, no return-policy.
- **Why problematic:** Google's Merchant listings treat `Offer` markup as a declaration of a direct purchasable offer by the site. UdyogConnect has no checkout — the "seller" is a platform label, availability is hardcoded, and "Request Quote" is an invalid `PriceSpecification` price value. 211 Merchant-listings invalid items are the structurally expected result.
- **Remediation direction (per audit rules — no fabricated data):** Choose one of two honest models: (a) remove `Offer`/availability from pages without a genuine purchase offer and keep Product (or `ProductGroup`/`ItemList` + `BreadcrumbList`) schema for the aggregation pages, or (b) keep `Offer` only where a real bookable price from a real identified seller exists, with `priceValidUntil`, correct `seller.name` (actual supplier, not the platform), and honest availability. Merchant Center is **unrelated** to fixing the current errors: without a feed/checkout, Merchant listings eligibility cannot be achieved honestly.
- **Verification:** Rich Results Test per template; assert no `Offer` on quote-only pages; `backend/tests/test_seo_marketplace_v2.py` contract updated accordingly (only with owner approval).

### C5. F-05 — Listing-vs-offer modeling (Medium)
- **Files:** `backend/services/seller_stats_service.py` (single-source counts — fixed for display), `backend/routers/enterprise_products.py`, `backend/services/seo_service.py` offer builder.
- **Current behavior:** 14 listing records from one company (tiered price levels ₹6,000–₹12,000) render as `offerCount: 14`, "14 Variants", and — in the enterprise listing header — "14 sellers found", while the F1 chip correctly shows "1 Seller".
- **Why problematic:** Duplicate tiered listings are not distinct offers from distinct sellers; they inflate offers/variants and contradict brand/seller fields (`brand: "Various Manufacturers"` vs a single seller).
- **Remediation direction:** Count distinct sellers for `offerCount` semantics or model tiered prices as one offer with `PriceSpecification` range; fix the residual "sellers found" label in the enterprise listing header; consider de-duplicating tiered listing records at the data layer (with owner authorization).

### C6. F-06/F-07/F-08/F-09 — Sitemap & URL inventory (Medium–High scale, low current defect)
- **Files:** `frontend/src/app/sitemap.ts` (SITE_URL apex, fail-loud `fetchSitemapJson`, `revalidate 3600`, city/intent eligibility gating, MAX_CITIES=20), `backend/services/sitemap_product_service.py` (visible-products filter), `backend/server.py` sitemap JSON endpoint.
- **Verified live census (189 URLs, 100% apex):** 48 `/products/{slug}`, 81 `/categories/*`, 40 `/products/{slug}/in/{city}`, 51 `/products/{slug}/{intent}/in/{city}`, 7 static. No www, no legacy `/product/`, no seller-catalog, no `/tools/`.
- **Why GSC shows ~8,868 URLs:** Google retains inventory from earlier sitemap generations (pre-prune, pre-apex, unqualified city/intent URLs, singular `/product/` URLs). Those URLs now either 307-redirect (`/product/`→`/products/`), are absent from the current sitemap, or never qualified. **The 5,802 not-indexed figure is therefore dominated by legacy decay, not by defects in the current 189-URL set.**
- **Defects within the current set:** 81 category URLs vs 10 real categories (slug variants → thin duplicates); `/tools/` and `/seller-catalog/` omitted; `/ep/` route orphaned (200, unlinkable, undisallowed).
- **Remediation direction:** Deduplicate category slugs to the 10 real categories; add the 10 SSR `/tools/` pages (and decide seller-catalog inclusion after C7); drop or 301 `/ep/`; let Google naturally retire legacy inventory (do **not** mass-request indexing).

### C7. F-10 — Seller-catalog pages (Medium)
- **Files:** `frontend/src/app/seller-catalog/[slug]/page.tsx` (SSR `generateMetadata` → title correct; body CSR).
- **Current behavior:** `/seller-catalog/r-s-enterprises` → 200, SSR title, but 0 canonical, 0 JSON-LD, 0 H1 in raw HTML; no noindex.
- **Why problematic:** Google indexes these on title + rendered JS only; weak, volatile eligibility. This is a plausible (unproven) contributing factor to the r-s-enterprises impressions decline, alongside demand/ranking shifts that cannot be attributed from repo evidence.
- **Remediation direction:** Add SSR canonical, Organization/ItemList JSON-LD and at least SSR H1 + top-product listing block; do not assume a technical defect caused the −76%.

### C8. F-11–F-14 — Residual quality items (Low–Medium)
- **F-11:** product page listing header "14 sellers found" (`frontend/src/app/products/[slug]/(main)/page.tsx:1270` — `{filteredSellers.length}` sellers found) vs correct chip. Fix label to "14 listings from 1 seller" semantics via `seller_stats_service` counts.
- **F-12:** Homepage (`frontend/src/app/page.tsx`): add canonical + og:url + Organization/WebSite JSON-LD in the server layout.
- **F-13:** City page duplicate H1 (`frontend/src/lib/cityPageRenderer.tsx` + route template) — keep the renderer's single H1.
- **F-14:** Render backend cold start: sitemap's fail-loud behavior turns a cold backend into a 500. Consider keeping `revalidate` with a last-good-cache fallback (a cached-copy-on-error path) — behavior change requires owner approval since fail-loud was a deliberate F3 decision.

---

## D. Indexing Classification

**Baseline (user-provided GSC, not repo-verifiable per-URL):** 3,066 indexed / 5,802 not indexed; live sitemap 189 URLs. Google's inventory (~8,868) vastly exceeds the current intentional inventory → the not-indexed pool is predominantly legacy.

| Class | URL families | Verdict |
|---|---|---|
| **Correct exclusions (expected not-indexed)** | Legacy www-host city/intent variants published by old sitemaps; legacy singular `/product/{slug}` URLs (now 307→plural); `/ep/*` duplicates; query-parameter variants; URL family removed by current eligibility gating (zero-supply cities → 404) | Intentional retirement. Let Google process redirects/pruning. **Do not request indexing.** |
| **Duplicate/alternate** | www vs apex variants (www 307→apex is correct, but www canonicals in stale HTML (F-03) muddy the cluster); 81 category slug variants vs 10 real | Fix F-03 (cache purge) and F-07 (slug dedup) so Google converges on one URL per resource. |
| **Potentially valuable, needs improvement** | 48 `/products/{slug}` pages (CSR shells, F-02); 91 eligible product+city/intent pages (SSR, gated, generally sound); 10 `/tools/` SSR pages (absent from sitemap, F-08); seller-catalog pages (F-10) | Improve SSR/content, then they earn indexing on merit. |
| **Technical defects** | `/_next/image` 402 (F-01) — degrades every page's render; homepage missing canonical/JSON-LD (F-12); sitemap 500 risk on backend cold start (F-14) | Fix directly. |
| **Needs further evidence** | Per-URL GSC category breakdown (Crawled-not-indexed vs Discovered vs Soft-404 etc.); r-s-enterprises decline attribution; per-item 209/211 error reasons | Requires GSC exports / URL inspection samples. No conclusions drawn without them. |

Not-indexed is **not** uniformly a problem: with 189 current URLs, a healthy end state would still show thousands of "not indexed" legacy entries during decay.

---

## E. Structured Data Findings

### Product snippets (209 invalid — item reasons not repo-verifiable)
Exact observable defects in emitted schema:
1. **Missing/invalid image path** — caused by F-01 (402 optimizer), even where `image` fields exist in JSON-LD pointing at Cloudinary; Google validates the rendered page's images.
2. **Price/availability invisible on page** — CSR shell (F-02): schema says `AggregateOffer`/`InStock` but page HTML shows "Loading product..." → values "do not match visible content".
3. **`PriceSpecification` "Request Quote"** (city service) — invalid as an offer price → likely a recurring error class.
4. **`brand: "Various Manufacturers"`, platform-labeled `seller`** — weak/conflicting entity data → recommended-field warnings and semantic mismatch.
5. **Duplicate/conflicting Product entities** — layout-injected Product JSON-LD (SSR) plus any client component output can yield more than one Product node per page; schema types observed: Product (+AggregateOffer), BreadcrumbList, FAQPage, Organization.
6. **Pages that should not carry Product schema:** quote-only city pages (PriceSpecification class) — Product schema on them is only defensible without an Offer.

Fixability split:
- **Fixable through code:** image optimizer 402 (F-01), SSR visibility (F-02), PriceSpecification removal, single-Product-per-page guarantee, duplicate-H1.
- **Fixable through data:** per-product brand/model from listing records (where real), price ranges from actual tiered listings (already present in enterprise payload).
- **Dependent on Google requirements:** Merchant-listings-style eligibility (identifiers, shipping, returns) — only achievable via real data or Merchant Center.
- **Not appropriate to fix artificially:** GTIN/MPN invention, fake `aggregateRating`, fake `review`, hardcoded availability on quote-only pages — all prohibited by the audit rules and the accepted 2026-11-18 audit ("no fabricated claims").

### Merchant listings (211 invalid — item reasons not repo-verifiable)
Structurally expected errors, given the code emits `Offer` markup on an enquiry marketplace:
- **Not a direct merchant offer:** platform seller label + no checkout → "missing seller"/eligibility failures are inherent, not bugs.
- **Availability accuracy:** `InStock` is hardcoded (`city_seo_service.py`) — not derived from listing state → inaccurate for stale listings.
- **Price/currency consistency:** INR used consistently; lowPrice/highPrice derived from real tiered prices (₹6,000–₹12,000 for VFD) — internally consistent but `offerCount: 14` counts listings, not offers (F-05).
- **Identifiers:** no GTIN/MPN anywhere; brand is a placeholder string → Merchant listings cannot validate.
- **Shipping/returns:** absent; genuinely unavailable on this site.
- **Merchant Center:** unrelated to the current errors — without a product feed and checkout, Merchant listing eligibility cannot be honestly achieved. Fixing the 211 means **stopping ineligible markup**, not adding attributes.
- **Marketplace representation:** pages correctly aggregate multiple sellers, but `seller` labeling the platform as the merchant misrepresents marketplace offers as direct offers.

---

## F. Prioritized Remediation Plan (proposals only — no implementation)

### P0 — Critical technical/indexing defects
| Action | Benefit | Risk | Dependencies | Files | Verification |
|---|---|---|---|---|---|
| P0-1 Restore `/_next/image` (billing/quota) or set honest unoptimized loader | Images visible to Google+users; unblocks Product-snippet image field; restores CWV candidacy | Minimal; unoptimized path needs width/height attrs to avoid CLS | Vercel account decision (owner) | `frontend/next.config.ts`; image-using components | curl `/_next/image` → 200; Rich Results Test image valid |
| P0-2 Purge stale ISR/SEO cache so canonical/og = apex everywhere | Removes the only live www/apex conflict | None (HEAD code already correct) | Backend redeploy / SEO_VERSION bump | `backend/services/seo_service.py` (version bump), deploy | 100% apex canonical across sitemap URLs |
| P0-3 Sitemap: dedupe 81 category slugs → 10 real categories | Removes thin/duplicate URLs from crawl queue | Very low | None | `backend/services/sitemap_product_service.py` / sitemap JSON builder | Sitemap census re-run |

### P1 — High-impact structured data / canonical issues
| Action | Benefit | Risk | Dependencies | Files | Verification |
|---|---|---|---|---|---|
| P1-1 Remove `Offer`/`PriceSpecification` from quote-only pages; retitle platform seller; keep Product/Breadcrumb/FAQ | Turns 211 Merchant-listing invalid into "not eligible" (honest state); stops invalid-price errors | Loses current (invalid) price rich-result attempts — net neutral-to-positive | Owner decision on schema model | `backend/services/seo_service.py`, `city_seo_service.py` | Rich Results Test; GSC report trend |
| P1-2 SSR product core (H1, price range, seller count, description) on `/products/{slug}` | Price/availability visible without JS; fixes snippet content-match warnings; improves index quality | Moderate refactor; must preserve enquiry/compare interactions | B1 server-rendering proposal approval | `(main)/page.tsx`, `(main)/layout.tsx` | Raw curl shows H1+price; `npm run test:seo` SSR assertions |
| P1-3 Fix "14 sellers found" label (F1 residual) | Buyer-facing accuracy; consistency with chips | None | None | `frontend/src/app/products/[slug]/(main)/page.tsx` (line 1270) | Rendered-text check |
| P1-4 Add homepage canonical + Organization/WebSite JSON-LD | Brand-query entity anchoring | None | None | `frontend/src/app/page.tsx` / root layout | HTML check + Rich Results Test |

### P2 — Page quality / rendering
| Action | Benefit | Risk | Files |
|---|---|---|---|
| P2-1 Seller-catalog: SSR H1, canonical, Organization/ItemList JSON-LD | Supplier page eligibility stabilizes | Low | `frontend/src/app/seller-catalog/[slug]/page.tsx` |
| P2-2 Remove/301 `/ep/` route | One URL family per resource | Verify no hidden internal use | `frontend/src/app/ep/[slug]/page.tsx` |
| P2-3 Deduplicate H1 on city pages | Heading clarity | Low | `cityPageRenderer.tsx` + route template |
| P2-4 Add `/tools/` SSR pages to sitemap | 10 useful pages discovered | Low | `sitemap.ts` |
| P2-5 Sitemap cold-start resilience (serve last-good cache on backend error, keep fail-loud for build) | Removes intermittent 500 | Behavior change vs deliberate F3 fail-loud — needs owner approval | `frontend/src/app/sitemap.ts` |

### P3 — Organic growth (only after P0–P2 verify green)
- Re-request indexing for the 48 product pages and 91 city/intent pages once SSR+schema are valid.
- Content depth on high-impression/low-CTR pages — **requires GSC exports first; no page list can be honestly derived from the repo** (48 clicks / 2.58K impressions is the only performance datapoint available; brand query "udyog connect" and emerging ACDB-Pune/PLC-Chennai pages noted as user-reported).
- De-duplicate tiered seller listing records at the data layer (owner-authorized DB change; out of scope for this investigation).

---

## G. Verification Checklist

**Local tests** (all already runnable, no bare `python -m pytest`):
- `npm --prefix frontend run typecheck` → PASS
- `npm --prefix frontend run test:seo` → 13/13 (baseline; extend with SSR-content and offer-eligibility assertions when P1-1/P1-2 land)
- Scoped backend regression (seeded disposable DB, e.g. `PHASE1_TEST_MONGO_URL` local mongod pattern used in prior rounds) covering `test_seo_marketplace_v2.py`, `test_search_analytics_city_seo.py`, seller-stats and city-SEO suites → all green (note: canonical contract is plural `/products/` per the corrected B2 tests)

**URL checks (production):**
- `curl -sI https://www.udyogconnect.in/<path>` → 307 → apex, single hop, for representative product/city/static paths
- `curl -sI http://udyogconnect.in/` → 308 → https
- `/products/<slug>` trailing-slash → 308 → no-slash
- `/product/<slug>` → 307 → `/products/<slug>`
- `/products/<zero-supply-slug>/in/<city>` → 404 (eligibility holds)

**Canonical validation:**
- For each of the 189 sitemap URLs: `curl` → parse `<link rel="canonical">` and `og:url` → assert `https://udyogconnect.in/...` (currently failing on cached pages; re-run after P0-2)

**Structured data validation:**
- Rich Results Test / Schema validator on one page per template: base product, city, intent city, category, seller-catalog, homepage
- Assert: no `PriceSpecification`-as-price nodes; no `Offer` on quote-only pages (post P1-1); exactly one Product node per page; `brand`/`seller` fields populated from real data only

**Sitemap validation:**
- Re-run census: count by family; assert 100% apex, zero www, zero `/product/` singular, categories == 10, `/tools/` present (post P2-4)
- Confirm robots.txt `Sitemap:` URL returns 200 and matches the emitted sitemap host

**Search Console validation:**
- Re-submit sitemap; monitor Product snippets / Merchant listings reports for item-count decline after each phase
- URL Inspection on 5 sample product + 5 city pages: "Page fetch", rendered HTML, canonical selection (Google-chosen vs declared)
- Merchant Center: no action needed for current errors (confirm with owner before any feed work)

**Production validation cadence:**
- Weekly sitemap census + canonical sweep; GSC report screenshots before/after each phase (exports to be supplied by owner)

---

## H. What NOT to Change

1. **Redirects and domain policy are correct — do not touch.** www→apex 307, http→https 308, trailing-slash 308, and `/product/`→`/products/` 307 are all correct, single-hop, and consistent. Do not "fix" the 307s to 301s without owner decision; do not change the apex-canonical choice.
2. **Do not add fabricated merchant attributes.** No invented GTIN/MPN, ratings, reviews, shipping, return policies, or availability on quote-only pages. The 211 Merchant-listings invalid cannot be honestly "fixed" without real purchase offers or Merchant Center; the correct honest state is "not eligible".
3. **Do not mass-generate more city/intent pages** before P0–P2 verify: the existing 91 gated pages are sound, but expanding the matrix before SSR/schema/image fixes land would multiply thin/invalid URLs — repeating the legacy mistake that created the 5,802 pool.
4. **Do not blindly force indexation** (mass "request indexing", noindex-then-flip experiments). The not-indexed majority is legacy decay; it retires naturally via redirects and sitemap pruning.
5. **Do not remove the fail-loud sitemap behavior** without owner approval (it was a deliberate F3 decision; P2-5 proposes a cached-fallback variant explicitly for approval).
6. **Do not relabel listing counts as seller counts anywhere else** — the F1 single-source (`seller_stats_service.py`) contract is correct; only the residual enterprise-header label (F-11) remains.
7. **Do not treat warnings as errors without evidence** (Investigation Rule 12): recommended-field warnings in Product snippets are not blockers; only the verified defect classes above justify P0/P1 work.
8. **Do not assume the r-s-enterprises −76% is a technical defect.** Repo evidence shows CSR weakness (F-10) but no proof of causation; demand/ranking factors require GSC exports.
9. **Do not modify the 8 legacy broken pytest files** or the locked anomaly/completion-gate records (owner ruling 2026-11-18 stands).
10. **Do not change data volume decisions without data:** category-slug dedup (P0-3) and listing de-duplication change inventory; both need the counts in this report confirmed against source records before execution.

---

## Appendix: Evidence Inventory

**Live probes (2026-11-19 ~11:15–11:35 UTC):** www/apex redirect chain (307/308/200), robots.txt (apex sitemap directive), sitemap.xml census (189 URLs, 100% apex, family breakdown), raw HTML of `/products/vfd-…-supplier-india` (39KB, 0 H1, "Loading product...", www canonical), hydrated render via headless browser (full content, "1 Seller | 14 Variants | From ₹5,000", "14 sellers found" label), city page raw HTML (88KB SSR, www canonical, 2×H1, FAQPage+Product JSON-LD), `/ep/vfd` → 200, seller-catalog raw HTML (0 canonical/JSON-LD/H1), homepage raw HTML (0 canonical/JSON-LD), `/_next/image` → 402 vs direct Cloudinary → 200, backend `/api/products/vfd/seo` and `/api/products/vfd/enterprise` payloads.

**Code reads:** `frontend/src/lib/siteUrl.ts`, `frontend/src/app/sitemap.ts`, `frontend/src/app/robots.ts`, `frontend/src/app/products/[slug]/(main)/page.tsx` + layouts, `frontend/src/lib/cityPageRenderer.tsx`, `frontend/src/app/seller-catalog/[slug]/page.tsx`, `frontend/src/components/ProductSEO.tsx`, `frontend/next.config.ts`, `backend/services/seo_service.py`, `backend/services/city_seo_service.py`, `backend/services/sitemap_product_service.py`, `backend/services/seller_stats_service.py`, `backend/routers/enterprise_products.py`, `backend/server.py`, `frontend/tests/seo/canonical-domain.test.mjs`.

**Not available:** GSC exports (URL-level indexing categories, per-item 209/211 reasons, performance rows). All GSC-sourced numbers in this report are user-reported and marked unverifiable where they cannot be cross-checked.

**Working tree safety:** re-verified at delivery — branch `main`, HEAD `1361da5`, working tree unchanged (only untracked `.exvisit/`, untouched). No fixes implemented; awaiting owner approval before any change.
