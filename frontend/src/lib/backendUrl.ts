// Single origin resolution for server-side calls to the backend API.
//
// WHY THIS EXISTS (2026-12-23)
// ----------------------------
// Two server-side consumers picked the backend host with DIFFERENT env-var
// priority orders and different fallbacks:
//
//   app/sitemap.ts   -> REACT_APP_BACKEND_URL || NEXT_PUBLIC_API_URL
//                       || NEXT_PUBLIC_BACKEND_URL || production backend
//   next.config.ts   -> NEXT_PUBLIC_BACKEND_URL || VITE_API_BASE_URL
//                       || 'http://localhost:8001'
//
// So the /api/* rewrite could proxy to one host while sitemap generation read
// another. If the two disagree the sitemap is built from a backend the site
// never reads: a category response that looks correct in a browser can be
// stale or empty exactly where the sitemap is produced.
//
// Both consumers now resolve the SAME host through this module:
//
//   NEXT_PUBLIC_BACKEND_URL -> NEXT_PUBLIC_API_URL -> REACT_APP_BACKEND_URL
//
// The fallback is no longer chosen per consumer. resolveBackendUrlForEnv()
// derives BOTH the fallback and the loopback policy from one production check,
// so the sitemap and the rewrite cannot disagree even with no variables set:
//
//   production  -> https://midconnect.onrender.com   (loopback values rejected)
//   development -> http://localhost:8001             (loopback is the point)
//
// Callers should use resolveBackendUrlForEnv(process.env) rather than choosing
// a fallback themselves. resolveBackendUrl() stays exported for tests that
// need to exercise one specific fallback.
//
// This module decides WHICH HOST. It never decides product or seller
// visibility. It reads only the NAMES above; no secret value is ever logged.

/** The deployed production backend. */
export const PRODUCTION_BACKEND_URL = 'https://midconnect.onrender.com';

/** The local backend used outside a production build. */
export const DEVELOPMENT_BACKEND_URL = 'http://localhost:8001';

/**
 * Variables consulted, in precedence order. `VITE_API_BASE_URL` is kept only
 * for compatibility with the previous rewrite config; it is read after the
 * three names above so a legacy value can never outrank the real setting.
 */
export const BACKEND_URL_ENV_VARS = [
  'NEXT_PUBLIC_BACKEND_URL',
  'NEXT_PUBLIC_API_URL',
  'REACT_APP_BACKEND_URL',
  'VITE_API_BASE_URL',
] as const;

export type BackendUrlSource = (typeof BACKEND_URL_ENV_VARS)[number] | 'fallback';

export type EnvLike = Record<string, string | undefined>;

export interface ResolvedBackendUrl {
  /** Absolute origin (no trailing slash), always usable as a fetch base. */
  url: string;
  /** Which variable supplied it, or 'fallback'. Names only — never a value. */
  source: BackendUrlSource;
  /** Configured names that were rejected, with the reason. Names only. */
  rejected: { name: string; reason: string }[];
}

const LOOPBACK_RE = /^(localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0)$/i;

/** True for a production build (Vercel Production or a local `next build`). */
export function isProductionBuild(env: EnvLike): boolean {
  if (env.VERCEL_ENV) return env.VERCEL_ENV === 'production';
  return env.NODE_ENV === 'production';
}

/**
 * Normalize a configured value into an absolute http(s) origin, or null when
 * it cannot be used safely.
 *
 * Rejected: empty values, non-absolute strings, non-http(s) schemes, a path
 * component other than '/', and anything carrying credentials, a query or a
 * fragment. A base URL is an origin; a path or a token in it would silently
 * corrupt every request built from it.
 */
export function normalizeBackendUrl(raw: string | undefined): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().replace(/[/]+$/, '');
  if (!trimmed) return null;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return null;
  if (parsed.username || parsed.password) return null;
  if (parsed.search || parsed.hash) return null;
  if (parsed.pathname !== '/') return null;
  return parsed.origin;
}

/**
 * Resolve the backend base URL for server-side fetches.
 *
 * @param env
 *   an environment object. Only the variable NAMES above are read; values are
 *   never returned to the caller except as the single resolved origin.
 * @param fallback
 *   origin used when nothing usable is configured.
 * @param options.rejectLoopback
 *   When true (production), a configured localhost/127.0.0.1 value is IGNORED
 *   rather than used, and a loopback fallback throws. A production sitemap
 *   must never be built from a developer machine, and a localhost fallback
 *   must never win by accident.
 */
export function resolveBackendUrl(
  env: EnvLike,
  fallback: string = PRODUCTION_BACKEND_URL,
  options: { rejectLoopback?: boolean } = {}
): ResolvedBackendUrl {
  const rejected: { name: string; reason: string }[] = [];

  for (const name of BACKEND_URL_ENV_VARS) {
    const raw = env[name];
    if (raw === undefined || raw.trim() === '') continue;
    const normalized = normalizeBackendUrl(raw);
    if (!normalized) {
      rejected.push({ name, reason: 'not an absolute http(s) origin' });
      continue;
    }
    if (options.rejectLoopback && LOOPBACK_RE.test(new URL(normalized).hostname)) {
      rejected.push({ name, reason: 'loopback host is not reachable from a production build' });
      continue;
    }
    return { url: normalized, source: name, rejected };
  }

  const fallbackUrl = normalizeBackendUrl(fallback);
  if (!fallbackUrl) {
    throw new Error(
      '[backend-url] no usable backend URL: no environment variable is set and the fallback ' +
        `${JSON.stringify(fallback)} is not an absolute http(s) origin`
    );
  }
  if (options.rejectLoopback && LOOPBACK_RE.test(new URL(fallbackUrl).hostname)) {
    throw new Error(
      '[backend-url] refusing the loopback fallback in a production build: set one of ' +
        BACKEND_URL_ENV_VARS.join(', ')
    );
  }
  return { url: fallbackUrl, source: 'fallback', rejected };
}

/**
 * The one way to resolve the backend for a real consumer.
 *
 * Both `src/app/sitemap.ts` and `next.config.ts` call this, so the host the
 * sitemap is generated from and the host `/api/*` is rewritten to are the same
 * host for the same environment — including when NO backend variable is set.
 *
 * The fallback and the loopback policy come from the SAME production check
 * (`isProductionBuild`), which is the only production detection in the app:
 *
 *   Vercel Production, and any build with NODE_ENV=production and no
 *   VERCEL_ENV:  fallback https://midconnect.onrender.com, loopback rejected.
 *
 *   Vercel Preview, local development, and any non-production build:
 *                fallback http://localhost:8001, loopback allowed.
 *
 * Previously the sitemap fell back to the deployed backend while the rewrite
 * fell back to localhost, so a production build missing both variables emitted
 * a sitemap built from the deployed API while its own /api/* proxied to a
 * machine that does not exist.
 */
export function resolveBackendUrlForEnv(env: EnvLike): ResolvedBackendUrl {
  const production = isProductionBuild(env);
  return resolveBackendUrl(
    env,
    production ? PRODUCTION_BACKEND_URL : DEVELOPMENT_BACKEND_URL,
    { rejectLoopback: production }
  );
}
