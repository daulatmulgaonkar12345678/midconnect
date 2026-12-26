import { MetadataRoute } from 'next';

import { SITE_URL } from '@/lib/siteUrl';
import {
  assembleSitemapEntries,
  buildCategorySitemapRecords,
  CategoryCompletenessError,
  formatCategoryCompletenessReport,
  resolveCategoryStrictMode,
} from '@/lib/sitemapUrls';
import { resolveBackendUrlForEnv } from '@/lib/backendUrl';

// The backend is resolved ONCE, through the same call next.config.ts makes, so
// the host this sitemap is generated from is the host /api/* is rewritten to.
// One production check decides both the fallback (the deployed backend in
// production, the local server otherwise) and whether a loopback value is
// rejected, so the two consumers cannot disagree even with no backend
// variable configured.
//
// Previously this file led with REACT_APP_BACKEND_URL and fell back to the
// deployed backend, while the rewrite led with NEXT_PUBLIC_BACKEND_URL and
// fell back to localhost: a category response that looked correct in a browser
// could be stale or empty exactly where the sitemap was built.
const RESOLVED_BACKEND = resolveBackendUrlForEnv(process.env);
const API_URL = RESOLVED_BACKEND.url;
// Names only — never a variable's value.
console.log(
  `[sitemap] backend resolved from ${RESOLVED_BACKEND.source} (${API_URL})` +
    (RESOLVED_BACKEND.rejected.length
      ? `; ignored: ${RESOLVED_BACKEND.rejected.map((r) => `${r.name} (${r.reason})`).join(', ')}`
      : '')
);

// Route-level ISR: re-evaluate the sitemap hourly (matches the per-fetch
// revalidate below). At revalidation time a failed fetch now throws — Next
// keeps serving the last-good sitemap and the error is logged; at build time
// a failed fetch fails the build loudly. Either way a degraded API can never
// silently produce a "successful" incomplete sitemap.
export const revalidate = 3600;

// Category data changes independently of products (a category gains its first
// product, a slug is corrected, a category is added) and the sitemap is the
// page that notices last. Its fetch therefore revalidates on a shorter window
// than the rest of the sitemap data, so a regeneration reaches current
// category data at most 5 minutes later instead of up to an hour. Products,
// city pairs and intent pages keep their existing revalidate period
// unchanged; nothing here disables caching or widens any other fetch.
const CATEGORY_REVALIDATE_SECONDS = 300;

// Cap city pages to top N cities (programmatic scale). Full 20-city coverage
// per product. Backend endpoint generates all active products × TOP_CITIES.
const MAX_CITIES = 20;

// Programmatic intents emitted in the sitemap (subset of backend SUPPORTED_INTENTS).
// Only high-commercial-value intents are crawled to keep sitemap focused.
const SUPPORTED_INTENTS = ['price', 'suppliers'] as const;

// Sitemap protocol limit is 50 000 URLs per file. assembleSitemapEntries
// enforces it: an overflow throws instead of silently dropping URLs.

interface Category {
  _id: string;
  name: string;
  slug?: string;
  updatedAt?: string;
  // Distinct publicly visible products. Required by the shared indexability
  // rule so the sitemap submits exactly the URLs the category page indexes.
  productCount?: number | null;
}

interface SitemapCityPair {
  productSlug: string;
  citySlug: string;
  lastModified?: string | null;
  cityEligible?: boolean;
  priceEligible?: boolean;
  suppliersEligible?: boolean;
}

// Intent URL emitted only when the backend explicitly marks it eligible.
// A missing or non-true flag is never treated as eligible.
const INTENT_ELIGIBILITY_FIELD = {
  price: 'priceEligible',
  suppliers: 'suppliersEligible',
} as const;

// F3: fetch a sitemap data source and FAIL LOUDLY. A network error or a
// non-2xx response (the backend returns 503 when the DB is unavailable or
// eligibility overflows) must never silently degrade the sitemap to its
// static pages. The error is logged and rethrown so Next.js marks the
// sitemap route as errored instead of publishing an incomplete one.
/**
 * Describe a response shape for an error message without echoing its contents.
 *
 * A sitemap error is logged in build output and can be seen by anyone with
 * access to the deployment log, so this reports only the shape (null, a type
 * name, an array length, or the top-level keys) and never field values.
 */
