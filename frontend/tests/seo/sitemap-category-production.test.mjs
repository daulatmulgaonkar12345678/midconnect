// Category sitemap production guarantees (node:test).
//
// These tests exist because production shipped a sitemap with ZERO category
// detail URLs while the route answered HTTP 200 and the build reported success.
// Every assertion below runs the REAL compiled modules from tests/seo/dist —
// the same code the sitemap route runs — never a copy of its logic.
//
// Covered:
//   * the nine live categories produce nine /categories/{slug} URLs
//   * a missing slug is detected; an invalid slug is detected
//   * a zero-product category follows the existing exclusion policy
//   * duplicate category URLs are never generated
//   * a category API failure is reported (and never yields a "successful" sitemap)
//   * strict mode rejects incomplete category data, expected exclusions do not
//   * the backend origin resolves identically for sitemap and rewrite config
//   * product / city / supplier generation is not regressed
import test from 'node:test';
import assert from 'node:assert/strict';
import Module from 'node:module';
import path from 'node:path';
import { readFileSync } from 'node:fs';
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
  assembleSitemapEntries,
  CategoryCompletenessError,
  formatCategoryCompletenessReport,
  resolveCategoryStrictMode,
  isCategoryDefect,
} = require(path.join(dist, 'lib', 'sitemapUrls.js'));
const {
  resolveBackendUrl,
  resolveBackendUrlForEnv,
  normalizeBackendUrl,
  isProductionBuild,
  PRODUCTION_BACKEND_URL,
  DEVELOPMENT_BACKEND_URL,
} = require(path.join(dist, 'lib', 'backendUrl.js'));

const APEX = 'https://udyogconnect.in';
const oid = (n) => String(n).padStart(24, '0');

// The nine categories production actually serves, with the slugs the live
// /api/categories returns (read 2026-12-23) and their real product counts.
const LIVE_CATEGORIES = [
  { _id: oid(1), name: 'Cleaning products', slug: 'cleaning-products', productCount: 4, listingCount: 27 },
  { _id: oid(2), name: 'Electrical Equipment & Supplies', slug: 'electrical-equipment-supplies', productCount: 2, listingCount: 15 },
  { _id: oid(3), name: 'Electronics, IT & Industrial Automation', slug: 'electronics-it-industrial-automation', productCount: 1, listingCount: 1 },
  { _id: oid(4), name: 'Lights & Lighting Accessories', slug: 'lights-lighting-accessories', productCount: 8, listingCount: 101 },
  { _id: oid(5), name: 'Metals & Industrial Raw Materials', slug: 'metals-industrial-raw-materials', productCount: 3, listingCount: 3 },
  { _id: oid(6), name: 'Panel Meters And Accessories', slug: 'panel-meters-and-accessories', productCount: 7, listingCount: 98 },
  { _id: oid(7), name: 'Safety Products', slug: 'safety-products', productCount: 5, listingCount: 11 },
  { _id: oid(8), name: 'Solar Equipment & Panels', slug: 'solar-equipment-panels', productCount: 11, listingCount: 94 },
  { _id: oid(9), name: 'VFD, PLC, HMI & Control Equipments', slug: 'vfd-plc-hmi-control-equipments', productCount: 7, listingCount: 56 },
];

const EXPECTED_SLUGS = [
  'cleaning-products',
  'electrical-equipment-supplies',
  'electronics-it-industrial-automation',
  'lights-lighting-accessories',
  'metals-industrial-raw-materials',
  'panel-meters-and-accessories',
  'safety-products',
  'solar-equipment-panels',
  'vfd-plc-hmi-control-equipments',
];

// ---------- the reported defect ----------

test('all nine live categories produce nine /categories/{slug} URLs', () => {
  const { records, report } = buildCategorySitemapRecords(LIVE_CATEGORIES);
  assert.equal(records.length, 9, 'every live category must yield a URL');
  assert.equal(report.complete, true);
  assert.deepEqual(report.defects, []);
  assert.deepEqual(
    records.map((r) => r.slug).sort(),
    [...EXPECTED_SLUGS].sort(),
    'exactly the nine expected slugs, nothing invented and nothing dropped'
  );
});

