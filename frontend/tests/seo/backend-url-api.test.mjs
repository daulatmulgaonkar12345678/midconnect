// One backend origin for every consumer (node:test).
//
// WHY THIS EXISTS (2026-12-30)
// ----------------------------
// src/lib/api.ts carried its own resolver (getApiUrl) with a different env
// priority (NEXT_PUBLIC_API_URL > NEXT_PUBLIC_API_BASE_URL >
// NEXT_PUBLIC_BACKEND_URL), its own per-hostname fallbacks, and no loopback
// rejection — while next.config.ts and src/app/sitemap.ts resolved through
// src/lib/backendUrl.ts. Two resolvers meant the site could rewrite /api/* to
// one backend while the browser called another, and a production build could
// hand the browser a base the rest of the app never used.
//
// Every test below runs the REAL compiled resolver from tests/seo/dist (the
// same module api.ts now imports), never a copy of its logic. The last block
// pins the callers to that module so a second resolver cannot come back.
import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const here = path.dirname(fileURLToPath(import.meta.url));
const dist = path.join(here, 'dist');
const require = createRequire(import.meta.url);

const {
  resolveApiBaseUrl,
  resolveBackendUrlForEnv,
  isDeployedEnvironment,
  isLoopbackHost,
  BACKEND_URL_ENV_VARS,
  PRODUCTION_BACKEND_URL,
  DEVELOPMENT_BACKEND_URL,
} = require(path.join(dist, 'lib', 'backendUrl.js'));

const APEX = 'udyogconnect.in';
const read = (relative) => readFileSync(path.join(here, '..', '..', relative), 'utf8');

const productionEnv = (extra = {}) => ({ VERCEL_ENV: 'production', NODE_ENV: 'production', ...extra });
const previewEnv = (extra = {}) => ({ VERCEL_ENV: 'preview', NODE_ENV: 'production', ...extra });
const localEnv = (extra = {}) => ({ NODE_ENV: 'development', ...extra });

// ---------------------------------------------------------------- server side
// `hostname: null` is what api.ts passes when `typeof window === 'undefined'`.

test('server-side rendering and static generation always get an ABSOLUTE origin', () => {
  // A relative URL cannot be fetched in Node: this was the defect behind
  // "API URL not configured" / CONFIG_ERROR during `next build`.
  for (const env of [productionEnv(), previewEnv(), localEnv(), {}, { VERCEL_ENV: 'development', NODE_ENV: 'development' }]) {
    const resolved = resolveApiBaseUrl(env, null);
    assert.match(resolved.url, /^https?:\/\//, `server base must be absolute for ${JSON.stringify(env)}`);
    assert.notEqual(resolved.url, '');
  }
});

test('a production build resolves the deployed backend, never localhost', () => {
  const resolved = resolveApiBaseUrl({ NODE_ENV: 'production' }, null);
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL);
  assert.equal(resolved.source, 'fallback');
  assert.notEqual(resolved.url, DEVELOPMENT_BACKEND_URL);
});

test('a local server run resolves the local backend', () => {
  const resolved = resolveApiBaseUrl(localEnv(), null);
  assert.equal(resolved.url, DEVELOPMENT_BACKEND_URL);
  assert.equal(resolved.source, 'fallback');
});

// ------------------------------------------------------------------- browser
// `hostname` is what api.ts passes from window.location.hostname.

test('local development keeps the Next.js proxy: a loopback backend becomes a same-origin request', () => {
  for (const hostname of ['localhost', '127.0.0.1', '192.168.1.20']) {
    const browser = resolveApiBaseUrl(localEnv(), hostname);
    assert.equal(browser.url, '', `a browser must never be handed an absolute loopback base (${hostname})`);
    assert.equal(browser.source, 'same-origin-proxy');
  }
  // '' is only safe because the rewrite forwards it to that very same host.
  assert.equal(resolveBackendUrlForEnv(localEnv()).url, DEVELOPMENT_BACKEND_URL);
});

test('a deployed browser resolves the backend directly, never localhost and never empty', () => {
  const resolved = resolveApiBaseUrl(productionEnv(), APEX);
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL);
  assert.notEqual(resolved.url, '');
  assert.notEqual(resolved.source, 'same-origin-proxy');
});

