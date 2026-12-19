// Sitemap lastmod freshness regression (node:test).
//
// Drives the REAL compiled sitemap() default export with a stubbed backend
// fetch and asserts:
//   * static pages never carry today's date (no per-request fabricated lastmod),
//   * a product with a real timestamp keeps that date (YYYY-MM-DD),
//   * a product with no timestamp has NO lastmod (never invented),
//   * a category with no timestamp has NO lastmod,
//   * output is stable across two calls at different wall-clock times.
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
const sitemapModule = require(path.join(dist, 'app', 'sitemap.js'));
const sitemap = sitemapModule.default;

const APEX = 'https://udyogconnect.in';

function mockBackend({ products, categories, cityPairs = [] }) {
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    const u = String(url);
    let body;
    if (u.includes('/api/seo/sitemap-products')) body = { products };
    else if (u.includes('/api/categories')) body = categories;
    else if (u.includes('/api/seo/sitemap-city-pages')) body = { pairs: cityPairs };
    else return new Response('not mocked', { status: 500 });
    return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
  };
  return () => {
    globalThis.fetch = realFetch;
  };
}

const find = (entries, url) => entries.find((e) => e.url === url);

test('static pages carry no lastmod (no fabricated current date)', async () => {
  const restore = mockBackend({ products: [], categories: [] });
  try {
    const entries = await sitemap();
    for (const p of ['', '/products', '/categories', '/about', '/contact', '/pricing', '/privacy', '/terms']) {
      const e = find(entries, `${APEX}${p}`);
      assert.ok(e, `static page ${p || '/'} present`);
      assert.equal(e.lastModified, undefined, `static page ${p || '/'} must omit lastModified`);
    }
  } finally {
    restore();
  }
});

test('product with a real timestamp keeps its date', async () => {
  const restore = mockBackend({
    products: [{ productSlug: 'vfd-test', lastModified: '2026-03-14T09:30:00+00:00' }],
    categories: [],
  });
  try {
    const entries = await sitemap();
    assert.equal(find(entries, `${APEX}/products/vfd-test`).lastModified, '2026-03-14');
  } finally {
    restore();
  }
});

test('product with no timestamp has no lastmod (never invented)', async () => {
  const restore = mockBackend({
    products: [{ productSlug: 'no-stamp', lastModified: null }],
    categories: [],
  });
  try {
    const entries = await sitemap();
    assert.equal(find(entries, `${APEX}/products/no-stamp`).lastModified, undefined);
  } finally {
    restore();
  }
});

test('category without a timestamp has no lastmod', async () => {
  const restore = mockBackend({
    products: [],
    categories: [{ _id: 'c1', name: 'Pumps', slug: 'pumps', productCount: 2 }],
  });
  try {
    const entries = await sitemap();
    assert.equal(find(entries, `${APEX}/categories/pumps`).lastModified, undefined);
  } finally {
    restore();
  }
});

test('output does not change across wall-clock days when source data is unchanged', async () => {
  const data = {
    products: [{ productSlug: 'stable', lastModified: '2026-01-02T00:00:00Z' }],
    categories: [{ _id: 'c1', name: 'Pumps', slug: 'pumps', updatedAt: '2026-01-05T00:00:00Z' }],
  };
  const RealDate = globalThis.Date;
  const shifted = (ms) =>
    class extends RealDate {
      constructor(...args) {
        if (args.length === 0) super(RealDate.now() + ms);
        else super(...args);
      }
      static now() {
        return RealDate.now() + ms;
      }
    };
  let restore = mockBackend(data);
  let first;
  try {
    first = await sitemap();
  } finally {
    restore();
  }
  globalThis.Date = shifted(3 * 24 * 60 * 60 * 1000);
  restore = mockBackend(data);
  try {
    const second = await sitemap();
    assert.deepEqual(second, first);
  } finally {
    restore();
    globalThis.Date = RealDate;
  }
});