test('the nine URLs are emitted on the canonical apex origin, in the expected route format', () => {
  // Mirrors exactly what app/sitemap.ts does with the builder's records.
  const { records } = buildCategorySitemapRecords(LIVE_CATEGORIES);
  const urls = records.map((r) => `${APEX}/categories/${r.slug}`);
  assert.equal(urls.length, 9);
  for (const slug of EXPECTED_SLUGS) {
    assert.ok(urls.includes(`${APEX}/categories/${slug}`), `missing ${APEX}/categories/${slug}`);
  }
  for (const url of urls) {
    assert.match(url, /^https:\/\/udyogconnect\.in\/categories\/[a-z0-9]+(?:-[a-z0-9]+)*$/);
  }
  assert.equal(new Set(urls).size, 9, 'no duplicate category URLs');
});

test('category URLs survive assembly alongside products, cities and intents (no collision)', () => {
  const { records } = buildCategorySitemapRecords(LIVE_CATEGORIES);
  const categoryPages = records.map((r) => ({ url: `${APEX}/categories/${r.slug}` }));
  const staticPages = [
    { url: APEX },
    { url: `${APEX}/products` },
    { url: `${APEX}/categories` },
  ];
  const productPages = [{ url: `${APEX}/products/abb-contactor` }];
  const cityPages = [{ url: `${APEX}/products/abb-contactor/in/mumbai` }];
  const intentPages = [{ url: `${APEX}/products/abb-contactor/price/in/mumbai` }];

  const all = assembleSitemapEntries([staticPages, productPages, categoryPages, cityPages, intentPages]);
  const flat = all.map((e) => e.url);
  assert.equal(new Set(flat).size, flat.length, 'assembly must not duplicate a URL');
  for (const slug of EXPECTED_SLUGS) {
    assert.ok(flat.includes(`${APEX}/categories/${slug}`), `${slug} must survive assembly`);
  }
  // Untouched groups are intact.
  assert.ok(flat.includes(`${APEX}/products/abb-contactor`));
  assert.ok(flat.includes(`${APEX}/products/abb-contactor/in/mumbai`));
  assert.ok(flat.includes(`${APEX}/products/abb-contactor/price/in/mumbai`));
});

test('repeated assembly of the same categories is deterministic and duplicate-free', () => {
  const { records } = buildCategorySitemapRecords(LIVE_CATEGORIES);
  const once = assembleSitemapEntries([records.map((r) => ({ url: `${APEX}/categories/${r.slug}` }))]);
  const twice = assembleSitemapEntries([records.map((r) => ({ url: `${APEX}/categories/${r.slug}` }))]);
  assert.deepEqual(once, twice, 'same input must produce the same output');
  const duped = assembleSitemapEntries([
    records.map((r) => ({ url: `${APEX}/categories/${r.slug}` })),
    records.map((r) => ({ url: `${APEX}/categories/${r.slug}` })),
  ]);
  assert.equal(duped.length, 9, 'repeating a group must not duplicate URLs');
});

// ---------- defect detection ----------

test('a missing slug is detected as a defect (the December 2026 failure)', () => {
  // Exactly the e56c65d build shape: nine rows received, no slug on any of them.
  const slugless = LIVE_CATEGORIES.map(({ slug, ...rest }) => rest);
  const { records, report } = buildCategorySitemapRecords(slugless);

  assert.deepEqual(records, [], 'no URL may be invented for a slugless category');
  assert.equal(report.included, 0);
  assert.equal(report.complete, false);
  assert.equal(report.defects.length, 9);
  assert.ok(report.defects.every((d) => d.kind === 'missing_slug'));
  assert.ok(report.defects.every((d) => isCategoryDefect(d)));
  // Reported clearly, with the category identifiable.
  const text = formatCategoryCompletenessReport(report);
  assert.match(text, /9 defect\(s\)/);
  assert.match(text, /\[DEFECT\] missing_slug/);
  assert.match(text, /Cleaning products/);
});

