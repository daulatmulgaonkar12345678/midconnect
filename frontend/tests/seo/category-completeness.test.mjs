// Category sitemap completeness regression (node:test).
//
// Eligible categories with a valid persisted slug must each produce exactly one
// URL. Missing, invalid and duplicate slugs must be REPORTED, never guessed or
// silently dropped. Runs the real compiled sources (dist/...) produced by
// tsconfig.seo.json, the same way sitemap-truncation.test.mjs does.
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
const {
  buildCategorySitemapRecords,
  CategoryCompletenessError,
  CATEGORY_API_ROW_LIMIT,
} = require(path.join(dist, 'lib', 'sitemapUrls.js'));

const APEX = 'https://udyogconnect.in';
const id = (n) => n.toString(16).padStart(24, '0');

// ---------- pure builder ----------

test('every eligible category with a valid slug is included exactly once', () => {
  const { records, report } = buildCategorySitemapRecords([
    { _id: id(1), name: 'Pumps', slug: 'pumps', updatedAt: '2026-01-02T00:00:00Z', productCount: 4 },
    { _id: id(2), name: 'Safety Products', slug: 'safety-products', productCount: 1 },
    { _id: id(3), name: 'VFD 2', slug: 'vfd-2', productCount: 2 },
  ]);
  assert.deepEqual(records.map((r) => r.slug), ['pumps', 'safety-products', 'vfd-2']);
  assert.equal(report.included, 3);
  assert.equal(report.complete, true);
  assert.deepEqual(report.issues, []);
});

test('a missing slug (absent, null or empty) is reported and no URL is invented', () => {
  const { records, report } = buildCategorySitemapRecords([
    { _id: id(1), name: 'Pumps', slug: 'pumps', productCount: 3 },
    { _id: id(2), name: 'Cable Glands', productCount: 1 },
    { _id: id(3), name: 'Fans', slug: null, productCount: 1 },
    { _id: id(4), name: 'Valves', slug: '', productCount: 1 },
  ]);
  assert.deepEqual(records.map((r) => r.slug), ['pumps']);
  assert.equal(report.complete, false);
  const missing = report.issues.filter((i) => i.kind === 'missing_slug');
  assert.equal(missing.length, 3);
  assert.deepEqual(missing.map((i) => i.name).sort(), ['Cable Glands', 'Fans', 'Valves']);
});

test('an invalid slug is detected and excluded, never normalised', () => {
  const badSlugs = ['Pumps', 'pumps pro', 'pumps--x', '-pumps', 'pumps-', 42, { x: 1 }, '   '];
  for (const bad of badSlugs) {
    const { records, report } = buildCategorySitemapRecords([
      { _id: id(9), name: 'Pumps', slug: bad },
    ]);
    assert.deepEqual(records, [], `must not emit a URL for ${JSON.stringify(bad)}`);
    assert.equal(report.issues.length, 1, `must report ${JSON.stringify(bad)}`);
    assert.equal(report.issues[0].kind, 'invalid_slug');
  }
});

test('a 24-hex ObjectId-like slug is invalid, since it would collide with /categories/<id>', () => {
  const oid = id(0xabcdef);
  const { records, report } = buildCategorySitemapRecords([{ _id: oid, name: 'X', slug: oid }]);
  assert.deepEqual(records, []);
  assert.equal(report.issues[0].kind, 'invalid_slug');
});

test('duplicate slugs emit no URL for any holder and every holder is reported', () => {
  const { records, report } = buildCategorySitemapRecords([
    { _id: id(1), name: 'Pumps A', slug: 'pumps', productCount: 2 },
    { _id: id(2), name: 'Pumps B', slug: 'pumps', productCount: 3 },
    { _id: id(3), name: 'Valves', slug: 'valves', productCount: 1 },
  ]);
  assert.deepEqual(records.map((r) => r.slug), ['valves']);
  const dupes = report.issues.filter((i) => i.kind === 'duplicate_slug');
  assert.equal(dupes.length, 2);
  assert.equal(report.complete, false);
});

test('inactive categories are excluded silently and counted, not reported as errors', () => {
  const { records, report } = buildCategorySitemapRecords([
    { _id: id(1), name: 'Old', slug: 'old', isActive: false, productCount: 2 },
    { _id: id(2), name: 'Live', slug: 'live', isActive: true, productCount: 2 },
    { _id: id(3), name: 'Unset active flag', slug: 'unset-flag', productCount: 2 },
  ]);
  assert.deepEqual(records.map((r) => r.slug), ['live', 'unset-flag']);
  assert.equal(report.excludedInactive, 1);
  assert.equal(report.complete, true);
});