test('a deployed browser ignores a configured loopback value instead of using it', () => {
  const resolved = resolveApiBaseUrl(
    productionEnv({ NEXT_PUBLIC_BACKEND_URL: 'http://localhost:8001' }),
    APEX
  );
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL, 'a production page must never call localhost');
  assert.deepEqual(resolved.rejected.map((r) => r.name), ['NEXT_PUBLIC_BACKEND_URL']);
});

test('preview: the browser and the server agree on one backend', () => {
  const browser = resolveApiBaseUrl(previewEnv(), 'midconnect-git-branch.vercel.app');
  const server = resolveApiBaseUrl(previewEnv(), null);
  assert.equal(browser.url, server.url, 'a preview must not call a different backend than it renders from');
  assert.equal(browser.url, PRODUCTION_BACKEND_URL);
});

test('explicit overrides win, in one order shared by the browser and the server', () => {
  assert.deepEqual([...BACKEND_URL_ENV_VARS], [
    'NEXT_PUBLIC_BACKEND_URL',
    'NEXT_PUBLIC_API_URL',
    'NEXT_PUBLIC_API_BASE_URL',
    'REACT_APP_BACKEND_URL',
    'VITE_API_BASE_URL',
  ]);

  const values = {
    NEXT_PUBLIC_BACKEND_URL: 'https://first.example.com',
    NEXT_PUBLIC_API_URL: 'https://second.example.com',
    NEXT_PUBLIC_API_BASE_URL: 'https://third.example.com',
    REACT_APP_BACKEND_URL: 'https://fourth.example.com',
    VITE_API_BASE_URL: 'https://fifth.example.com',
  };
  for (let i = 0; i < BACKEND_URL_ENV_VARS.length; i += 1) {
    const env = productionEnv();
    for (const name of BACKEND_URL_ENV_VARS.slice(i)) env[name] = values[name];
    for (const hostname of [null, APEX]) {
      const resolved = resolveApiBaseUrl(env, hostname);
      assert.equal(resolved.url, values[BACKEND_URL_ENV_VARS[i]], `${BACKEND_URL_ENV_VARS[i]} must win`);
      assert.equal(resolved.source, BACKEND_URL_ENV_VARS[i]);
    }
  }
});

test('the legacy NEXT_PUBLIC_API_BASE_URL alias still works, ranked below NEXT_PUBLIC_API_URL', () => {
  assert.equal(
    resolveApiBaseUrl(productionEnv({ NEXT_PUBLIC_API_BASE_URL: 'https://legacy-base.example.com' }), APEX).url,
    'https://legacy-base.example.com',
    'a deployment that sets only the legacy name keeps working'
  );
  assert.equal(
    resolveApiBaseUrl(
      productionEnv({
        NEXT_PUBLIC_API_BASE_URL: 'https://legacy-base.example.com',
        NEXT_PUBLIC_API_URL: 'https://api.example.com',
      }),
      APEX
    ).url,
    'https://api.example.com',
    'but it can never outrank the real setting'
  );
});

test('browser and server agree whenever the host is not loopback', () => {
  const envs = [
    productionEnv(),
    previewEnv(),
    productionEnv({ NEXT_PUBLIC_API_URL: 'https://api.example.com' }),
    productionEnv({ NEXT_PUBLIC_BACKEND_URL: 'http://localhost:8001' }),
    productionEnv({ NEXT_PUBLIC_BACKEND_URL: 'not-a-url' }),
    { VERCEL_ENV: 'preview' },
  ];
  for (const env of envs) {
    const server = resolveApiBaseUrl(env, null);
    const browser = resolveApiBaseUrl(env, APEX);
    assert.equal(browser.url, server.url, `one backend per environment: ${JSON.stringify(env)}`);
    assert.equal(browser.source, server.source);
  }
});

test('a browser cannot read server-only names, and still never lands on localhost', () => {
  // In the browser bundle only NEXT_PUBLIC_* and NODE_ENV are inlined, so a
  // deployment configured with a server-only legacy name resolves the deployed
  // backend here instead of nothing.
  const browserVisible = { NODE_ENV: 'production' };
  assert.equal(resolveApiBaseUrl(browserVisible, APEX).url, PRODUCTION_BACKEND_URL);
});

test('a malformed or loopback value is reported by NAME, never echoed', () => {
  const resolved = resolveApiBaseUrl(
    productionEnv({ NEXT_PUBLIC_API_URL: 'https://user:secret@backend.example' }),
    APEX
  );
  assert.equal(resolved.url, PRODUCTION_BACKEND_URL);
  assert.deepEqual(resolved.rejected.map((r) => r.name), ['NEXT_PUBLIC_API_URL']);
  assert.doesNotMatch(JSON.stringify(resolved.rejected), /secret/);
});

