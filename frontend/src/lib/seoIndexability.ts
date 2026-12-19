// Programmatic page indexability policy (P4, 2026-12-19).
//
// City and intent+city pages are generated at scale from the same template. A
// page is worth indexing only when it carries information a searcher cannot get
// on the product page itself; otherwise it self-canonicalises thousands of
// near-duplicates and every one of them competes with the real product page.
//
// This decides INDEXABILITY ONLY. It never decides whether a product, listing
// or seller is visible on the marketplace:
//   * a not-eligible page still returns HTTP 200 and works for buyers;
//   * it is still reachable by internal links and by direct URL;
//   * product listing, search, filters, pagination and detail responses are
//     untouched by anything here.
//
// The backend supplies `seo.indexEligible`. A missing or non-true value is
// treated as NOT eligible: when in doubt, consolidate rather than index.

import { SITE_URL, canonicalSelfUrl } from '@/lib/siteUrl';

export type SeoIndexFields = {
  /** Backend advisory flag. Only the literal `true` enables indexing. */
  indexEligible?: boolean | null;
  /** Canonical the backend declares for this page (the product page). */
  canonicalUrl?: string | null;
  /** This page's own absolute URL. */
  pageUrl?: string | null;
  cityPageUrl?: string | null;
};

export type CanonicalDecision = {
  /** Absolute canonical to emit. */
  canonical: string;
  /** Whether the page may be indexed. */
  index: boolean;
};

/**
 * Decide canonical + index for one city or intent+city page.
 *
 * @param seo            the backend `seo` object (may be missing fields)
 * @param selfPath       this route's own path, e.g. `/products/x/in/mumbai`
 * @param productSlug    product slug, used to build the product canonical
 */
export function decideCityPageCanonical(
  seo: SeoIndexFields | null | undefined,
  selfPath: string,
  productSlug: string,
): CanonicalDecision {
  const productCanonical = `${SITE_URL}/products/${productSlug}`;
  const selfCanonical = canonicalSelfUrl(
    seo?.pageUrl || seo?.cityPageUrl,
    selfPath,
  );

  // Only an explicit `true` from the backend allows indexing. A page with
  // real local supply but no price anchor, or the reverse, is consolidated.
  if (seo?.indexEligible === true) {
    return { canonical: selfCanonical, index: true };
  }

  // Not eligible: canonicalise onto the product page the backend names, and
  // ask search engines not to index this variant. `follow` stays true so the
  // links on the page still pass equity.
  const canonical = canonicalSelfUrl(seo?.canonicalUrl, `/products/${productSlug}`) || productCanonical;
  return { canonical, index: false };
}