test('no temporary or name-derived slug is ever generated', () => {
  const { records } = buildCategorySitemapRecords([
    { _id: id(1), name: 'Cable Glands', slug: null },
    { _id: id(2), name: 'Fans', slugLegacy: 'fans' },
  ]);
  assert.deepEqual(records, []);
});

test('a source at the API row limit is flagged as possibly truncated', () => {
  const rows = Array.from({ length: CATEGORY_API_ROW_LIMIT }, (_, i) => ({
    _id: id(i + 1),
    name: `Cat ${i}`,
    slug: `cat-${i}`,
    productCount: 1,
  }));
  const { report } = buildCategorySitemapRecords(rows);
  assert.equal(report.complete, false);
  assert.equal(report.issues.at(-1).kind, 'possible_truncation');
  assert.equal(report.included, CATEGORY_API_ROW_LIMIT, 'valid URLs are still kept');
});

test('CategoryCompletenessError carries the report and a refusal message', () => {
  const { report } = buildCategorySitemapRecords([{ _id: id(1), name: 'Cable Glands' }]);
  const err = new CategoryCompletenessError(report);
  assert.ok(err instanceof Error);
  assert.equal(err.report.issues[0].kind, 'missing_slug');
  assert.match(err.message, /Refusing to publish a sitemap with incomplete categories/);
});

// ---------- sitemap(): end-to-end through the compiled default export ----------

const apiData = new Map();
globalThis.fetch = async (input) => {
  const url = String(input);
  for (const [suffix, data] of apiData) {
    if (url.includes(suffix)) return { ok: true, json: async () => data };
  }
  return { ok: false, status: 404, json: async () => ({}) };
};
const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));

function seed(categories) {
  apiData.clear();
  apiData.set('/api/seo/sitemap-products', { products: [] });
  apiData.set('/api/categories', categories);
  apiData.set('/api/seo/sitemap-city-pages', { pairs: [] });
}

const categoryUrls = async () =>
  (await sitemap()).map((e) => e.url).filter((u) => u.includes('/categories/') && !u.endsWith('/categories'));

test('sitemap() emits valid category URLs and logs missing slugs as an error', async () => {
  seed([
    { _id: id(1), name: 'Pumps', slug: 'pumps', productCount: 2 },
    { _id: id(2), name: 'Cable Glands', productCount: 1 },
  ]);
  const errors = [];
  const original = console.error;
  console.error = (...args) => errors.push(args.join(' '));
  try {
    const urls = await categoryUrls();
    assert.deepEqual(urls, [`${APEX}/categories/pumps`]);
  } finally {
    console.error = original;
  }
  assert.ok(errors.some((line) => /missing_slug/.test(line) && /Cable Glands/.test(line)),
    'missing slug must be reported through console.error');
});

test('sitemap() never publishes a generated slug for a category without one', async () => {
  seed([{ _id: id(1), name: 'Cable Glands' }]);
  const original = console.error;
  console.error = () => {};
  try {
    assert.deepEqual(await categoryUrls(), []);
  } finally {
    console.error = original;
  }
});

test('sitemap() fails the route in strict mode when completeness cannot be guaranteed', async () => {
  seed([{ _id: id(1), name: 'Cable Glands' }]);
  const original = console.error;
  console.error = () => {};
  process.env.SITEMAP_STRICT_CATEGORY_SLUGS = 'true';
  try {
    await assert.rejects(() => sitemap(), CategoryCompletenessError);
  } finally {
    delete process.env.SITEMAP_STRICT_CATEGORY_SLUGS;
    console.error = original;
  }
});

test('sitemap() keeps publishing valid categories in non-strict mode even with issues', async () => {
  seed([
    { _id: id(1), name: 'Pumps A', slug: 'pumps', productCount: 2 },
    { _id: id(2), name: 'Pumps B', slug: 'pumps', productCount: 3 },
    { _id: id(3), name: 'Fans', slug: 'fans', productCount: 1 },
  ]);
  const original = console.error;
  console.error = () => {};
  try {
    assert.deepEqual(await categoryUrls(), [`${APEX}/categories/fans`]);
  } finally {
    console.error = original;
  }
});
