// Sitemap <-> category page indexability parity (2026-12-19 correction).
//
// THE DEFECT THIS PINS
// --------------------
// The sitemap submitted every category with a valid slug while the category
// page told product-less categories `noindex`. A sitemap URL that asks not to
// be indexed is a contradiction ("Submitted URL marked noindex" in Search
// Console).
//
// THE RULE (single definition)
// ----------------------------
// `isCategoryIndexable()` in lib/categorySeo.ts. BOTH sides call it:
//   * src/app/categories/[slug]/page.tsx -> generateMetadata robots
//   * src/lib/sitemapUrls.ts -> buildCategorySitemapRecords
//
// These tests run the REAL compiled modules (tests/seo/dist) — no copied
// logic — and assert the two decisions agree for every category shape.
import test from 'node:test';
import assert from 'node:assert/strict';
import Module from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const here = path.dirname(fileURLToPath(import.meta.url));
const dist = path.join(here, 'dist');
const stub = (name) => path.join(here, 'stubs', name);
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (request.startsWith('@/')) {
    return originalResolve.call(this, path.join(dist, request.slice(2)), ...rest);
  }
  if (request === 'next/font/google') {
    return originalResolve.call(this, stub('next-font-google.js'), ...rest);
  }
  if (request.endsWith('.css')) {
    return originalResolve.call(this, stub('empty.js'), ...rest);
  }
  return originalResolve.call(this, request, ...rest);
};

const require = createRequire(import.meta.url);
const { isCategoryIndexable } = require(path.join(dist, 'lib', 'categorySeo.js'));
const { buildCategorySitemapRecords } = require(path.join(dist, 'lib', 'sitemapUrls.js'));

// The decision the category page's generateMetadata makes, expressed with the
// SAME function it calls. Kept as a one-line adapter so this file cannot
// accidentally re-implement the rule.
const pageSaysIndex = (category) => isCategoryIndexable(category);

const oid = (n) => String(n).padStart(24, '0');
const submittedSlugs = (categories) =>
  buildCategorySitemapRecords(categories).records.map((r) => r.slug);

// ---------------------------------------------------------------------------
test('sitemap submits ONLY categories the page indexes', () => {
  const categories = [
    { _id: oid(1), name: 'Live', slug: 'live', productCount: 12 },
    { _id: oid(2), name: 'Empty', slug: 'empty', productCount: 0 },
    { _id: oid(3), name: 'No count', slug: 'no-count' },
    { _id: oid(4), name: 'ObjectId slug', slug: oid(4), productCount: 5 },
    { _id: oid(5), name: 'Missing slug', productCount: 5 },
    { _id: oid(6), name: 'Bad slug', slug: 'Not A Slug', productCount: 5 },
  ];

  const submitted = submittedSlugs(categories);
  const indexed = categories.filter(pageSaysIndex).map((c) => c.slug);

  assert.deepEqual(submitted, ['live'], 'only the genuinely indexable category is submitted');
  assert.deepEqual(submitted, indexed, 'sitemap and page indexability must agree exactly');
});

test('every category: submitted <=> page says index (exhaustive agreement)', () => {
  const shapes = [
    { label: 'products + valid slug', slug: 'a', productCount: 3, expect: true },
    { label: 'one product', slug: 'b', productCount: 1, expect: true },
    { label: 'zero products', slug: 'c', productCount: 0, expect: false },
    { label: 'missing count', slug: 'd', expect: false },
    { label: 'null count', slug: 'e', productCount: null, expect: false },
    { label: 'negative count', slug: 'f', productCount: -2, expect: false },
    { label: 'NaN count', slug: 'g', productCount: NaN, expect: false },
    { label: 'string count', slug: 'h', productCount: '9', expect: false },
    { label: 'empty slug', slug: '', productCount: 4, expect: false },
    { label: 'uppercase slug', slug: 'Live', productCount: 4, expect: false },
    { label: 'ObjectId slug', slug: oid(7), productCount: 4, expect: false },
  ];

  for (const shape of shapes) {
    const category = { _id: oid(1), name: shape.label, slug: shape.slug, productCount: shape.productCount };
    const pageIndex = pageSaysIndex(category);
    const submitted = submittedSlugs([category]).length === 1;

    assert.equal(pageIndex, shape.expect, `${shape.label}: page indexability`);
    assert.equal(submitted, shape.expect, `${shape.label}: sitemap submission`);
    assert.equal(submitted, pageIndex, `${shape.label}: sitemap and page must agree`);
  }
});

test('an excluded category is reported, never silently dropped', () => {
  const { records, report } = buildCategorySitemapRecords([
    { _id: oid(1), name: 'Live', slug: 'live', productCount: 2 },
    { _id: oid(2), name: 'Empty', slug: 'empty', productCount: 0 },
  ]);

  assert.deepEqual(records.map((r) => r.slug), ['live']);
  const notIndexable = report.issues.filter((i) => i.kind === 'not_indexable');
  assert.equal(notIndexable.length, 1, 'the noindex category is reported');
  assert.equal(notIndexable[0].slug, 'empty');
  // completeness stays honest: the exclusion is visible, not hidden
  assert.equal(report.included, 1);
});

test('a product-less category does not invalidate the whole sitemap (not an error)', () => {
  // Deliberate exclusion is expected data, not a defect: strict mode must not
  // fail the route because a category legitimately has no products.
  const { records } = buildCategorySitemapRecords([
    { _id: oid(1), name: 'Empty', slug: 'empty', productCount: 0 },
  ]);
  assert.deepEqual(records, []);
});

test('duplicate slugs remain excluded even when both are indexable', () => {
  const { records, report } = buildCategorySitemapRecords([
    { _id: oid(1), name: 'A', slug: 'dup', productCount: 3 },
    { _id: oid(2), name: 'B', slug: 'dup', productCount: 5 },
  ]);
  assert.deepEqual(records, [], 'ambiguous slug emits no URL for any holder');
  assert.ok(report.issues.some((i) => i.kind === 'duplicate_slug'));
});
