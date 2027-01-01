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
// 2026-12-30: src/lib/api.ts joined these consumers. It carried a SECOND
// resolver (getApiUrl) with its own priority order, its own per-hostname
// fallbacks and no loopback rejection, so the browser could call a different
// backend than the rewrite and the sitemap used, and a production build could
// hand it a localhost base. The API client now resolves through
// resolveApiBaseUrl() below, which differs from resolveBackendUrlForEnv() in
// exactly one respect: in a browser, "the local backend" is expressed as a
// same-origin '/api/*' proxy instead of an absolute loopback origin.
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
  // Legacy alias the API client accepted before it joined this resolver. Kept
  // so a deployment that sets only this name keeps working; ranked below both
  // NEXT_PUBLIC_API_* names so it can never outrank the real setting.
  'NEXT_PUBLIC_API_BASE_URL',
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
 * True when this process is a DEPLOYED environment: a Vercel deployment
 * (Production or Preview) or any production build. Only a local run -
 * `next dev`, `vercel dev`, a test process - is not deployed.
 *
 * Why Preview counts: a Vercel Preview runs in the cloud, where a loopback
 * backend is unreachable. Preview used to fall back to http://localhost:8001,
 * so a preview deployment with no backend variable served a site whose /api/*
 * rewrite and sitemap both targeted a machine that does not exist. Preview now
 * falls back to the deployed backend, the same host Production uses, while an
 * explicit variable (Preview-scoped in Vercel) still wins - that is how a
 * preview is pointed at a staging API if one is wanted.
 */
export function isDeployedEnvironment(env: EnvLike): boolean {
  if (env.VERCEL_ENV === 'production' || env.VERCEL_ENV === 'preview') return true;
  return isProductionBuild(env);
}

/**
 * True for a host that only exists on the machine running it. Accepts a bare
 * hostname (window.location.hostname) or a host:port pair.
 */
export function isLoopbackHost(hostname: string | null | undefined): boolean {
  if (typeof hostname !== 'string') return false;
  const trimmed = hostname.trim().toLowerCase();
  if (!trimmed) return false;
  // Strip an optional port so 'localhost:8001' works as well as 'localhost'.
  const withoutPort = trimmed.replace(/:\d+$/, '');
  return LOOPBACK_RE.test(withoutPort);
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
 * The one way to resolve the backend for server-side consumers.
 *
 * `src/app/sitemap.ts`, `next.config.ts`, `src/lib/productSeoServer.ts` and
 * `src/lib/cityPageRenderer.tsx` all call this, so the host the sitemap is
 * generated from, the host `/api/*` is rewritten to and the host server-side
 * rendering fetches from are the same host for the same environment -
 * including when NO backend variable is set.
 *
 * The fallback and the loopback policy come from the SAME deployed check
 * (`isDeployedEnvironment`), which is the only deployment detection in the app:
 *
 *   Vercel Production, Vercel Preview, and any build with NODE_ENV=production
 *   and no VERCEL_ENV:  fallback https://midconnect.onrender.com, loopback
 *                       rejected.
 *
 *   Local development and any non-production local run:
 *                       fallback http://localhost:8001, loopback allowed.
 *
 * Previously the sitemap fell back to the deployed backend while the rewrite
 * fell back to localhost, so a production build missing both variables emitted
 * a sitemap built from the deployed API while its own /api/* proxied to a
 * machine that does not exist.
 */
export function resolveBackendUrlForEnv(env: EnvLike): ResolvedBackendUrl {
  const deployed = isDeployedEnvironment(env);
  return resolveBackendUrl(
    env,
    deployed ? PRODUCTION_BACKEND_URL : DEVELOPMENT_BACKEND_URL,
    { rejectLoopback: deployed }
  );
}

export type ApiBaseSource = BackendUrlSource | 'same-origin-proxy';

export interface ResolvedApiBase {
  /**
   * An absolute origin, or '' meaning "this site's own origin". '' is only ever
   * returned for a browser; it tells the API client to request the relative
   * path and let the /api/* rewrite in next.config.ts forward it.
   */
  url: string;
  source: ApiBaseSource;
  rejected: { name: string; reason: string }[];
}

/**
 * The base URL `src/lib/api.ts` prefixes onto every request - the ONE resolver
 * shared by the browser bundle and by server-side rendering / static
 * generation.
 *
 * @param env
 *   environment object. In the browser only NEXT_PUBLIC_* names and NODE_ENV
 *   are actually inlined by Next, so pre-existing server-only names read as
 *   undefined there; that is a property of the platform, not of this module.
 * @param hostname
 *   `window.location.hostname` in the browser, or null on the server (there is
 *   no location there).
 *
 * SERVER (hostname === null) always gets an ABSOLUTE origin: Node has no
 * document to resolve a relative URL against. This is what fixes static
 * generation - the old resolver returned '', so every build-time request threw
 * CONFIG_ERROR / "API URL not configured" and the homepage, product list and
 * category pages were prerendered with empty data.
 *
 * BROWSER gets the same host, except that a loopback backend is expressed as
 * '' - a relative URL, so the request goes to the site's own origin and the
 * /api/* rewrite in next.config.ts forwards it to exactly that loopback host.
 * That keeps local development on its proxy (no CORS, first-party cookies)
 * without this module ever handing a page an absolute http://localhost base.
 *
 * A DEPLOYED environment therefore can never end up on loopback:
 * `resolveBackendUrlForEnv` has already rejected loopback values and refused
 * the loopback fallback there, so this function can only return a real origin
 * (or '' - the site's own public origin - in a browser).
 */
/**
 * The Socket.IO origin - absolute, always.
 *
 * A Next.js rewrite proxies ordinary HTTP; it does not carry a WebSocket
 * upgrade. Handing `io()` the same-origin '' that resolveApiBaseUrl() returns
 * for a local browser would therefore leave the socket long-polling through the
 * rewrite instead of opening a WebSocket. So the socket gets the resolved
 * backend origin itself: http://localhost:8001 during local development (the
 * FastAPI socket server already allows that origin), the deployed backend in
 * Preview and Production (where loopback values are rejected before they can
 * reach here).
 *
 * The endpoint path, e.g. '/api/socket.io/', stays a client concern.
 */
export function resolveSocketBaseUrl(env: EnvLike): string {
  return resolveBackendUrlForEnv(env).url;
}

export function resolveApiBaseUrl(env: EnvLike, hostname: string | null): ResolvedApiBase {
  const resolved = resolveBackendUrlForEnv(env);

  if (hostname === null) {
    return { url: resolved.url, source: resolved.source, rejected: resolved.rejected };
  }

  if (isLoopbackHost(new URL(resolved.url).hostname)) {
    // Reachable from the browser only through the origin it is served from.
    return { url: '', source: 'same-origin-proxy', rejected: resolved.rejected };
  }

  return { url: resolved.url, source: resolved.source, rejected: resolved.rejected };
}