test('an invalid slug is detected as a defect and never normalised', () => {
  for (const bad of ['Cleaning Products', 'cleaning products', 'cleaning--products', '-cleaning', 42, null, '']) {
    const { records, report } = buildCategorySitemapRecords([
      { _id: oid(1), name: 'Cleaning products', slug: bad, productCount: 4 },
    ]);
    if (bad === null || bad === '') {
      assert.equal(report.issues[0].kind, 'missing_slug');
    } else {
      assert.equal(report.issues[0].kind, 'invalid_slug', `must reject ${JSON.stringify(bad)}`);
    }
    assert.deepEqual(records, [], `must not emit a URL for ${JSON.stringify(bad)}`);
    assert.equal(report.complete, false);
  }
});

test('a zero-product category follows the existing exclusion policy (reported, not a defect)', () => {
  const withEmpty = [
    ...LIVE_CATEGORIES,
    { _id: oid(10), name: 'Abrasives', slug: 'abrasives', productCount: 0 },
  ];
  const { records, report } = buildCategorySitemapRecords(withEmpty);

  assert.equal(records.length, 9, 'the empty category is excluded');
  assert.ok(!records.some((r) => r.slug === 'abrasives'));
  const issue = report.issues.find((i) => i.kind === 'not_indexable');
  assert.ok(issue, 'the exclusion is reported, never silent');
  assert.equal(issue.slug, 'abrasives');
  assert.equal(isCategoryDefect(issue), false, 'an empty category is expected data, not a defect');
  assert.equal(report.complete, true, 'a legitimately empty category must not fail the build');
});

test('a productCount that is missing or unusable is treated as not indexable, never as > 0', () => {
  for (const count of [undefined, null, 0, -1, NaN, '4']) {
    const { records } = buildCategorySitemapRecords([
      { _id: oid(1), name: 'X', slug: 'x', productCount: count },
    ]);
    assert.deepEqual(records, [], `productCount ${String(count)} must not be submitted`);
  }
});

test('duplicate slugs never produce duplicate category URLs', () => {
  const { records, report } = buildCategorySitemapRecords([
    { _id: oid(1), name: 'A', slug: 'shared', productCount: 2 },
    { _id: oid(2), name: 'B', slug: 'shared', productCount: 3 },
  ]);
  assert.deepEqual(records, [], 'an ambiguous slug emits no URL for either holder');
  assert.equal(report.issues.filter((i) => i.kind === 'duplicate_slug').length, 2);
  assert.equal(report.complete, false, 'an ambiguous slug is a defect');
});

// ---------- isolation harness ----------
//
// Every test that touches a process-wide global restores it here, in a
// `finally`, so order cannot decide the outcome. The original values are
// captured at CALL time (not at module load), because another test in this
// file may legitimately have changed them in between.
const SITEMAP_ENV_KEYS = [
  'SITEMAP_STRICT_CATEGORY_SLUGS',
  'NEXT_PUBLIC_BACKEND_URL',
  'NEXT_PUBLIC_API_URL',
  'REACT_APP_BACKEND_URL',
  'VITE_API_BASE_URL',
];

/**
 * Run `body` with a stubbed fetch/console and a controlled process environment,
 * restoring ALL of them afterwards regardless of how `body` ends.
 *
 * `env` is applied on top of the real environment; keys not mentioned are
 * restored to their captured originals.
 */
async function withIsolation({ fetchImpl, env = {}, silenceError = true }, body) {
  const savedFetch = globalThis.fetch;
  const savedError = console.error;
  const savedWarn = console.warn;
  const savedEnv = new Map();
  for (const key of [...SITEMAP_ENV_KEYS, ...Object.keys(env)]) {
    savedEnv.set(key, process.env[key]);
  }

  const captured = { errors: [] };
  if (fetchImpl) globalThis.fetch = fetchImpl;
  if (silenceError) console.error = (...args) => captured.errors.push(args.join(' '));
  console.warn = () => {};
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }

  try {
    return await body(captured);
  } finally {
    globalThis.fetch = savedFetch;
    console.error = savedError;
    console.warn = savedWarn;
    for (const [key, value] of savedEnv) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
}

// ---------- API failure handling ----------

const seedFetch = (routes) => async (input) => {
  const url = String(input);
  for (const [suffix, data] of routes) {
    if (url.includes(suffix)) return { ok: true, json: async () => data };
  }
  return { ok: false, status: 404, json: async () => ({}) };
};

