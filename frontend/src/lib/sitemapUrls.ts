// Pure sitemap URL assembly, split out of app/sitemap.ts so it can be tested
// without Next.js or network access.
//
// Contract:
// - Never truncates. If the assembled URL count exceeds the sitemap limit we
//   throw SitemapOverflowError instead of returning a partial list. A silent
//   partial sitemap hides pages from search engines.
// - Duplicate URLs are removed (first occurrence wins), so the count reflects
//   unique URLs and a duplicate can never push a valid sitemap over the limit.
// - The limit is the sitemap protocol's 50,000 URLs per file. It is not raised
//   and not arbitrarily lowered; the cap is a protocol constraint, not a
//   tuning knob.

import { isCategoryIndexable } from './categorySeo';
import { isProductionBuild } from './backendUrl';

// Sitemap protocol: a single sitemap file may hold at most 50,000 URLs.
export const SITEMAP_PROTOCOL_MAX_URLS = 50000;

export class SitemapOverflowError extends Error {
  readonly urlCount: number;
  readonly limit: number;

  constructor(urlCount: number, limit: number) {
    super(
      `[sitemap] generated ${urlCount} URLs, which exceeds the ${limit} URL limit for one sitemap file. ` +
        'Refusing to emit a truncated sitemap; split the sitemap into a sitemap index before publishing.'
    );
    this.name = 'SitemapOverflowError';
    this.urlCount = urlCount;
    this.limit = limit;
  }
}

export interface SitemapEntry {
  url: string;
  lastModified?: string | Date;
  changeFrequency?: string;
  priority?: number;
}

// ---------- Category completeness ----------
//
// A category sitemap entry needs a persisted, valid slug. This builder never
// invents a slug from the name or the id. Anything that cannot yield a
// trustworthy URL is reported, so the caller can log or fail on it instead of
// dropping it silently.

// Same format V20 enforces: lowercase a-z/0-9 words joined by single hyphens.
export const CATEGORY_SLUG_FORMAT_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
// A 24-hex slug is ambiguous with /categories/<ObjectId>, so it is never valid.
const OBJECT_ID_LIKE_RE = /^[0-9a-f]{24}$/;

// /api/categories returns at most this many rows (server.py to_list(100)).
// Reaching it means the list may be truncated, so completeness is unproven.
export const CATEGORY_API_ROW_LIMIT = 100;

export interface CategorySlugSource {
  _id?: unknown;
  name?: unknown;
  slug?: unknown;
  updatedAt?: unknown;
  isActive?: unknown;
  // Real product count for the category, from the same API response the
  // category page reads. Required by the shared indexability rule.
  productCount?: number | null;
}

export type CategoryIssueKind =
  | 'missing_slug'
  | 'invalid_slug'
  | 'duplicate_slug'
  // Valid slug but the category page is noindex (no real products), so it is
  // deliberately not submitted. Reported, never silent.
  | 'not_indexable'
  | 'possible_truncation';

// Which findings are a DATA DEFECT, as opposed to an EXPECTED exclusion the
// product already defines. The distinction decides strict mode.
//
// `not_indexable` is the deliberate consequence of the shared indexability
// rule: a category with no publicly visible products is left out of the
// sitemap on purpose, and an empty category must never fail a production
// build. A missing, invalid or duplicate slug, or a possibly truncated source,
// is a genuine defect: the sitemap is then incomplete for a reason nobody
// chose, which is exactly what strict mode exists to stop.
//
// 2026-12-23 correction: strict mode used to throw on `not_indexable` too, so
// enabling it would have failed production builds whenever any category
// legitimately had no products. That is why it could not be switched on.
export const CATEGORY_DEFECT_KINDS = [
  'missing_slug',
  'invalid_slug',
  'duplicate_slug',
  'possible_truncation',
] as const satisfies readonly CategoryIssueKind[];

export interface CategoryIssue {
  kind: CategoryIssueKind;
  id: string | null;
  name: string | null;
  slug: unknown;
  detail: string;
}

export interface CategoryCompletenessReport {
  total: number;
  excludedInactive: number;
  included: number;
  issues: CategoryIssue[];
  /** Every finding that is a genuine data defect (see CATEGORY_DEFECT_KINDS). */
  defects: CategoryIssue[];
  /**
   * True when no DEFECT was found. Deliberate `not_indexable` exclusions do not
   * make the report incomplete: they follow from the shared indexability rule,
   * not from a data problem.
   */
  complete: boolean;
}

/** True when a finding is a genuine data defect rather than an expected exclusion. */
export function isCategoryDefect(issue: CategoryIssue): boolean {
  return (CATEGORY_DEFECT_KINDS as readonly string[]).includes(issue.kind);
}

export interface CategorySitemapRecord {
  slug: string;
  updatedAt: string | null;
}

