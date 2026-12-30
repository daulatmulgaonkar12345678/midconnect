// Shared SEO content formatting (P3, 2026-12-19).
//
// The product page's descriptive body used to be produced only inside the
// client island (`ProductSEO.tsx`), so Googlebot received an empty shell
// (~111 visible words) and every internal link appeared only after hydration.
// This module holds the single formatter used by BOTH the new server-rendered
// section and the existing client section, so the two can never drift apart.
//
// Pure functions only: no hooks, no browser or Node APIs. Safe to import from
// a server component and from a 'use client' component.

/**
 * Convert the backend `seoContent` markdown subset into HTML.
 *
 * Supported, exactly as the previous client formatter: `#`/`##`/`###`
 * headings, **bold**, numbered lists, `-` bullet lists and paragraphs.
 * Output is unchanged so the rendered page keeps its current appearance and
 * existing class names.
 */
export function formatSeoContent(content: string): string {
  return content
    // H1 heading
    .replace(/^# (.*)/gm, '<h1 class="text-2xl font-bold text-gray-900 mb-4">$1</h1>')
    // H2 headings
    .replace(/^## (.*)/gm, '<h2 class="text-xl font-semibold text-gray-900 mt-8 mb-3">$1</h2>')
    // H3 headings
    .replace(/^### (.*)/gm, '<h3 class="text-lg font-medium text-gray-800 mt-6 mb-2">$1</h3>')
    // Bold text
    .replace(/\*\*(.*?)\*\*/g, '<strong class="font-semibold">$1</strong>')
    // Numbered lists
    .replace(/^(\d+)\. (.*)/gm, '<li class="ml-6 list-decimal text-gray-600 mb-1">$2</li>')
    // Bullet lists
    .replace(/^- (.*)/gm, '<li class="ml-6 list-disc text-gray-600 mb-1">$1</li>')
    // Paragraphs - wrap non-heading, non-list content
    .replace(/^(?!<h|<li)(.+)$/gm, '<p class="text-gray-600 mb-3 leading-relaxed">$1</p>')
    // Clean up empty paragraphs
    .replace(/<p class="text-gray-600 mb-3 leading-relaxed"><\/p>/g, '');
}

export type InternalLinkItem = { name: string; url: string; intent?: string };

export type InternalLinks = {
  category?: { name: string; url: string } | null;
  similarProducts?: InternalLinkItem[];
  cityPages?: InternalLinkItem[];
  intentCityPages?: InternalLinkItem[];
};

export type RelatedSearchLink = { href: string; label: string; key: string };

/**
 * Build the "Related Searches" link list.
 *
 * Every link here comes from the backend's own eligibility verdict
 * (`intentCityPages`, produced by `services.city_eligibility_service`). There is
 * deliberately NO generated fallback any more.
 *
 * The fallback used to emit 8 cities x (1 city link + 3 intents) for any product
 * with no seller-backed pairs — i.e. `RELATED_CITIES` such as Mumbai/Delhi/Pune
 * whether or not the product had a single eligible seller there. Each of those
 * links 404s ("No sellers for this product in <city>"), so the product page told
 * Googlebot to crawl a wall of dead URLs. An empty list is the honest answer:
 * the section renders nothing rather than inventing supply.
 */
export function buildRelatedSearchLinks(
  internalLinks: InternalLinks,
  productName: string,
  productSlug?: string,
  toRelative: (url: string) => string = (url) => url,
): RelatedSearchLink[] {
  const intentCityPages = internalLinks.intentCityPages || [];
  return intentCityPages.slice(0, 15).map((l) => ({
    href: toRelative(l.url),
    label: l.name,
    key: `${l.intent}-${l.url}`,
  }));
}
