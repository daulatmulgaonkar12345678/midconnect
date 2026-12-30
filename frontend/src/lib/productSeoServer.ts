// Batch 3 (2026-11-19): server-only fetch of the public product SEO payload.
//
// Shared by (main)/layout.tsx (metadata + JSON-LD) and the (main)/page.tsx
// server shell (SEO hero). Same URL and fetch cache policy
// (`next: { revalidate: 3600 }`) as the original layout-local `fetchSeo`.
// Next.js request memoization dedupes the two callers into a single upstream
// call per render.
//
// Batch 5 (2026-11-19): the result now distinguishes a definitive backend
// 404 (unknown/invalid slug — the backend resolves slugs deterministically
// and 404s anything that is not a product address) from transient
// unavailability (backend outage, 5xx, network error). Only the definitive
// 404 lets the page render the HTTP 404 boundary; transient failures keep
// the previous fallback behavior (payload null → hero hidden, page renders
// the client island with HTTP 200) so an outage can never 404 live pages.
//
// The payload is the same public, DB-backed payload the browser already
// requests (GET /api/products/{slug}/seo). Nothing here fabricates content:
// consumers render payload fields verbatim and only when present.

import { resolveBackendUrlForEnv } from './backendUrl';

export type ProductSeoPayload = {
  productName?: string;
  seoTitle?: string;
  seoDescription?: string;
  canonicalUrl?: string;
  categoryName?: string;
  sellerCount?: number;
  listingCount?: number;
  verifiedSellerCount?: number;
  minPrice?: number | null;
  maxPrice?: number | null;
  minMoq?: number | null;
  sellersByCity?: Record<
    string,
    Array<{ companyName: string; state: string; lowestPrice: number | null; badgeType: string }>
  >;
  jsonLd?: Record<string, unknown>;
  breadcrumbJsonLd?: Record<string, unknown>;
  faqJsonLd?: Record<string, unknown>;
  // P3 (2026-12-19): both fields were already present in the backend payload
  // (see the `/api/products/{slug}/seo` response) but were missing from this
  // type, so the server shell could not render the descriptive body or the
  // internal links. Typing them makes the SSR section possible.
  seoContent?: string | null;
  internalLinks?: {
    category?: { name: string; url: string } | null;
    similarProducts?: { name: string; url: string }[];
    cityPages?: { name: string; url: string }[];
    intentCityPages?: { name: string; url: string; intent?: string }[];
  } | null;
  slug?: string;
  availableCities?: string[];
};

export type ProductSeoResult = {
  payload: ProductSeoPayload | null;
  /** True only when the backend definitively answered 404 for this slug. */
  notFound: boolean;
};

function isObjectId(str: string): boolean {
  return /^[a-f0-9]{24}$/i.test(str);
}

export async function fetchProductSeoPayload(
  slug: string,
): Promise<ProductSeoResult> {
  // Legacy ObjectId addresses are resolved client-side by the redirect
  // check and have no SEO payload (same as the previous layout behavior).
  // They are NOT a definitive 404: the page must stay 200 so the client
  // island can perform its legacy redirect.
  if (isObjectId(slug)) return { payload: null, notFound: false };

  // This module runs on the server only, so the origin must be absolute, and
  // it resolves through the same module next.config.ts and the sitemap use.
  // The old `|| ''` fallback produced the relative path '/api/...', which the
  // server cannot fetch ("Failed to parse URL"); the caller swallows that
  // error, so the SEO hero and JSON-LD silently vanished from every product
  // page in a build with no backend variable set.
  const API_URL = resolveBackendUrlForEnv(process.env).url;

  try {
    const response = await fetch(`${API_URL}/api/products/${slug}/seo`, {
      cache: 'no-store',
    });
    // Definitive backend answer: this slug resolves to no product.
    if (response.status === 404) return { payload: null, notFound: true };
    // Transient backend problem: keep the 200 shell fallback.
    if (!response.ok) return { payload: null, notFound: false };
    return { payload: (await response.json()) as ProductSeoPayload, notFound: false };
  } catch {
    return { payload: null, notFound: false };
  }
}