test('isLoopbackHost recognises exactly the local hosts', () => {
  for (const host of ['localhost', 'LOCALHOST', '127.0.0.1', '0.0.0.0', '[::1]', 'localhost:8001', ' 127.0.0.1 ']) {
    assert.equal(isLoopbackHost(host), true, `${host} is loopback`);
  }
  for (const host of ['udyogconnect.in', 'midconnect-git-x.vercel.app', '192.168.1.20', '', null, undefined, 'localhost.example.com']) {
    assert.equal(isLoopbackHost(host), false, `${String(host)} is not loopback`);
  }
});

// ------------------------------------------------------------- source pins
// The resolver above is only the single source of truth if the consumers use it.

test('src/lib/api.ts has exactly one resolver: no second env chain, no hostname guessing', () => {
  const api = read('src/lib/api.ts');

  assert.match(api, /import \{ resolveApiBaseUrl \} from '\.\/backendUrl'/, 'api.ts must import the shared resolver');
  assert.match(api, /resolveApiBaseUrl\(\s*API_ENV/, 'api.ts must call it with the explicit env names');
  assert.match(api, /typeof window === 'undefined' \? null : window\.location\.hostname/,
    'the browser passes its hostname; the server says "no location"');

  // The removed resolver, by declaration rather than by mention: the header
  // above legitimately names it while explaining what was removed.
  assert.doesNotMatch(api, /function getApiUrl|const getApiUrl|=\s*getApiUrl\(/, 'the second resolver must not come back');

  // Hard-coded hosts, as string literals (prose cannot contain the quotes).
  assert.doesNotMatch(api, /['"`]https?:\/\/(?:localhost|127\.0\.0\.1|midconnect\.onrender\.com)/,
    'no hostname guessing and no hard-coded backend in the API client');
  assert.doesNotMatch(api, /hostname\s*(?:===|!==|\.includes)/, 'no per-hostname fallback branches');
  assert.doesNotMatch(api, /process\.env\.[A-Z_]+\s*\|\|/, 'no ad-hoc priority chain');

  // Only the names handed to the shared resolver may be read at all: env
  // reading is confined to the one API_ENV object.
  const envBlock = api.match(/const API_ENV = \{([\s\S]*?)\};/);
  assert.ok(envBlock, 'the API client must build its env object in one place');
  const names = [...envBlock[1].matchAll(/^\s*([A-Z_]+):/gm)].map((m) => m[1]).sort();
  assert.deepEqual(names, [
    'NEXT_PUBLIC_API_BASE_URL',
    'NEXT_PUBLIC_API_URL',
    'NEXT_PUBLIC_BACKEND_URL',
    'NODE_ENV',
    'REACT_APP_BACKEND_URL',
    'VERCEL_ENV',
    'VITE_API_BASE_URL',
  ], 'the API client reads only the shared resolver inputs');
  assert.equal(
    // (?![A-Z_*]) : the header's `process.env.NEXT_PUBLIC_*` prose is not a read.
    [...api.matchAll(/process\.env\.([A-Z_]+)(?![A-Z_*])/g)].length,
    names.length,
    'no environment variable is read outside API_ENV'
  );
});

test('the CONFIG_ERROR guard fires only where a relative URL is impossible', () => {
  const api = read('src/lib/api.ts');
  assert.match(
    api,
    /if \(!API_URL && typeof window === 'undefined'\) \{\s*throw new ApiError\('API URL not configured', 500, 'CONFIG_ERROR'\);/,
    'the browser legitimately uses "" for the same-origin proxy; the server must still fail loudly'
  );
});

test('server-side SEO fetchers resolve through the shared resolver, never an empty base', () => {
  for (const file of ['src/lib/productSeoServer.ts', 'src/lib/cityPageRenderer.tsx']) {
    const source = read(file);
    assert.match(
      source,
      /const (?:API|API_URL)\s*=\s*resolveBackendUrlForEnv\(process\.env\)\.url;/,
      `${file} must resolve an absolute origin through the shared server resolver`
    );
    assert.doesNotMatch(source, /process\.env\.REACT_APP_BACKEND_URL/, `${file} must not keep its own priority chain`);
  }
});
