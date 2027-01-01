// URL <-> view synchronisation for the public product page /products/{slug}.
//
// The public product page keeps its sort, its location/seller filters and its
// attribute filters in the query string so a selection can be shared, reloaded
// and undone with Back. The rules encoded here are the whole contract:
//
//   sort      'price' | 'leadTime' | 'stock'      default 'price'
//   order     'asc' | 'desc'                      default 'asc'
//   location  a city or state name                default absent ('all')
//   seller    a sellerId                          default absent ('all')
//   f_<key>   one attribute filter, scalar only    default absent
//
// The sort is left out of the URL while it still equals the default, so the
// clean address a visitor arrives on is never rewritten. Attribute keys are
// namespaced with `f_` so a facet literally named `sort`, `order`, `location`,
// `seller` or `page` cannot collide with a reserved parameter.
//
// Prices and quantities on this route are single scalar facet values (the
// FilterPanel offers a <select> per facet), so a value is always representable
// as one token. A range object, if one ever reached this module, is skipped
// rather than serialised as an ambiguous string.

export type SortField = 'price' | 'leadTime' | 'stock';
export type SortOrder = 'asc' | 'desc';

export const DEFAULT_SORT: SortField = 'price';
export const DEFAULT_ORDER: SortOrder = 'asc';
export const SORT_FIELDS: SortField[] = ['price', 'leadTime', 'stock'];

/** Attribute filters are namespaced so facet names cannot hit a reserved key. */
export const FILTER_PARAM_PREFIX = 'f_';

/** Parameters this module owns; they are never treated as attribute filters. */
export const RESERVED_QUERY_KEYS = ['sort', 'order', 'location', 'seller', 'page'];

/** A filter value as stored in component state: always a single scalar. */
export type FilterValue = string | number;

/** Everything the page is showing, in one serialisable object. */
export interface ProductView {
  filters: Record<string, FilterValue>;
  sortBy: SortField;
  sortOrder: SortOrder;
  /** 'all' means "no location filter" and is never written to the URL. */
  location: string;
  /** 'all' means "no seller filter" and is never written to the URL. */
  seller: string;
}

export function defaultView(): ProductView {
  return {
    filters: {},
    sortBy: DEFAULT_SORT,
    sortOrder: DEFAULT_ORDER,
    location: 'all',
    seller: 'all',
  };
}

/**
 * One attribute value as a URL token, or null when it cannot be represented
 * unambiguously. Only scalars qualify; a range is skipped rather than guessed.
 */
export function encodeFilterValue(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  if (typeof value === 'object') return null;
  const token = String(value).trim();
  return token === '' ? null : token;
}

/**
 * The canonical query string for a view. Keys are sorted so the encoding is
 * deterministic; defaults are omitted so a clean URL stays clean.
 */
export function encodeView(view: ProductView): string {
  const params = new URLSearchParams();

  Object.keys(view.filters)
    .sort()
    .forEach((key) => {
      const token = encodeFilterValue(view.filters[key]);
      if (token !== null) params.set(`${FILTER_PARAM_PREFIX}${key}`, token);
    });

  if (view.location && view.location !== 'all') params.set('location', view.location);
  if (view.seller && view.seller !== 'all') params.set('seller', view.seller);

  if (view.sortBy !== DEFAULT_SORT || view.sortOrder !== DEFAULT_ORDER) {
    params.set('sort', view.sortBy);
    params.set('order', view.sortOrder);
  }

  return params.toString();
}

/**
 * Coerce a URL token to the type the API expects, using the facet metadata that
 * says whether the field is numeric.
 *
 * The facet is the only authority here: without it a value stays a string. A
 * numeric facet whose token is not a finite number keeps the raw string rather
 * than becoming NaN, so an invalid link can never put `null` in the request.
 */
export function coerceAttributeValue(raw: FilterValue, numeric: boolean): FilterValue {
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : String(raw);
  if (!numeric) return raw;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : raw;
}

/** Whether a facet declares its values numeric. */
export function isNumericFacet(
  facets: { facets?: Record<string, { metadata?: { fieldType?: string } }> } | null | undefined,
  key: string
): boolean {
  return facets?.facets?.[key]?.metadata?.fieldType === 'number';
}

/**
 * Decode a query string into a view.
 *
 * Unknown sort/order values fall back to the defaults instead of erroring, and
 * any token that is not a `f_` attribute or a reserved key is ignored, so a
 * stale or hand-edited link can only ever produce a view the page understands.
 *
 * When `facets` is available the attribute values are typed through it, so the
 * very first request already carries numbers where numbers belong.
 */