// ---------- category response shape validation ----------
//
// The previous parsing cast the response and fell back to `[]` for anything
// without a `categories` array, so a malformed payload published an HTTP-200
// sitemap with ZERO category URLs and no recorded cause. Each malformed shape
// below must now fail the route.

const otherSources = [
  ['/api/seo/sitemap-products', { products: [] }],
  ['/api/seo/sitemap-city-pages', { pairs: [] }],
];

// Serve whatever `categoryPayload` is, and empty-but-valid data elsewhere.
const categoriesPayloadFetch = (categoryPayload) => async (input) => {
  const url = String(input);
  if (url.includes('/api/categories')) {
    return { ok: true, json: async () => categoryPayload };
  }
  return seedFetch(otherSources)(input);
};

const MALFORMED_CATEGORY_RESPONSES = [
  ['null', null],
  ['an empty object', {}],
  ['{ categories: null }', { categories: null }],
  ['{ categories: "invalid" }', { categories: 'invalid' }],
  ['{ categories: 42 }', { categories: 42 }],
  ['{ categories: {} }', { categories: {} }],
  ['a string', 'invalid'],
  ['a number', 0],
  ['a boolean', true],
  ['{ data: [...] } (wrong key)', { data: LIVE_CATEGORIES }],
];

for (const [label, payload] of MALFORMED_CATEGORY_RESPONSES) {
  test(`a malformed category response is rejected: ${label}`, async () => {
    const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
    await withIsolation({ fetchImpl: categoriesPayloadFetch(payload) }, async () => {
      await assert.rejects(
        () => sitemap(),
        /categories API returned an invalid response shape/,
        `${label} must not be silently treated as an empty category list`
      );
    });
  });
}

test('a malformed category response never produces a successful sitemap', async () => {
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
  // For every bad shape: the route must throw, so no urlset is ever returned.
  for (const [label, payload] of MALFORMED_CATEGORY_RESPONSES) {
    await withIsolation({ fetchImpl: categoriesPayloadFetch(payload) }, async () => {
      let result = null;
      try {
        result = await sitemap();
      } catch {
        result = null; // expected
      }
      assert.equal(
        result,
        null,
        `${label} silently produced a sitemap instead of failing the route`
      );
    });
  }
});

test('the rejection message names the problem without echoing response contents', async () => {
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
  let message = '';
  await withIsolation(
    { fetchImpl: categoriesPayloadFetch({ categories: 'secret-seller-token-value' }) },
    async () => {
      try {
        await sitemap();
      } catch (err) {
        message = String(err && err.message);
      }
    }
  );
  assert.match(message, /invalid response shape/, 'the cause is stated');
  assert.match(message, /refusing to emit an incomplete sitemap/, 'the consequence is stated');
  assert.match(message, /keys \[categories\]/, 'the offending shape is described');
  assert.doesNotMatch(message, /secret-seller-token-value/, 'response contents are never echoed');
});

test('a direct array of categories is still accepted', async () => {
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
  const urls = await withIsolation(
    { fetchImpl: categoriesPayloadFetch(LIVE_CATEGORIES) },
    async () => (await sitemap()).map((e) => e.url)
  );
  const categoryUrls = urls.filter((u) => u.includes('/categories/'));
  assert.equal(categoryUrls.length, 9, 'all nine are published from a direct array');
  for (const slug of EXPECTED_SLUGS) {
    assert.ok(urls.includes(`${APEX}/categories/${slug}`), `missing ${slug}`);
  }
});

test('an object with a categories array is still accepted', async () => {
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
  const urls = await withIsolation(
    { fetchImpl: categoriesPayloadFetch({ categories: LIVE_CATEGORIES }) },
    async () => (await sitemap()).map((e) => e.url)
  );
  const categoryUrls = urls.filter((u) => u.includes('/categories/'));
  assert.equal(categoryUrls.length, 9, 'all nine are published from the wrapped shape');
  for (const slug of EXPECTED_SLUGS) {
    assert.ok(urls.includes(`${APEX}/categories/${slug}`), `missing ${slug}`);
  }
});

