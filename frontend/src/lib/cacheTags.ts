// Cache tags for targeted Next.js data-cache invalidation.
//
// Event-to-tag mapping (the only tags this app ever purges):
//   product:<productId>      product-id keyed data
//   productSlug:<slug>       city/intent page data (cached by product slug)
//   category:<categoryId>    category-id keyed data
//   seller:<sellerId>        seller-id keyed data
//   sellerSlug:<slug>        seller catalog page data (cached by seller slug)
//
// Nothing here accepts a path. Tags are built only from validated ids, so a
// request can purge exactly one product/category/seller, never a prefix, a
// path or the whole cache.

const OBJECT_ID = /^[a-f0-9]{24}$/i;
// Canonical product slug: lowercase letters/digits, single hyphens (no path
// separators, no wildcards, no uppercase).
const CANONICAL_SLUG = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const MAX_SLUG_LENGTH = 200;

export type CacheTagKind = 'product' | 'productSlug' | 'category' | 'seller' | 'sellerSlug';

export const CACHE_TAG_KINDS: readonly CacheTagKind[] = ['product', 'productSlug', 'category', 'seller', 'sellerSlug'];

const SLUG_KINDS: readonly CacheTagKind[] = ['productSlug', 'sellerSlug'];

export function isValidObjectId(value: unknown): value is string {
  return typeof value === 'string' && OBJECT_ID.test(value);
}

export function isValidProductSlug(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    value.length > 0 &&
    value.length <= MAX_SLUG_LENGTH &&
    CANONICAL_SLUG.test(value)
  );
}

/** Builds a tag only when the id/slug is valid; otherwise null. */
export function buildCacheTag(kind: CacheTagKind, value: unknown): string | null {
  if (!CACHE_TAG_KINDS.includes(kind)) return null;
  if (SLUG_KINDS.includes(kind)) {
    return isValidProductSlug(value) ? `${kind}:${value}` : null;
  }
  if (!isValidObjectId(value)) return null;
  return `${kind}:${value.toLowerCase()}`;
}

/** Exact-match allowlist check for an inbound tag. Rejects anything else. */
export function isAllowedCacheTag(tag: unknown): tag is string {
  if (typeof tag !== 'string') return false;
  const idx = tag.indexOf(':');
  if (idx <= 0) return false;
  const kind = tag.slice(0, idx);
  const value = tag.slice(idx + 1);
  if (SLUG_KINDS.includes(kind as CacheTagKind)) return isValidProductSlug(value);
  return (CACHE_TAG_KINDS as readonly string[]).includes(kind) && isValidObjectId(value);
}

/**
 * Constant-time string equality. Length mismatch returns false without
 * leaking the expected value through timing of the content comparison.
 */
export function constantTimeEquals(provided: string, expected: string): boolean {
  const encoder = new TextEncoder();
  const a = encoder.encode(provided);
  const b = encoder.encode(expected);
  const length = Math.max(a.length, b.length);
  let diff = a.length ^ b.length;
  for (let i = 0; i < length; i += 1) {
    diff |= (a[i] ?? 0) ^ (b[i] ?? 0);
  }
  return diff === 0;
}
