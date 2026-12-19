// P0 sitemap truncation regression (node:test).
//
// The sitemap used to end with `all.slice(0, MAX_URLS)`, silently dropping
// every URL past the cap. These tests lock in the replacement: the full list
// is returned or an explicit SitemapOverflowError is thrown. Nothing is
// truncated.
//
// Runs the REAL compiled sources (dist/lib/sitemapUrls.js and
// dist/app/sitemap.js) through tsc -p tests/seo/tsconfig.seo.json.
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
const urlsModule = require(path.join(dist, 'lib', 'sitemapUrls.js'));
const { assembleSitemapEntries, SitemapOverflowError, SITEMAP_PROTOCOL_MAX_URLS } = urlsModule;

const APEX = 'https://udyogconnect.in';
const entry = (i) => ({ url: `${APEX}/products/item-${i}`, changeFrequency: 'weekly', priority: 0.8 });
const many = (n, start = 0) => Array.from({ length: n }, (_, i) => entry(start + i));

// ---------- assembleSitemapEntries: count boundaries ----------

test('limit is the sitemap protocol maximum of 50 000 and is not raised', () => {
  assert.equal(SITEMAP_PROTOCOL_MAX_URLS, 50000);
});

test('below-limit count returns every URL in order', () => {
  const out = assembleSitemapEntries([many(10)]);
  assert.equal(out.length, 10);
  assert.equal(out[0].url, `${APEX}/products/item-0`);
  assert.equal(out[9].url, `${APEX}/products/item-9`);
});

test('exactly-at-limit count returns all URLs with no error', () => {
  const out = assembleSitemapEntries([many(50000)], 50000);
  assert.equal(out.length, 50000);
  assert.equal(out[49999].url, `${APEX}/products/item-49999`);
});

test('above-limit count throws SitemapOverflowError and never truncates', () => {
  assert.throws(
    () => assembleSitemapEntries([many(50001)], 50000),
    (err) => {
      assert.ok(err instanceof SitemapOverflowError, 'expected SitemapOverflowError');
      assert.equal(err.urlCount, 50001);
      assert.equal(err.limit, 50000);
      assert.match(err.message, /Refusing to emit a truncated sitemap/);
      return true;
    }
  );
});

test('above-limit count is detected across multiple groups, not just one', () => {
  assert.throws(
    () => assembleSitemapEntries([many(30000), many(20001, 30000)], 50000),
    SitemapOverflowError
  );
});

test('duplicate URLs are removed (first occurrence wins) before counting', () => {
  const dup = { url: `${APEX}/products/item-0`, priority: 0.1 };
  const out = assembleSitemapEntries([[entry(0), entry(1)], [dup, entry(2)]]);
  assert.equal(out.length, 3);
  assert.equal(out[0].priority, 0.8, 'first occurrence kept');
  assert.deepEqual(out.map((e) => e.url), [
    `${APEX}/products/item-0`,
    `${APEX}/products/item-1`,
    `${APEX}/products/item-2`,
  ]);
});

test('duplicates do not push a valid sitemap over the limit', () => {
  // 50 000 unique URLs, each repeated: the unique count is at the limit, so no error.
  const base = many(50000);
  const out = assembleSitemapEntries([base, base], 50000);
  assert.equal(out.length, 50000);
});

test('empty input yields an empty sitemap without error', () => {
  assert.deepEqual(assembleSitemapEntries([]), []);
  assert.deepEqual(assembleSitemapEntries([[], []]), []);
});

// ---------- sitemap(): end-to-end through the compiled default export ----------

const apiData = new Map();
let failOn = null;

globalThis.fetch = async (input) => {
  const url = String(input);
  for (const [suffix, data] of apiData) {
    if (url.includes(suffix)) {
      if (failOn && url.includes(failOn)) return { ok: false, status: 503, json: async () => ({}) };
      return { ok: true, json: async () => data };
    }
  }
  return { ok: false, status: 404, json: async () => ({}) };
};

const { default: sitemap } = require(path.join(dist, 'app', 'sitemap.js'));

function seedApi({ products = [], categories = [], pairs = [] } = {}) {
  apiData.clear();
  apiData.set('/api/seo/sitemap-products', { products });
  apiData.set('/api/categories', { categories });
  apiData.set('/api/seo/sitemap-city-pages', { pairs });
  failOn = null;
}

test('sitemap() returns static + eligible URLs with no truncation', async () => {
  seedApi({
    products: [{ productSlug: 'abb-contactor' }, { productSlug: '' }],
    categories: [{ name: 'Circuit Breakers', slug: 'circuit-breakers', productCount: 2 }, { name: 'Pumps', productCount: 1 }],
    pairs: [
      { productSlug: 'abb-contactor', citySlug: 'mumbai', cityEligible: true, priceEligible: true, suppliersEligible: true },
      { productSlug: 'never', citySlug: 'delhi', cityEligible: false, priceEligible: true, suppliersEligible: true },
    ],
  });
  const urls = (await sitemap()).map((e) => e.url);
  assert.ok(urls.includes(`${APEX}/products/abb-contactor`));
  assert.ok(urls.includes(`${APEX}/categories/circuit-breakers`));
  assert.ok(urls.includes(`${APEX}/products/abb-contactor/in/mumbai`));
  assert.ok(urls.includes(`${APEX}/products/abb-contactor/price/in/mumbai`));
  assert.ok(urls.includes(`${APEX}/products/abb-contactor/suppliers/in/mumbai`));
  // Ineligible / empty-slug / no-slug entries stay excluded.
  assert.ok(!urls.some((u) => u.includes('never')));
  assert.ok(!urls.some((u) => u.endsWith('/products/')));
  assert.ok(!urls.some((u) => u.includes('pumps')));
  // Each URL appears once.
  assert.equal(new Set(urls).size, urls.length);
});

test('sitemap() with an empty backend still returns the static pages', async () => {
  seedApi();
  const urls = (await sitemap()).map((e) => e.url);
  assert.ok(urls.includes(APEX));
  assert.ok(urls.includes(`${APEX}/products`));
  assert.ok(urls.includes(`${APEX}/categories`));
  assert.equal(new Set(urls).size, urls.length);
});

test('sitemap() fails loudly when a backend source fails (no incomplete sitemap)', async () => {
  seedApi({ products: [{ productSlug: 'abb-contactor' }] });
  failOn = '/api/seo/sitemap-products';
  await assert.rejects(() => sitemap(), /refusing to emit an incomplete sitemap/);
});

test('sitemap() fails loudly when the city-pages source fails', async () => {
  seedApi({ products: [{ productSlug: 'abb-contactor' }] });
  failOn = '/api/seo/sitemap-city-pages';
  await assert.rejects(() => sitemap(), /refusing to emit an incomplete sitemap/);
});