export function buildCategorySitemapRecords(
  categories: readonly CategorySlugSource[],
  rowLimit: number = CATEGORY_API_ROW_LIMIT
): { records: CategorySitemapRecord[]; report: CategoryCompletenessReport } {
  const issues: CategoryIssue[] = [];
  const describe = (c: CategorySlugSource) => ({
    id: typeof c._id === 'string' ? c._id : null,
    name: typeof c.name === 'string' ? c.name : null,
  });
  let excludedInactive = 0;
  const eligible: { slug: string; updatedAt: string | null; id: string | null; name: string | null }[] = [];

  for (const category of categories) {
    if (category.isActive === false) {
      excludedInactive += 1;
      continue;
    }
    const { id, name } = describe(category);
    const slug = category.slug;
    const updatedAt = typeof category.updatedAt === 'string' ? category.updatedAt : null;
    if (slug === undefined || slug === null || slug === '') {
      issues.push({ kind: 'missing_slug', id, name, slug, detail: 'no persisted slug (V20 backfill not applied)' });
      continue;
    }
    if (
      typeof slug !== 'string' ||
      !CATEGORY_SLUG_FORMAT_RE.test(slug) ||
      OBJECT_ID_LIKE_RE.test(slug)
    ) {
      issues.push({ kind: 'invalid_slug', id, name, slug, detail: 'slug is not a valid canonical slug' });
      continue;
    }
    // INDEXABILITY PARITY (2026-12-19 correction).
    //
    // The sitemap must submit a category URL exactly when the category page
    // says `index`. Both sides call isCategoryIndexable() so the two can never
    // drift. Before this, the sitemap submitted every category with a valid
    // slug while the page told product-less categories `noindex` — a
    // contradiction search engines report as "Submitted URL marked noindex".
    //
    // Excluded categories stay fully available: still in /api/categories, in
    // /categories/public, in navigation, and the page still returns HTTP 200
    // with `noindex, follow`.
    if (!isCategoryIndexable(category as { slug?: unknown; productCount?: number | null })) {
      issues.push({
        kind: 'not_indexable',
        id,
        name,
        slug,
        detail: 'category page is noindex (no real products), so the URL is not submitted',
      });
      continue;
    }
    eligible.push({ slug, updatedAt, id, name });
  }

  // A slug held by more than one category is ambiguous: no URL is emitted for
  // any holder, and each holder is reported.
  const counts = new Map<string, number>();
  for (const e of eligible) counts.set(e.slug, (counts.get(e.slug) ?? 0) + 1);
  const records: CategorySitemapRecord[] = [];
  for (const e of eligible) {
    if ((counts.get(e.slug) ?? 0) > 1) {
      issues.push({ kind: 'duplicate_slug', id: e.id, name: e.name, slug: e.slug, detail: 'slug is shared by another category' });
      continue;
    }
    records.push({ slug: e.slug, updatedAt: e.updatedAt });
  }

  if (categories.length >= rowLimit) {
    issues.push({
      kind: 'possible_truncation',
      id: null,
      name: null,
      slug: null,
      detail: `category source returned ${categories.length} rows, the API row limit; the list may be truncated`,
    });
  }

  return {
    records,
    report: {
      total: categories.length,
      excludedInactive,
      included: records.length,
      issues,
      defects: issues.filter(isCategoryDefect),
      complete: !issues.some(isCategoryDefect),
    },
  };
}

export function formatCategoryCompletenessReport(report: CategoryCompletenessReport): string {
  const intentional = report.issues.length - report.defects.length;
  const lines = [
    `[sitemap] category completeness: ${report.included} included, ${report.excludedInactive} inactive excluded, ` +
      `${report.defects.length} defect(s), ${intentional} expected exclusion(s), of ${report.total} category row(s)`,
  ];
  for (const issue of report.issues) {
    const tag = isCategoryDefect(issue) ? 'DEFECT' : 'expected';
    lines.push(`  - [${tag}] ${issue.kind}: id=${issue.id ?? '?'} name=${JSON.stringify(issue.name)} slug=${JSON.stringify(issue.slug)} (${issue.detail})`);
  }
  return lines.join('\n');
}

/**
 * Whether category completeness should fail the route/build.
 *
 * `SITEMAP_STRICT_CATEGORY_SLUGS` wins when set:
 *   'true'  -> strict
 *   'false' -> not strict (explicit opt-out, e.g. a preview deployment)
 * Unset -> strict in a Production build, lenient elsewhere.
 *
 * Why production defaults to strict: the December 2026 incident was a category
 * source the sitemap could not address at all. The route answered HTTP 200 with
 * zero category URLs and nothing failed, so the defect surfaced only in a build
 * log. A genuine defect must now stop the build instead. Expected exclusions
 * (`not_indexable`) never trip it.
 */
export function resolveCategoryStrictMode(env: Record<string, string | undefined>): boolean {
  const flag = (env.SITEMAP_STRICT_CATEGORY_SLUGS || '').trim().toLowerCase();
  if (flag === 'true') return true;
  if (flag === 'false') return false;
  return isProductionBuild(env);
}

// Thrown in strict mode when completeness cannot be guaranteed.
export class CategoryCompletenessError extends Error {
  readonly report: CategoryCompletenessReport;

  constructor(report: CategoryCompletenessReport) {
    super(
      'Refusing to publish a sitemap with incomplete categories (strict mode).\n' +
        formatCategoryCompletenessReport(report)
    );
    this.name = 'CategoryCompletenessError';
    this.report = report;
  }
}

/**
 * Deduplicate by URL (first occurrence wins), then enforce the limit.
 * Returns the full, unique list. Throws SitemapOverflowError if it is over the
 * limit. It never slices.
 */
export function assembleSitemapEntries<T extends SitemapEntry>(
  groups: readonly T[][],
  limit: number = SITEMAP_PROTOCOL_MAX_URLS
): T[] {
  const seen = new Set<string>();
  const unique: T[] = [];
  for (const group of groups) {
    for (const entry of group) {
      if (seen.has(entry.url)) continue;
      seen.add(entry.url);
      unique.push(entry);
    }
  }
  if (unique.length > limit) {
    throw new SitemapOverflowError(unique.length, limit);
  }
  return unique;
}
