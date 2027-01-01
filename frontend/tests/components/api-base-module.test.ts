import { describe, it, expect, vi, afterEach } from 'vitest';

/**
 * src/lib/apiBase.ts is the one place browser code gets a backend base.
 * These tests import the REAL module (jsdom = a browser), so the assertions are
 * about the values the app receives, not about a copy of the resolver logic.
 */

const ENV_KEYS = [
  'NEXT_PUBLIC_BACKEND_URL',
  'NEXT_PUBLIC_API_URL',
  'NEXT_PUBLIC_API_BASE_URL',
  'REACT_APP_BACKEND_URL',
  'VITE_API_BASE_URL',
];

function snapshot() {
  return new Map(ENV_KEYS.map((k) => [k, process.env[k]]));
}
function restore(saved: Map<string, string | undefined>) {
  for (const [k, v] of saved) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
}
async function fresh() {
  vi.resetModules();
  return import('@/lib/apiBase');
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('apiBase module', () => {
  it('uses the same-origin proxy in a local browser (no base configured)', async () => {
    const saved = snapshot();
    for (const k of ENV_KEYS) delete process.env[k];
    try {
      const mod = await fresh();
      expect(mod.API_BASE_URL).toBe('');
      expect(mod.API_BASE.source).toBe('same-origin-proxy');
    } finally {
      restore(saved);
    }
  });

  it('exposes an explicit override, with the resolver precedence', async () => {
    const saved = snapshot();
    process.env.NEXT_PUBLIC_API_URL = 'https://api.example.com';
    process.env.NEXT_PUBLIC_BACKEND_URL = 'https://backend.example.com';
    try {
      const mod = await fresh();
      expect(mod.API_BASE_URL).toBe('https://backend.example.com');
      expect(mod.API_BASE.source).toBe('NEXT_PUBLIC_BACKEND_URL');
    } finally {
      restore(saved);
    }
  });

  it('never returns a base that would make a request break', async () => {
    const saved = snapshot();
    for (const k of ENV_KEYS) delete process.env[k];
    try {
      const mod = await fresh();
      // '' or an absolute http(s) origin — never the literal string "undefined".
      expect(mod.API_BASE_URL === '' || /^https?:\/\//.test(mod.API_BASE_URL)).toBe(true);
    } finally {
      restore(saved);
    }
  });

  it('gives Socket.IO an absolute origin even when HTTP uses the proxy', async () => {
    const saved = snapshot();
    for (const k of ENV_KEYS) delete process.env[k];
    try {
      const mod = await fresh();
      expect(/^https?:\/\//.test(mod.SOCKET_BASE_URL)).toBe(true);
      expect(mod.SOCKET_BASE_URL).not.toBe('');
      // A rewrite cannot upgrade a WebSocket, so the socket must not be relative.
      expect(mod.SOCKET_BASE_URL.startsWith('/')).toBe(false);
    } finally {
      restore(saved);
    }
  });
});