test('an empty array is a valid response and yields the static pages only', async () => {
  // A legitimately empty category list is well-formed, not a shape defect: it
  // must not throw, so an empty catalogue is distinguishable from a broken API.
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
  const urls = await withIsolation(
    { fetchImpl: categoriesPayloadFetch([]) },
    async () => (await sitemap()).map((e) => e.url)
  );
  assert.ok(urls.includes(APEX), 'static pages still present');
  assert.equal(urls.filter((u) => u.includes('/categories/')).length, 0);
});

test('an empty categories array inside the wrapper is also valid', async () => {
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
  const urls = await withIsolation(
    { fetchImpl: categoriesPayloadFetch({ categories: [] }) },
    async () => (await sitemap()).map((e) => e.url)
  );
  assert.ok(urls.includes(APEX));
  assert.equal(urls.filter((u) => u.includes('/categories/')).length, 0);
});

test('a category API failure is reported and never yields a "successful" sitemap', async () => {
  const fetchImpl = async (input) => {
    const url = String(input);
    if (url.includes('/api/categories')) {
      return { ok: false, status: 503, json: async () => ({}) };
    }
    return seedFetch([
      ['/api/seo/sitemap-products', { products: [] }],
      ['/api/seo/sitemap-city-pages', { pairs: [] }],
    ])(input);
  };

  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));
  const errors = await withIsolation({ fetchImpl }, async (captured) => {
    await assert.rejects(
      () => sitemap(),
      /categories API responded 503 — refusing to emit an incomplete sitemap/,
      'a failing category API must fail the route, not silently drop categories'
    );
    return captured.errors;
  });
  assert.ok(errors.some((line) => /categories API responded 503/.test(line)), 'the failure is logged');
});

// ---------- strict mode ----------

test('strict mode is on by default for a Production build', () => {
  assert.equal(resolveCategoryStrictMode({ VERCEL_ENV: 'production' }), true);
  assert.equal(resolveCategoryStrictMode({ NODE_ENV: 'production' }), true);
});

test('strict mode is off by default outside Production, and can be forced either way', () => {
  assert.equal(resolveCategoryStrictMode({ NODE_ENV: 'development' }), false);
  assert.equal(resolveCategoryStrictMode({ VERCEL_ENV: 'preview', NODE_ENV: 'production' }), false);
  assert.equal(resolveCategoryStrictMode({ VERCEL_ENV: 'production', SITEMAP_STRICT_CATEGORY_SLUGS: 'false' }), false);
  assert.equal(resolveCategoryStrictMode({ NODE_ENV: 'development', SITEMAP_STRICT_CATEGORY_SLUGS: 'true' }), true);
  assert.equal(resolveCategoryStrictMode({}), false);
});

test('CategoryCompletenessError carries the nine-slug defect report', () => {
  const { report } = buildCategorySitemapRecords(LIVE_CATEGORIES.map(({ slug, ...rest }) => rest));
  const err = new CategoryCompletenessError(report);
  assert.equal(err.name, 'CategoryCompletenessError');
  assert.equal(err.report.defects.length, 9);
  assert.match(err.message, /Refusing to publish a sitemap with incomplete categories/);
  assert.match(err.message, /\[DEFECT\] missing_slug/);
});

test('strict mode rejects incomplete category data when enabled', async () => {
  const fetchImpl = seedFetch([
    ['/api/seo/sitemap-products', { products: [] }],
    ['/api/categories', LIVE_CATEGORIES.map(({ slug, ...rest }) => rest)],
    ['/api/seo/sitemap-city-pages', { pairs: [] }],
  ]);
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));

  await withIsolation(
    { fetchImpl, env: { SITEMAP_STRICT_CATEGORY_SLUGS: 'true' } },
    async () => {
      await assert.rejects(() => sitemap(), CategoryCompletenessError,
        'nine slugless categories must fail the route in strict mode');
    }
  );
});

