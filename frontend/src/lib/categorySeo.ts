// Category SEO helpers (pure, no network, no React).
//
// Count semantics (single definition, used by metadata AND visible text):
// - /api/categories/public returns, per category, `productCount` = distinct
//   products with active listings and `listingCount` = total active listings.
// - The category page's product list (/api/products?categoryId=) returns one
//   row per product with at least one active listing.
// Counts are only ever read from the API response. Nothing here invents a count.
//
// Verified-seller wording is NOT derived from these counts: the category
// product list does not carry GST verification, so the copy never claims
// "verified sellers" from these numbers.

import { SITE_URL } from '@/lib/siteUrl';

export interface CategoryCountsInput {
  productCount?: number | null;
  listingCount?: number | null;
}

// Returns a finite, non-negative integer or null. Anything else (undefined,
// NaN, negative, non-number) is treated as "unknown", never as zero.
export function safeCount(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null;
  return Math.floor(value);
}

// Metadata description: uses only the real product count. When the count is
// unknown the sentence is omitted rather than printing "undefined+" or "0+".
export function categoryMetaDescription(name: string, counts: CategoryCountsInput): string {
  const products = safeCount(counts.productCount);
  const lead =
    products !== null && products > 0
      ? `Explore ${products} ${name} products from sellers in India.`
      : `Explore ${name} products from sellers in India.`;
  return `${lead} Compare prices, specifications & MOQ. Get best deals on UdyogConnect.`.slice(0, 160);
}

// Visible count line. `products` is the rendered list length (what the user
// actually sees). Seller/listing wording is used only when the listing count
// is a real number; otherwise the line states only the product count.
export function categoryCountLine(
  renderedProductCount: number,
  counts: CategoryCountsInput,
): string {
  if (renderedProductCount <= 0) return 'No products currently available';
  const productLabel = `${renderedProductCount} product${renderedProductCount === 1 ? '' : 's'}`;
  const listings = safeCount(counts.listingCount);
  if (listings === null || listings <= 0) return productLabel;
  return `${productLabel} from ${listings} active listing${listings === 1 ? '' : 's'}`;
}

// Canonical category URL on the approved apex origin. The slug is used as
// persisted; the caller decides whether the slug is valid.
export function categoryCanonicalUrl(slug: string): string {
  return `${SITE_URL}/categories/${slug}`;
}

export interface CategoryJsonLdInput {
  name: string;
  slug: string;
  description?: string | null;
  productCount?: number | null;
  listingCount?: number | null;
}

// BreadcrumbList matching the visible breadcrumb (Home > Categories > name).
// Emitted only for a resolved category with a real slug.
export function categoryBreadcrumbJsonLd(name: string, slug: string): Record<string, unknown> {
  return {
    '@context': 'https://schema.org',
    '@type': 'BreadcrumbList',
    itemListElement: [
      { '@type': 'ListItem', position: 1, name: 'Home', item: SITE_URL },
      { '@type': 'ListItem', position: 2, name: 'Categories', item: `${SITE_URL}/categories` },
      { '@type': 'ListItem', position: 3, name, item: categoryCanonicalUrl(slug) },
    ],
  };
}

// CollectionPage describing the category. Only properties that are backed by
// real data are included: name, url, and a description when the category
// stores one. No aggregateRating, offers or invented counts.
export function categoryCollectionPageJsonLd(input: CategoryJsonLdInput): Record<string, unknown> {
  const node: Record<string, unknown> = {
    '@context': 'https://schema.org',
    '@type': 'CollectionPage',
    name: `${input.name} Suppliers in India`,
    url: categoryCanonicalUrl(input.slug),
  };
  const description = typeof input.description === 'string' ? input.description.trim() : '';
  if (description) node.description = description.slice(0, 300);
  return node;
}

// Only well-formed persisted slugs may be used as canonical URL segments.
// Anything else (ObjectId-like, empty, containing spaces or uppercase) is not
// a valid canonical target.
export function isCanonicalCategorySlug(slug: unknown): slug is string {
  return typeof slug === 'string' && /^[a-z0-9][a-z0-9-]*$/.test(slug) && !/^[a-f0-9]{24}$/.test(slug);
}

// ---------------------------------------------------------------------------
// THE category indexability rule (single definition, 2026-12-19 correction).
//
// This predicate decides whether a category URL may be INDEXED. It is the one
// and only definition, consumed by BOTH:
//   * the category page's generateMetadata -> robots index/noindex, and
//   * the sitemap builder -> whether the URL is submitted at all.
//
// Keeping them as two rules is the defect this replaces: the sitemap used to
// submit every category with a valid slug, including categories with no
// products, while the page told those same URLs `noindex`. A sitemap entry
// that asks not to be indexed is a contradiction search engines report.
//
// A category is indexable when BOTH hold:
//   1. the slug is a valid canonical slug (so the URL can never be an
//      ObjectId stub, uppercase, or otherwise non-canonical), and
//   2. the category lists at least one REAL product (`productCount > 0`,
//      read from the API; a missing/unusable count is never treated as > 0).
//
// This decides INDEXABILITY ONLY. It never removes a category from
// /api/categories, /categories/public, application navigation or /products,
// and it never hides a product: an excluded category page still returns
// HTTP 200 with `noindex, follow` and renders normally.
export interface CategoryIndexabilityInput {
  slug?: unknown;
  productCount?: number | null;
}

export function isCategoryIndexable(category: CategoryIndexabilityInput): boolean {
  if (!isCanonicalCategorySlug(category.slug)) return false;
  return (safeCount(category.productCount) ?? 0) > 0;
}