function describeResponseShape(value: unknown): string {
  if (value === null) return 'null';
  if (Array.isArray(value)) return `an array of length ${value.length}`;
  const type = typeof value;
  if (type !== 'object') return type;
  const keys = Object.keys(value as Record<string, unknown>);
  if (keys.length === 0) return 'an object with no keys';
  return `an object with keys [${keys.slice(0, 8).join(', ')}${keys.length > 8 ? ', …' : ''}]`;
}

async function fetchSitemapJson(
  url: string,
  label: string,
  revalidate: number = 3600
): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(url, {
      next: { revalidate },
      signal: AbortSignal.timeout(5000),
    });
  } catch (error) {
    console.error(`[sitemap] ${label} fetch failed:`, error);
    throw new Error(
      `[sitemap] ${label} fetch failed — refusing to emit an incomplete sitemap`
    );
  }
  if (!response.ok) {
    console.error(`[sitemap] ${label} API responded ${response.status}`);
    throw new Error(
      `[sitemap] ${label} API responded ${response.status} — refusing to emit an incomplete sitemap`
    );
  }
  return response.json();
}

export default async function sitemap(): Promise<MetadataRoute.Sitemap> {
  // Google Search Console flags full ISO timestamps; use YYYY-MM-DD only.
  // A missing or unparseable source timestamp yields undefined: lastmod is
  // then omitted. Today's date is never substituted (it would change on every
  // request and is not a modification time).
  const toDateOnly = (iso?: string | null): string | undefined => {
    if (!iso) return undefined;
    const day = iso.split('T')[0];
    return /^\d{4}-\d{2}-\d{2}$/.test(day) ? day : undefined;
  };

  // Static pages carry no reliable modification timestamp in this codebase
  // (no per-page source date exists), so lastModified is intentionally omitted.
  const staticPages: MetadataRoute.Sitemap = [
    { url: SITE_URL, changeFrequency: 'daily', priority: 1.0 },
    { url: `${SITE_URL}/products`, changeFrequency: 'daily', priority: 0.9 },
    { url: `${SITE_URL}/categories`, changeFrequency: 'weekly', priority: 0.9 },
    { url: `${SITE_URL}/about`, changeFrequency: 'monthly', priority: 0.5 },
    { url: `${SITE_URL}/contact`, changeFrequency: 'monthly', priority: 0.5 },
    { url: `${SITE_URL}/pricing`, changeFrequency: 'monthly', priority: 0.6 },
    { url: `${SITE_URL}/privacy`, changeFrequency: 'yearly', priority: 0.3 },
    { url: `${SITE_URL}/terms`, changeFrequency: 'yearly', priority: 0.3 },
  ];

  let productPages: MetadataRoute.Sitemap = [];
  let categoryPages: MetadataRoute.Sitemap = [];
  let cityPages: MetadataRoute.Sitemap = [];
  let cityPairs: SitemapCityPair[] = [];

  // --- Products (independent of seller listings: visible products only) ---
  const productsData = (await fetchSitemapJson(
    `${API_URL}/api/seo/sitemap-products`,
    'sitemap-products'
  )) as { products?: { productSlug: string; lastModified?: string | null }[] };
  const products: { productSlug: string; lastModified?: string | null }[] = productsData.products || [];

  productPages = products
    .filter((p) => p.productSlug && p.productSlug.length > 0)
    .map((p) => ({
      url: `${SITE_URL}/products/${p.productSlug}`,
      lastModified: toDateOnly(p.lastModified),
      changeFrequency: 'weekly' as const,
      priority: 0.8,
    }));

  // --- Categories ---
  // The category response is validated at runtime, not asserted with a cast.
  // The previous cast accepted ANY object and fell back to `[]` for anything
  // without a `categories` array, so a backend returning null, {}, or
  // {categories: "invalid"} produced an empty category list and an
  // HTTP-200 sitemap with zero category URLs — the exact shape of the December
  // 2026 incident, with no cause recorded. Only two shapes are accepted; every
  // other shape fails the route with a message naming the problem.
  const categoriesData: unknown = await fetchSitemapJson(
    `${API_URL}/api/categories`,
    'categories',
    CATEGORY_REVALIDATE_SECONDS
  );

  let categories: Category[];
  if (Array.isArray(categoriesData)) {
    categories = categoriesData as Category[];
  } else if (
    categoriesData !== null &&
    typeof categoriesData === 'object' &&
    'categories' in categoriesData &&
    Array.isArray((categoriesData as { categories?: unknown }).categories)
  ) {
    categories = (categoriesData as { categories: Category[] }).categories;
  } else {
    throw new Error(
      '[sitemap] categories API returned an invalid response shape: expected an array of ' +
        'categories or an object with a `categories` array, got ' +
        `${describeResponseShape(categoriesData)} — refusing to emit an incomplete sitemap`
    );
  }

  // Batch 6 final remediation (owner correction 7): category sitemap entries
  // use ONLY persisted canonical slugs. No fallback slug is generated from the
  // category name or id; that would not resolve on /categories/{slug}. The
  // canonical slug is the backend's (it derives one at read time from the name
  // when the document stores none — see backend/services/category_slug_service).
  //
  // Completeness is reported, never hidden: every finding is listed in one
  // console.error, each tagged DEFECT or expected. Strict mode then fails the
  // route on a genuine DEFECT only — a missing/invalid/duplicate slug or a
  // possibly truncated source — so the zero-category-URL sitemap of December
  // 2026 can no longer publish as a success. A category that legitimately has
  // no products is excluded by the shared indexability rule and does not fail
  // the build.
  const { records: categoryRecords, report: categoryReport } = buildCategorySitemapRecords(categories);
  const strictCategories = resolveCategoryStrictMode(process.env);
  if (!categoryReport.complete) {
    console.error(formatCategoryCompletenessReport(categoryReport));
  }
  if (strictCategories && !categoryReport.complete) {
    throw new CategoryCompletenessError(categoryReport);
  }
  categoryPages = categoryRecords.map((category) => ({
    url: `${SITE_URL}/categories/${category.slug}`,
    lastModified: toDateOnly(category.updatedAt),
    changeFrequency: 'weekly' as const,
    priority: 0.7,
  }));

  // Explicit, greppable outcome line: the previous incident was invisible
  // because a build log recorded 0 of 9 without anyone reading it.
  console.log(
    `[sitemap] Categories added: ${categoryPages.length}/${categories.length}` +
      (categoryReport.complete ? ' (complete)' : ` (${categoryReport.defects.length} defect(s))`)
  );

  // --- City pages (only valid pairs with active sellers, capped to top N cities) ---
  const cityData = (await fetchSitemapJson(
    `${API_URL}/api/seo/sitemap-city-pages?max_cities=${MAX_CITIES}&mode=all`,
    'sitemap-city-pages'
  )) as { pairs?: SitemapCityPair[] };
  // City URL only when the backend confirms city eligibility.
  cityPairs = (cityData.pairs || []).filter((p: SitemapCityPair) => p.cityEligible === true);
  cityPages = cityPairs.map((p) => ({
    url: `${SITE_URL}/products/${p.productSlug}/in/${p.citySlug}`,
    lastModified: toDateOnly(p.lastModified),
    changeFrequency: 'weekly' as const,
    priority: 0.6,
  }));

  // --- Intent + City pages (programmatic SEO scale: 5 intents × N cityPairs) ---
  // Each (product, city) gets 5 intent variants at lower priority. We cap total.
  const intentPages: MetadataRoute.Sitemap = [];
  for (const p of cityPairs) {
    for (const intent of SUPPORTED_INTENTS) {
      if (p[INTENT_ELIGIBILITY_FIELD[intent]] !== true) continue;
      intentPages.push({
        url: `${SITE_URL}/products/${p.productSlug}/${intent}/in/${p.citySlug}`,
        lastModified: toDateOnly(p.lastModified),
        changeFrequency: 'weekly' as const,
        priority: 0.5,
      });
    }
  }

  // Dedupe and enforce the protocol limit. Throws on overflow; never truncates.
  return assembleSitemapEntries([
    staticPages,
    productPages,
    categoryPages,
    cityPages,
    intentPages,
  ]);
}