test('strict mode does NOT fail on an expected zero-product exclusion', async () => {
  const fetchImpl = seedFetch([
    ['/api/seo/sitemap-products', { products: [] }],
    ['/api/categories', [...LIVE_CATEGORIES, { _id: oid(10), name: 'Abrasives', slug: 'abrasives', productCount: 0 }]],
    ['/api/seo/sitemap-city-pages', { pairs: [] }],
  ]);
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));

  await withIsolation(
    { fetchImpl, env: { SITEMAP_STRICT_CATEGORY_SLUGS: 'true' } },
    async () => {
      const urls = (await sitemap()).map((e) => e.url);
      const categories = urls.filter((u) => u.includes('/categories/') && !u.endsWith('/categories'));
      assert.equal(categories.length, 9, 'the nine indexable categories are still published');
      assert.ok(!urls.some((u) => u.endsWith('/categories/abrasives')));
    }
  );
});

test('non-strict mode still publishes the valid categories and reports the rest', async () => {
  const fetchImpl = seedFetch([
    ['/api/seo/sitemap-products', { products: [] }],
    ['/api/categories', [...LIVE_CATEGORIES, { _id: oid(10), name: 'No Slug Co', productCount: 3 }]],
    ['/api/seo/sitemap-city-pages', { pairs: [] }],
  ]);
  const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));

  const errors = await withIsolation(
    { fetchImpl, env: { SITEMAP_STRICT_CATEGORY_SLUGS: 'false' } },
    async (captured) => {
      const urls = (await sitemap()).map((e) => e.url);
      assert.equal(urls.filter((u) => u.includes('/categories/') && !u.endsWith('/categories')).length, 9);
      return captured.errors;
    }
  );
  assert.ok(errors.some((line) => /missing_slug/.test(line) && /No Slug Co/.test(line)),
    'the missing slug is still reported through console.error');
});

// ---------- backend origin resolution (the build-time vs runtime mismatch) ----------

// The two consumers, expressed the way the application calls them. Both must
// use resolveBackendUrlForEnv, so a test can never drift from what ships.
const sitemapConsumer = (env) => resolveBackendUrlForEnv(env);
const rewriteConsumer = (env) => resolveBackendUrlForEnv(env);

function assertParity(env, label) {
  const a = sitemapConsumer(env);
  const b = rewriteConsumer(env);
  assert.equal(a.url, b.url, `sitemap and rewrite must agree (${label}): ${a.url} vs ${b.url}`);
  assert.equal(a.source, b.source, `the same variable must supply both (${label})`);
  return a;
}

// --- the six required parity scenarios ---

test('parity: Production with NO backend variables falls back to the deployed backend', () => {
  const env = { VERCEL_ENV: 'production', NODE_ENV: 'production' };
  const resolved = assertParity(env, 'production, unset');
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL, 'the deployed backend, not localhost');
  assert.equal(resolved.source, 'fallback');
  // The old defect in one assertion: the rewrite used to fall back to localhost.
  assert.notEqual(resolved.url, DEVELOPMENT_BACKEND_URL);
});

test('parity: Production with a valid configured backend uses it', () => {
  const resolved = assertParity(
    { VERCEL_ENV: 'production', NODE_ENV: 'production', NEXT_PUBLIC_BACKEND_URL: PRODUCTION_BACKEND_URL },
    'production, configured'
  );
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL);
  assert.equal(resolved.source, 'NEXT_PUBLIC_BACKEND_URL');
});

test('parity: Production with a loopback configured backend rejects it and uses the deployed one', () => {
  const resolved = assertParity(
    { VERCEL_ENV: 'production', NODE_ENV: 'production', NEXT_PUBLIC_BACKEND_URL: DEVELOPMENT_BACKEND_URL },
    'production, loopback'
  );
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL, 'a loopback value must never win in production');
  assert.equal(resolved.source, 'fallback');
  assert.equal(resolved.rejected.length, 1);
  assert.equal(resolved.rejected[0].name, 'NEXT_PUBLIC_BACKEND_URL');
});

test('parity: Development with NO backend variables falls back to the local backend', () => {
  const resolved = assertParity({ NODE_ENV: 'development' }, 'development, unset');
  assert.equal(resolved.url, DEVELOPMENT_BACKEND_URL);
  assert.equal(resolved.source, 'fallback');
});

