// Cache tag regression (node:test) for the targeted invalidation design.
//
// Runs the REAL compiled lib/cacheTags.ts. Asserts:
//   * tags are built only from valid ObjectIds / canonical slugs,
//   * the allowlist rejects paths, wildcards, prefixes, unknown kinds and
//     extra segments (so no arbitrary path or purge-all can be requested),
//   * a product tag is scoped to exactly one product id,
//   * the secret comparison is exact and does not accept prefixes/extensions.
import test from 'node:test';
import assert from 'node:assert/strict';
import Module from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const here = path.dirname(fileURLToPath(import.meta.url));
const dist = path.join(here, 'dist');
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (request.startsWith('@/')) {
    return originalResolve.call(this, path.join(dist, request.slice(2)), ...rest);
  }
  return originalResolve.call(this, request, ...rest);
};

const require = createRequire(import.meta.url);
const tags = require(path.join(dist, 'lib', 'cacheTags.js'));
const { buildCacheTag, isAllowedCacheTag, constantTimeEquals } = tags;

const OID_A = '6a44cd478b430643bfad1873';
const OID_B = '6a44cd478b430643bfad1874';

test('builds product, category and seller tags from valid ObjectIds', () => {
  assert.equal(buildCacheTag('product', OID_A), `product:${OID_A}`);
  assert.equal(buildCacheTag('category', OID_A), `category:${OID_A}`);
  assert.equal(buildCacheTag('seller', OID_A), `seller:${OID_A}`);
});

test('builds slug tags only from canonical slugs', () => {
  assert.equal(buildCacheTag('productSlug', 'vfd-supplier-india'), 'productSlug:vfd-supplier-india');
  assert.equal(buildCacheTag('sellerSlug', 'acme-pumps'), 'sellerSlug:acme-pumps');
  assert.equal(buildCacheTag('productSlug', '../admin'), null);
  assert.equal(buildCacheTag('productSlug', 'Has Upper'), null);
  assert.equal(buildCacheTag('productSlug', 'a--b'), null);
  assert.equal(buildCacheTag('productSlug', ''), null);
});

test('refuses to build a tag from an invalid id (no wildcard, no path)', () => {
  assert.equal(buildCacheTag('product', '*'), null);
  assert.equal(buildCacheTag('product', '/products'), null);
  assert.equal(buildCacheTag('product', OID_A.slice(0, 23)), null);
  assert.equal(buildCacheTag('product', undefined), null);
});

test('allowlist accepts exactly the valid tag shapes', () => {
  assert.equal(isAllowedCacheTag(`product:${OID_A}`), true);
  assert.equal(isAllowedCacheTag(`category:${OID_A}`), true);
  assert.equal(isAllowedCacheTag(`seller:${OID_A}`), true);
  assert.equal(isAllowedCacheTag('productSlug:vfd-supplier-india'), true);
  assert.equal(isAllowedCacheTag('sellerSlug:acme-pumps'), true);
});

test('allowlist rejects paths, wildcards, purge-all and unknown kinds', () => {
  for (const bad of [
    '/products/x',
    '*',
    '',
    'product',
    'product:',
    'product:*',
    `product:${OID_A}:extra`,
    `products:${OID_A}`,
    `PRODUCT:${OID_A}`,
    `product:${OID_A}/../../x`,
    'productSlug:../admin',
    'anything',
    null,
    42,
  ]) {
    assert.equal(isAllowedCacheTag(bad), false, `must reject ${JSON.stringify(bad)}`);
  }
});

test('a product tag is scoped to one product id, never another', () => {
  const tagA = buildCacheTag('product', OID_A);
  assert.notEqual(tagA, buildCacheTag('product', OID_B));
  assert.equal(tagA.includes(OID_B), false);
});

test('constant-time equality is exact: no prefix, extension or case-folding match', () => {
  const secret = 'test-value-not-a-real-secret';
  assert.equal(constantTimeEquals(secret, secret), true);
  assert.equal(constantTimeEquals(secret.slice(0, -1), secret), false);
  assert.equal(constantTimeEquals(secret + 'x', secret), false);
  assert.equal(constantTimeEquals('', secret), false);
  assert.equal(constantTimeEquals(secret.toUpperCase(), secret), false);
});
