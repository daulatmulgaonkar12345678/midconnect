// City + intent internal-link regression (node:test).
//
// Drives the REAL compiled renderer helpers with a stubbed fetch, and asserts
// the two behaviours that produced live 404s:
//
//   1. fetchCityData treats ONLY a genuine 404 as "this page does not exist".
//      A 5xx / network failure / malformed body raises CityDataUnavailableError,
//      because answering "not found" there tells search engines a healthy page
//      was deleted.
//   2. buildRelatedSearchLinks emits nothing when the backend reports no
//      seller-backed pairs. The old generated fallback invented 8 cities x
//      (1 + 3 intents) of links, every one of which 404s.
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
const { fetchCityData, CityDataUnavailableError } = require(
  path.join(dist, 'lib', 'cityPageRenderer.js'),
);
const { buildRelatedSearchLinks } = require(
  path.join(dist, 'lib', 'productSeoContent.js'),
);

function stubFetch(impl) {
  const original = globalThis.fetch;
  globalThis.fetch = impl;
  return () => {
    globalThis.fetch = original;
  };
}

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

// ---------------------------------------------------------------- fetchCityData
test('a 404 returns null: the combination genuinely has no supply', async () => {
  const restore = stubFetch(async () => jsonResponse({ detail: 'No sellers' }, 404));
  try {
    assert.equal(await fetchCityData('led-bulbs', 'chennai'), null);
  } finally {
    restore();
  }
});

test('a 200 returns the parsed payload', async () => {
  const payload = { product: { name: 'LED Bulbs' }, sellers: [{ listingId: 'a' }] };
  const restore = stubFetch(async () => jsonResponse(payload));
  try {
    assert.deepEqual(await fetchCityData('led-bulbs', 'pune'), payload);
  } finally {
    restore();
  }
});

test('a 500 raises CityDataUnavailableError, never null', async () => {
  const restore = stubFetch(async () => jsonResponse({}, 500));
  try {
    await assert.rejects(
      () => fetchCityData('led-bulbs', 'pune'),
      (error) => {
        assert.ok(error instanceof CityDataUnavailableError, 'must be the typed error');
        assert.equal(error.status, 500);
        return true;
      },
    );
  } finally {
    restore();
  }
});

test('a 503 raises CityDataUnavailableError, never null', async () => {
  const restore = stubFetch(async () => jsonResponse({}, 503));
  try {
    await assert.rejects(() => fetchCityData('led-bulbs', 'pune'), CityDataUnavailableError);
  } finally {
    restore();
  }
});

test('a network failure raises CityDataUnavailableError, never null', async () => {
  const restore = stubFetch(async () => {
    throw new TypeError('fetch failed');
  });
  try {
    await assert.rejects(
      () => fetchCityData('led-bulbs', 'pune'),
      (error) => {
        assert.ok(error instanceof CityDataUnavailableError);
        assert.equal(error.status, null, 'no HTTP status was received');
        return true;
      },
    );
  } finally {
    restore();
  }
});

test('an unparseable body raises CityDataUnavailableError, never null', async () => {
  const restore = stubFetch(async () => ({
    ok: true,
    status: 200,
    json: async () => {
      throw new SyntaxError('Unexpected token <');
    },
  }));
  try {
    await assert.rejects(() => fetchCityData('led-bulbs', 'pune'), CityDataUnavailableError);
  } finally {
    restore();
  }
});

test('the requested intent is forwarded as a query parameter', async () => {
  let seen = null;
  const restore = stubFetch(async (url) => {
    seen = String(url);
    return jsonResponse({});
  });
  try {
    await fetchCityData('led-bulbs', 'pune', 'suppliers');
    assert.match(seen, /\/api\/products\/led-bulbs\/city\/pune\?intent=suppliers$/);
  } finally {
    restore();
  }
});

// ------------------------------------------------------ buildRelatedSearchLinks
test('no backend pairs means no related links at all', () => {
  const links = buildRelatedSearchLinks(
    { cityPages: [], intentCityPages: [] },
    'LED Bulbs',
    'led-bulbs',
    (url) => url,
  );
  assert.deepEqual(links, [], 'must not fabricate city links');
});

test('the removed fallback cannot reappear for a product with no links', () => {
  const links = buildRelatedSearchLinks({}, 'LED Bulbs', 'led-bulbs', (url) => url);
  const hrefs = links.map((l) => l.href);
  for (const city of ['mumbai', 'delhi', 'pune', 'bangalore', 'hyderabad']) {
    assert.ok(
      !hrefs.includes(`/products/led-bulbs/in/${city}`),
      `fabricated city link returned: ${city}`,
    );
  }
  assert.deepEqual(links, []);
});

test('backend-provided intent+city links are kept verbatim', () => {
  const links = buildRelatedSearchLinks(
    {
      cityPages: [],
      intentCityPages: [
        { name: 'LED Bulbs in Pune', intent: 'city', url: 'https://udyogconnect.in/products/led-bulbs/in/pune' },
        { name: 'LED Bulbs Price in Pune', intent: 'price', url: 'https://udyogconnect.in/products/led-bulbs/price/in/pune' },
      ],
    },
    'LED Bulbs',
    'led-bulbs',
    (url) => url.replace('https://udyogconnect.in', ''),
  );
  assert.equal(links.length, 2);
  assert.equal(links[0].href, '/products/led-bulbs/in/pune');
  assert.equal(links[1].href, '/products/led-bulbs/price/in/pune');
});

test('at most 15 related links are rendered', () => {
  const many = Array.from({ length: 40 }, (_, i) => ({
    name: `Link ${i}`,
    intent: 'price',
    url: `https://udyogconnect.in/products/led-bulbs/price/in/city-${i}`,
  }));
  const links = buildRelatedSearchLinks(
    { cityPages: [], intentCityPages: many }, 'LED Bulbs', 'led-bulbs', (url) => url,
  );
  assert.equal(links.length, 15);
});