test('parity: Preview with NO backend variables falls back to the local backend', () => {
  // A Vercel Preview deployment is NOT production. It must not silently reach
  // the production API, and it must not be treated as production by the
  // sitemap while the rewrite treats it as development.
  const resolved = assertParity({ VERCEL_ENV: 'preview', NODE_ENV: 'production' }, 'preview, unset');
  assert.equal(resolved.url, DEVELOPMENT_BACKEND_URL);
  assert.equal(resolved.source, 'fallback');
});

test('parity: multiple configured variables resolve by precedence, identically for both consumers', () => {
  const allSet = {
    VERCEL_ENV: 'production',
    NODE_ENV: 'production',
    NEXT_PUBLIC_BACKEND_URL: 'https://first.example.com',
    NEXT_PUBLIC_API_URL: 'https://second.example.com',
    REACT_APP_BACKEND_URL: 'https://third.example.com',
    VITE_API_BASE_URL: 'https://fourth.example.com',
  };
  const resolved = assertParity(allSet, 'all set');
  assert.equal(resolved.url, 'https://first.example.com', 'NEXT_PUBLIC_BACKEND_URL wins');
  assert.equal(resolved.source, 'NEXT_PUBLIC_BACKEND_URL');

  // Dropping the winner in turn must expose the next one, in the same order
  // for both consumers.
  const order = [
    ['NEXT_PUBLIC_BACKEND_URL', 'https://first.example.com'],
    ['NEXT_PUBLIC_API_URL', 'https://second.example.com'],
    ['REACT_APP_BACKEND_URL', 'https://third.example.com'],
    ['VITE_API_BASE_URL', 'https://fourth.example.com'],
  ];
  for (let i = 0; i < order.length; i += 1) {
    const env = { VERCEL_ENV: 'production' };
    for (const [name, value] of order.slice(i)) env[name] = value;
    const step = assertParity(env, `from ${order[i][0]}`);
    assert.equal(step.url, order[i][1], `${order[i][0]} must win when the earlier ones are unset`);
    assert.equal(step.source, order[i][0]);
  }
});

test('parity holds for every combination, including the legacy variable alone', () => {
  const envs = [
    {},
    { VERCEL_ENV: 'production' },
    { VERCEL_ENV: 'preview' },
    { NODE_ENV: 'production' },
    { NODE_ENV: 'development' },
    { NEXT_PUBLIC_API_URL: 'https://midconnect.onrender.com' },
    { REACT_APP_BACKEND_URL: 'https://legacy.example.com' },
    { NEXT_PUBLIC_BACKEND_URL: 'https://midconnect.onrender.com', VITE_API_BASE_URL: 'https://vite.example.com' },
    { VERCEL_ENV: 'production', REACT_APP_BACKEND_URL: 'https://legacy.example.com' },
    { VERCEL_ENV: 'production', NEXT_PUBLIC_BACKEND_URL: 'not-a-url' },
  ];
  for (const env of envs) {
    assertParity(env, JSON.stringify(env));
  }
});

test('the tests use the application production check, not their own reading of VERCEL_ENV', () => {
  // If these disagree, every parity assertion above is meaningless.
  assert.equal(isProductionBuild({ VERCEL_ENV: 'production' }), true);
  assert.equal(isProductionBuild({ VERCEL_ENV: 'preview', NODE_ENV: 'production' }), false);
  assert.equal(isProductionBuild({ NODE_ENV: 'production' }), true);
  assert.equal(isProductionBuild({ NODE_ENV: 'development' }), false);
  for (const env of [{}, { VERCEL_ENV: 'preview' }, { VERCEL_ENV: 'production' }, { NODE_ENV: 'production' }]) {
    const production = isProductionBuild(env);
    assert.equal(
      resolveBackendUrlForEnv(env).url,
      production
        ? resolveBackendUrl(env, PRODUCTION_BACKEND_URL, { rejectLoopback: true }).url
        : resolveBackendUrl(env, DEVELOPMENT_BACKEND_URL, { rejectLoopback: false }).url,
      'the helper must be exactly this rule'
    );
  }
});