export function viewFromQuery(
  searchParams: URLSearchParams | { toString(): string },
  facets?: { facets?: Record<string, { metadata?: { fieldType?: string } }> } | null
): ProductView {
  const params = new URLSearchParams(searchParams.toString());
  const filters: Record<string, FilterValue> = {};

  params.forEach((value, key) => {
    if (!key.startsWith(FILTER_PARAM_PREFIX)) return;
    const facetKey = key.slice(FILTER_PARAM_PREFIX.length);
    if (facetKey === '') return;
    const token = value.trim();
    if (token === '') return;
    filters[facetKey] = coerceAttributeValue(token, isNumericFacet(facets, facetKey));
  });

  const sort = params.get('sort');
  const order = params.get('order');
  const location = (params.get('location') || '').trim();
  const seller = (params.get('seller') || '').trim();

  return {
    filters,
    sortBy: sort && SORT_FIELDS.includes(sort as SortField) ? (sort as SortField) : DEFAULT_SORT,
    sortOrder: order === 'asc' || order === 'desc' ? order : DEFAULT_ORDER,
    location: location === '' ? 'all' : location,
    seller: seller === '' ? 'all' : seller,
  };
}

/** True for a key this module owns (and therefore may remove from a URL). */
export function isOwnedKey(key: string): boolean {
  return RESERVED_QUERY_KEYS.includes(key) || key.startsWith(FILTER_PARAM_PREFIX);
}

/**
 * The query string the page should be showing: every parameter it does not own
 * is preserved verbatim, and the view's own parameters are replaced.
 *
 * This is what stops the page from silently dropping an inbound `utm_source` or
 * any other parameter a campaign link carried.
 */
export function mergeQuery(currentQuery: string, view: ProductView): string {
  const params = new URLSearchParams(currentQuery);
  [...params.keys()].forEach((key) => {
    if (isOwnedKey(key)) params.delete(key);
  });
  new URLSearchParams(encodeView(view)).forEach((value, key) => {
    params.set(key, value);
  });
  return params.toString();
}

/** Two views are the same when they encode to the same query. */
export function sameView(a: ProductView, b: ProductView): boolean {
  return encodeView(a) === encodeView(b);
}

/** Semantic query comparison: `?a=1&b=2` equals `?b=2&a=1`. */
export function sameQuery(a: string, b: string): boolean {
  if (a === b) return true;
  const left = [...new URLSearchParams(a).entries()].sort().map(String);
  const right = [...new URLSearchParams(b).entries()].sort().map(String);
  return left.length === right.length && left.every((entry, index) => entry === right[index]);
}

/**
 * The attribute object to send to the API, typed through the facets.
 *
 * Returns undefined when nothing is filtered, which is exactly what the request
 * has always sent, so the request contract is unchanged.
 */
export function toRequestAttributes(
  filters: Record<string, FilterValue>,
  facets?: { facets?: Record<string, { metadata?: { fieldType?: string } }> } | null
): Record<string, unknown> | undefined {
  const keys = Object.keys(filters);
  if (keys.length === 0) return undefined;
  const attributes: Record<string, unknown> = {};
  keys.forEach((key) => {
    attributes[key] = coerceAttributeValue(filters[key], isNumericFacet(facets, key));
  });
  return attributes;
}

/** Missing, null or non-finite values are treated as "not stated". */
function isMissing(value: unknown): boolean {
  if (value === null || value === undefined) return true;
  return !Number.isFinite(Number(value));
}

export interface RawSortable {
  rate?: number;
  leadTime?: number | null;
  stock?: number | null;
}

/**
 * Order the raw-material seller cards for the shared sort selection.
 *
 * A seller that states no lead time cannot be claimed to be fast or slow, so it
 * is kept at the BOTTOM in both directions: reversing a comparison must not
 * float a seller with unknown delivery to the top of a "fastest" search.
 */
export function compareRawSellers(
  a: RawSortable,
  b: RawSortable,
  sortBy: SortField,
  sortOrder: SortOrder
): number {
  const direction = sortOrder === 'asc' ? 1 : -1;

  if (sortBy === 'leadTime') {
    const aMissing = isMissing(a.leadTime);
    const bMissing = isMissing(b.leadTime);
    if (aMissing && bMissing) return 0;
    if (aMissing) return 1;
    if (bMissing) return -1;
    return (Number(a.leadTime) - Number(b.leadTime)) * direction;
  }

  if (sortBy === 'stock') {
    return (Number(a.stock ?? 0) - Number(b.stock ?? 0)) * direction;
  }

  return (Number(a.rate ?? 0) - Number(b.rate ?? 0)) * direction;
}

/**
 * A sorted COPY of the list. The state array is never mutated, so a re-render
 * cannot silently reorder what another render is already reading.
 */
export function sortRawSellers<T extends RawSortable>(
  sellers: readonly T[],
  sortBy: SortField,
  sortOrder: SortOrder
): T[] {
  return sellers.slice().sort((a, b) => compareRawSellers(a, b, sortBy, sortOrder));
}
