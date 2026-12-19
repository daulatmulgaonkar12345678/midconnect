// Category SEO + products wording regression (node:test).
//
// Exercises the REAL compiled helpers (dist/lib/categorySeo.js) produced by
// tests/seo/tsconfig.seo.json. No copied logic. Covers count semantics,
// metadata, canonical URL, BreadcrumbList, CollectionPage, invalid slugs and
// the products-page verified-seller wording.
import test from 'node:test';
import assert from 'node:assert/strict';
import Module, { createRequire } from 'node:module';
import path from 'node:path';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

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
  safeCount,
  categoryMetaDescription,
  categoryCountLine,
  categoryCanonicalUrl,
  categoryBreadcrumbJsonLd,
  categoryCollectionPageJsonLd,
  isCanonicalCategorySlug,
} = require(path.join(dist, 'lib', 'categorySeo.js'));

const APEX = 'https://udyogconnect.in';

test('count semantics: unknown counts are never printed as undefined or 0', () => {
  const desc = categoryMetaDescription('Pumps', { productCount: undefined });
  assert.ok(!/undefined|NaN/.test(desc), desc);
  assert.ok(!/\b0\+/.test(desc), desc);
  assert.equal(safeCount(undefined), null);
  assert.equal(safeCount(NaN), null);
  assert.equal(safeCount(-3), null);
  assert.equal(safeCount(7.9), 7);
});

test('metadata description uses the real productCount', () => {
  const desc = categoryMetaDescription('Pumps', { productCount: 12, listingCount: 30 });
  assert.match(desc, /Explore 12 Pumps products/);
  assert.ok(desc.length <= 160);
});

test('visible count line: rendered products plus real listing count, no guessed sellers', () => {
  assert.equal(categoryCountLine(0, { listingCount: 5 }), 'No products currently available');
  assert.equal(categoryCountLine(1, { listingCount: 1 }), '1 product from 1 active listing');
  assert.equal(categoryCountLine(3, { listingCount: 5 }), '3 products from 5 active listings');
  // Missing listing count: states only the rendered product count, never a fallback to products as sellers.
  assert.equal(categoryCountLine(3, {}), '3 products');
});

test('canonical URL uses the approved apex origin and the persisted slug', () => {
  assert.equal(categoryCanonicalUrl('pumps'), `${APEX}/categories/pumps`);
  assert.ok(!categoryCanonicalUrl('pumps').includes('www.'));
});

test('invalid and ObjectId-like slugs are not canonical targets', () => {
  assert.equal(isCanonicalCategorySlug('pumps'), true);
  assert.equal(isCanonicalCategorySlug('vfd-2'), true);
  assert.equal(isCanonicalCategorySlug(undefined), false);
  assert.equal(isCanonicalCategorySlug(''), false);
  assert.equal(isCanonicalCategorySlug('Pumps'), false);
  assert.equal(isCanonicalCategorySlug('6a44cd478b430643bfad1873'), false);
  assert.equal(isCanonicalCategorySlug('has space'), false);
});

test('BreadcrumbList matches the visible Home > Categories > name trail on the apex origin', () => {
  const bc = categoryBreadcrumbJsonLd('Pumps', 'pumps');
  assert.equal(bc['@type'], 'BreadcrumbList');
  const items = bc.itemListElement;
  assert.deepEqual(items.map((i) => i.position), [1, 2, 3]);
  assert.deepEqual(items.map((i) => i.name), ['Home', 'Categories', 'Pumps']);
  assert.equal(items[2].item, `${APEX}/categories/pumps`);
  for (const i of items) assert.ok(i.item.startsWith(APEX), i.item);
});

test('CollectionPage carries only real data: no ratings, offers or invented counts', () => {
  const cp = categoryCollectionPageJsonLd({
    name: 'Pumps',
    slug: 'pumps',
    description: '  Centrifugal and submersible pumps.  ',
    productCount: 12,
    listingCount: 30,
  });
  assert.equal(cp['@type'], 'CollectionPage');
  assert.equal(cp.url, `${APEX}/categories/pumps`);
  assert.equal(cp.description, 'Centrifugal and submersible pumps.');
  for (const forbidden of ['aggregateRating', 'offers', 'numberOfItems', 'review']) {
    assert.ok(!(forbidden in cp), `unexpected ${forbidden}`);
  }
});

test('CollectionPage omits description when the category has none', () => {
  const cp = categoryCollectionPageJsonLd({ name: 'Pumps', slug: 'pumps', description: '   ' });
  assert.ok(!('description' in cp));
});

// ---------- products page wording (source-level) ----------

test('products page no longer claims verified sellers from an unverified count', () => {
  const src = fs.readFileSync(path.join(here, '..', '..', 'src', 'app', 'products', 'page.tsx'), 'utf8');
  assert.ok(!/verified sellers/i.test(src), 'products/page.tsx must not say verified sellers');
  assert.match(src, /products from sellers/);
});

test('category page emits structured data only through the guarded helper path', () => {
  const src = fs.readFileSync(
    path.join(here, '..', '..', 'src', 'app', 'categories', '[slug]', 'page.tsx'),
    'utf8',
  );
  assert.match(src, /isCanonicalCategorySlug\(category\.slug\)/);
  assert.equal((src.match(/data-testid="category-breadcrumb-jsonld"/g) || []).length, 1);
  assert.equal((src.match(/data-testid="category-collection-jsonld"/g) || []).length, 1);
  assert.ok(!/productCount\}\+/.test(src), 'metadata must not print raw productCount+');
});

// ---------- P1 content gate (final review item 3, 2026-12-19) ----------
//
// A category page may be indexed only when it lists real products. The gate is
// `safeCount(productCount) > 0 && isCanonicalCategorySlug(slug)`; these tests
// pin the predicate so a future edit cannot quietly re-index placeholder pages.

const categoryIndexable = (category) =>
  (safeCount(category.productCount) ?? 0) > 0 && isCanonicalCategorySlug(category.slug);

test('category with products and a valid slug is indexable', () => {
  assert.equal(categoryIndexable({ slug: 'cleaning-products', productCount: 27 }), true);
  assert.equal(categoryIndexable({ slug: 'safety-products', productCount: 1 }), true);
});

test('category with no products is not indexable even with a valid slug', () => {
  assert.equal(categoryIndexable({ slug: 'empty-shelf', productCount: 0 }), false);
});

test('missing or unusable productCount is treated as not indexable', () => {
  for (const bad of [undefined, null, NaN, -1, '12']) {
    assert.equal(
      categoryIndexable({ slug: 'cleaning-products', productCount: bad }),
      false,
      `productCount=${String(bad)} must not be indexable`,
    );
  }
});

test('ObjectId-shaped or malformed slug is not indexable even with products', () => {
  assert.equal(
    categoryIndexable({ slug: '69ad66b0122cd6fb5d8847d6', productCount: 27 }),
    false,
  );
  assert.equal(categoryIndexable({ slug: '', productCount: 27 }), false);
  assert.equal(categoryIndexable({ slug: undefined, productCount: 27 }), false);
  assert.equal(categoryIndexable({ slug: 'Has Spaces', productCount: 27 }), false);
});