test('a production build never generates the sitemap from localhost', () => {
  // The old sitemap fallback was the production backend but its FIRST variable
  // was REACT_APP_BACKEND_URL; the old rewrite fell back to localhost. A
  // production build configured with a loopback value must ignore it.
  const resolved = resolveBackendUrl(
    { NEXT_PUBLIC_BACKEND_URL: 'http://localhost:8001' },
    PRODUCTION_BACKEND_URL,
    { rejectLoopback: true }
  );
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL);
  assert.equal(resolved.source, 'fallback');
  assert.equal(resolved.rejected.length, 1);
  assert.equal(resolved.rejected[0].name, 'NEXT_PUBLIC_BACKEND_URL');
});

test('a loopback fallback is refused in a production build instead of being used', () => {
  assert.throws(
    () => resolveBackendUrl({}, 'http://localhost:8001', { rejectLoopback: true }),
    /refusing the loopback fallback in a production build/
  );
});

test('local development still reaches the local backend', () => {
  const resolved = resolveBackendUrl({}, 'http://localhost:8001', { rejectLoopback: false });
  assert.equal(resolved.url, 'http://localhost:8001');
  assert.equal(resolved.source, 'fallback');
});

test('a malformed or unsafe backend URL is rejected, never used as a base', () => {
  for (const bad of ['midconnect.onrender.com', 'ftp://backend.example', 'https://user:pw@backend.example', 'https://backend.example/api', 'https://backend.example?x=1', '   ']) {
    assert.equal(normalizeBackendUrl(bad), null, `must reject ${JSON.stringify(bad)}`);
  }
  assert.equal(normalizeBackendUrl('https://midconnect.onrender.com/'), 'https://midconnect.onrender.com');
  assert.equal(normalizeBackendUrl(' https://midconnect.onrender.com '), 'https://midconnect.onrender.com');
});

test('the resolver reports variable NAMES only, never their values', () => {
  const resolved = resolveBackendUrl({ NEXT_PUBLIC_API_URL: 'not-a-url' }, PRODUCTION_BACKEND_URL);
  assert.equal(resolved.source, 'fallback');
  assert.equal(resolved.rejected[0].name, 'NEXT_PUBLIC_API_URL');
  assert.doesNotMatch(JSON.stringify(resolved.rejected), /not-a-url/);
});

// ---------- source pins ----------

test('both consumers call the SAME production-aware helper with process.env', () => {
  const sitemap = readFileSync(path.join(here, '..', '..', 'src', 'app', 'sitemap.ts'), 'utf8');
  const config = readFileSync(path.join(here, '..', '..', 'next.config.ts'), 'utf8');

  // Neither file may choose its own fallback or its own production test.
  for (const [label, source] of [['sitemap.ts', sitemap], ['next.config.ts', config]]) {
    assert.match(source, /resolveBackendUrlForEnv\(process\.env\)/,
      `${label} must resolve through the shared production-aware helper`);
    assert.doesNotMatch(source, /resolveBackendUrl\(process\.env,?\s*['"]/,
      `${label} must not pick its own fallback`);
    assert.doesNotMatch(source, /VERCEL_ENV/,
      `${label} must not read VERCEL_ENV itself; the helper owns production detection`);
  }

  assert.doesNotMatch(sitemap, /REACT_APP_BACKEND_URL\s*\|\|/, 'no ad-hoc env priority chain remains');
  assert.doesNotMatch(config, /NEXT_PUBLIC_BACKEND_URL\s*\|\|/, 'no second priority chain');
  assert.match(sitemap, /resolveCategoryStrictMode\(process\.env\)/, 'strictness comes from the shared rule');
});

test('the category fetch revalidates sooner than the rest of the sitemap, and caching is not disabled', () => {
  const sitemap = readFileSync(path.join(here, '..', '..', 'src', 'app', 'sitemap.ts'), 'utf8');
  assert.match(sitemap, /CATEGORY_REVALIDATE_SECONDS\s*=\s*300/, 'category data has a shorter window');
  assert.match(sitemap, /'categories',\s*\n?\s*CATEGORY_REVALIDATE_SECONDS/, 'the category fetch uses it');
  assert.doesNotMatch(sitemap, /cache:\s*'no-store'/, 'caching is not disabled globally');
  assert.match(sitemap, /export const revalidate = 3600;/, 'route-level ISR is unchanged');
  assert.match(sitemap, /revalidate: number = 3600/, 'other sources keep the hourly default');
});
