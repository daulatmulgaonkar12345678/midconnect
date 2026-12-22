import { MetadataRoute } from 'next';

import { SITE_URL } from '@/lib/siteUrl';
import { assembleSitemapEntries, buildCategorySitemapRecords, CategoryCompletenessError, formatCategoryCompletenessReport } from '@/lib/sitemapUrls';
const API_URL = process.env.REACT_APP_BACKEND_URL || process.env.NEXT_PUBLIC_API_URL || process.env.NEXT_PUBLIC_BACKEND_URL || 'https://midconnect.onrender.com';

// Route-level ISR: re-evaluate the sitemap hourly (matches the per-fetch
// revalidate below). At revalidation time a failed fetch now throws — Next
// keeps serving the last-good sitemap and the error is logged; at build time
// a failed fetch fails the build loudly. Either way a degraded API can never
// silently produce a "successful" incomplete sitemap.
export const revalidate = 3600;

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
async function fetchSitemapJson(url: string, label: string): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(url, {
      next: { revalidate: 3600 },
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
  const categoriesData = (await fetchSitemapJson(`${API_URL}/api/categories`, 'categories')) as
    | Category[]
    | { categories?: Category[] };
  const categories: Category[] = Array.isArray(categoriesData)
    ? categoriesData
    : categoriesData.categories || [];

  // Batch 6 final remediation (owner correction 7): category sitemap entries
  // use ONLY persisted canonical slugs. No fallback slug is generated from the
  // category name or id; that would not resolve on /categories/{slug}.
  // Completeness is reported, not hidden: every excluded category is listed in
  // one console.error, and SITEMAP_STRICT_CATEGORY_SLUGS=true fails the route.
  const { records: categoryRecords, report: categoryReport } = buildCategorySitemapRecords(categories);
  if (!categoryReport.complete) {
    console.error(formatCategoryCompletenessReport(categoryReport));
    if (process.env.SITEMAP_STRICT_CATEGORY_SLUGS === 'true') {
      throw new CategoryCompletenessError(categoryReport);
    }
  }
  categoryPages = categoryRecords.map((category) => ({
    url: `${SITE_URL}/categories/${category.slug}`,
    lastModified: toDateOnly(category.updatedAt),
    changeFrequency: 'weekly' as const,
    priority: 0.7,
  }));

  console.log(`[sitemap] Categories added: ${categoryPages.length}/${categories.length}`);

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
