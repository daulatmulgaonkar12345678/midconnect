import { describe, it, expect, vi, afterEach } from 'vitest';

/**
 * The API client must prefix requests with the base resolved by
 * src/lib/backendUrl.ts — the same module next.config.ts rewrites /api/* with.
 *
 * These tests run the REAL client: fetch is stubbed, so the assertion is about
 * the URL the client actually builds, not about a copy of its logic.
 */

const PUBLIC_ENV_KEYS = [
  'NEXT_PUBLIC_BACKEND_URL',
  'NEXT_PUBLIC_API_URL',
  'NEXT_PUBLIC_API_BASE_URL',
  'REACT_APP_BACKEND_URL',
  'VITE_API_BASE_URL',
];

function savedEnv() {
  return new Map(PUBLIC_ENV_KEYS.map((key) => [key, process.env[key]]));
}

function restoreEnv(saved: Map<string, string | undefined>) {
  for (const [key, value] of saved) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
}

/** Import a fresh copy of the client so module-level resolution re-runs. */
async function freshClient() {
  vi.resetModules();
  return import('@/lib/api');
}

function stubJson(payload: unknown) {
  const calls: string[] = [];
  const fetchStub = vi.fn(async (input: RequestInfo | URL) => {
    calls.push(String(input));
    return {
      ok: true,
      status: 200,
      json: async () => payload,
      text: async () => JSON.stringify(payload),
    } as unknown as Response;
  });
  vi.stubGlobal('fetch', fetchStub);
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('API base URL resolution', () => {
  it('local development sends a relative URL so the Next.js /api/* proxy is used', async () => {
    const saved = savedEnv();
    for (const key of PUBLIC_ENV_KEYS) delete process.env[key];
    try {
      const calls = stubJson([]);
      const api = await freshClient();
      await api.getPublicCategoriesList();
      expect(calls).toHaveLength(1);
      expect(calls[0]).toBe('/api/categories');
      expect(calls[0].startsWith('http')).toBe(false);
    } finally {
      restoreEnv(saved);
    }
  });

  it('an explicit override is used verbatim', async () => {
    const saved = savedEnv();
    process.env.NEXT_PUBLIC_API_URL = 'https://api.example.com';
    try {
      const calls = stubJson([]);
      const api = await freshClient();
      await api.getPublicCategoriesList();
      expect(calls[0]).toBe('https://api.example.com/api/categories');
    } finally {
      restoreEnv(saved);
    }
  });

  it('the shared resolver owns precedence: NEXT_PUBLIC_BACKEND_URL beats NEXT_PUBLIC_API_URL', async () => {
    const saved = savedEnv();
    process.env.NEXT_PUBLIC_API_URL = 'https://api.example.com';
    process.env.NEXT_PUBLIC_BACKEND_URL = 'https://backend.example.com';
    try {
      const calls = stubJson([]);
      const api = await freshClient();
      await api.getPublicCategoriesList();
      expect(calls[0]).toBe('https://backend.example.com/api/categories');
    } finally {
      restoreEnv(saved);
    }
  });

  it('a malformed override is rejected instead of producing a broken URL', async () => {
    const saved = savedEnv();
    process.env.NEXT_PUBLIC_API_URL = 'not-a-url';
    try {
      const calls = stubJson([]);
      const api = await freshClient();
      await api.getPublicCategoriesList();
      // Rejected value => the resolver falls through; in this dev/test
      // environment that is the same-origin proxy, never 'not-a-url/api/...'.
      expect(calls[0]).toBe('/api/categories');
    } finally {
      restoreEnv(saved);
    }
  });
});
