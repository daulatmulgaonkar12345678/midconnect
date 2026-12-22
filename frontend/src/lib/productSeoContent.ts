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

/** Cities used for the generated related-search fallback links. */
export const RELATED_CITIES = [
  'Mumbai',
  'Delhi',
  'Pune',
  'Bangalore',
  'Hyderabad',
  'Chennai',
  'Ahmedabad',
  'Kolkata',
];

/** Intents used for the generated related-search fallback links. */
export const RELATED_INTENTS = [
  { key: 'price', label: 'Price' },
  { key: 'suppliers', label: 'Suppliers' },
  { key: 'buy', label: 'Buy' },
];

export type RelatedSearchLink = { href: string; label: string; key: string };

/**
 * Build the "Related Searches" link list.
 *
 * Prefers the backend's real seller-backed `intentCityPages`; falls back to a
 * generated set for products without sellers so the page always carries
 * crawlable internal links. Identical logic to the previous client-only
 * implementation, so link targets and labels do not change.
 */
export function buildRelatedSearchLinks(
  internalLinks: InternalLinks,
  productName: string,
  productSlug?: string,
  toRelative: (url: string) => string = (url) => url,
): RelatedSearchLink[] {
  const intentCityPages = internalLinks.intentCityPages || [];
  if (intentCityPages.length > 0) {
    return intentCityPages.slice(0, 15).map((l) => ({
      href: toRelative(l.url),
      label: l.name,
      key: `${l.intent}-${l.url}`,
    }));
  }
  if (!productSlug) return [];

  const links: RelatedSearchLink[] = [];
  for (const city of RELATED_CITIES.slice(0, 5)) {
    const citySlug = city.toLowerCase();
    links.push({
      href: `/products/${productSlug}/in/${citySlug}`,
      label: `${productName} in ${city}`,
      key: `city-${citySlug}`,
    });
    for (const intent of RELATED_INTENTS) {
      links.push({
        href: `/products/${productSlug}/${intent.key}/in/${citySlug}`,
        label: `${productName} ${intent.label} in ${city}`,
        key: `intent-${intent.key}-${citySlug}`,
      });
    }
  }
  return links;
}
