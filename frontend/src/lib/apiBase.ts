/**
 * The browser-side backend base — ONE source of truth for every consumer.
 *
 * WHY THIS FILE EXISTS (2026-12-30)
 * ---------------------------------
 * After PR #9 unified the resolver, 72 hand-written bases were still left in
 * `'use client'` modules under `src/app` and `src/components`:
 *
 *   const API_URL = process.env.NEXT_PUBLIC_API_URL;                       // 24 files
 *   `${process.env.NEXT_PUBLIC_API_URL}/api/...`                           //  4 files
 *   NEXT_PUBLIC_API_URL || REACT_APP_BACKEND_URL || ''                     // 17 files
 *   NEXT_PUBLIC_API_URL || NEXT_PUBLIC_BACKEND_URL || 'https://...'        //  6 files
 *
 * They disagreed with the resolver in three ways: the first two forms become
 * the literal string "undefined/api/..." whenever a deployment sets only
 * NEXT_PUBLIC_BACKEND_URL (the name the resolver ranks FIRST); the last form
 * compiles the production host into every deployment, so a local run read and
 * wrote production data. This module is the single place that reads backend
 * variables for browser code; the resolver in ./backendUrl.ts still decides
 * the value, exactly as it does for next.config.ts and the sitemap.
 *
 * This module does NOT wrap requests. Consumers keep their own fetch calls,
 * headers, bodies, credentials, error handling and response parsing — only the
 * value of the base they prefix changes. Moving them onto src/lib/api.ts would
 * have changed error and response semantics, which was explicitly out of scope.
 */
import {
  resolveApiBaseUrl,
  resolveSocketBaseUrl,
  type ResolvedApiBase,
} from './backendUrl';

/**
 * Environment names are written out STATICALLY. Next only inlines a
 * `process.env.NEXT_PUBLIC_*` reference it can see in the source text; a
 * dynamic `env[name]` lookup reads undefined in the browser bundle. This is the
 * same object src/lib/api.ts used, moved here so the names exist in one place.
 */
const API_ENV = {
  NEXT_PUBLIC_BACKEND_URL: process.env.NEXT_PUBLIC_BACKEND_URL,
  NEXT_PUBLIC_API_URL: process.env.NEXT_PUBLIC_API_URL,
  NEXT_PUBLIC_API_BASE_URL: process.env.NEXT_PUBLIC_API_BASE_URL,
  REACT_APP_BACKEND_URL: process.env.REACT_APP_BACKEND_URL,
  VITE_API_BASE_URL: process.env.VITE_API_BASE_URL,
  VERCEL_ENV: process.env.VERCEL_ENV,
  NODE_ENV: process.env.NODE_ENV,
};

/**
 * `null` on the server: there is no location there, and a relative base is
 * unusable anyway, so the resolver returns an absolute origin. In a browser it
 * is this page's hostname, which is what lets the resolver express a local
 * backend as a same-origin '/api/*' request instead of an absolute loopback.
 */
const HOSTNAME = typeof window === 'undefined' ? null : window.location.hostname;

/**
 * The base every first-party browser request is prefixed with.
 *
 *   browser, local dev        -> ''            (same-origin; next.config rewrites /api/*)
 *   browser, deployed         -> absolute backend origin
 *   server (prerender / SSR)  -> absolute backend origin
 *
 * `url === ''` therefore means "this site's own origin" and nothing else, and
 * a deployed build can never produce it, because the resolver rejects loopback
 * values and refuses a loopback fallback there.
 */
export const API_BASE: ResolvedApiBase = resolveApiBaseUrl(API_ENV, HOSTNAME);

/** Shorthand for the common `const API_URL = ...` consumer. */
export const API_BASE_URL: string = API_BASE.url;

/**
 * Absolute backend origin, for Socket.IO ONLY.
 *
 * A rewrite cannot carry a WebSocket upgrade — next.config.ts exposes exactly
 * one rewrite, `source:'/api/:path*' -> ${backend}/api/:path*`, which proxies
 * ordinary HTTP. Handing `io()` the same-origin '' would therefore leave the
 * client long-polling through that proxy instead of using a real WebSocket.
 * So the socket always gets the resolved backend origin itself: the local
 * server in development (the FastAPI socket CORS list already allows
 * http://localhost:8001 and http://localhost:3000), the deployed backend in
 * Preview and Production. The endpoint path stays on the client side.
 *
 * It is never '' — `resolveBackendUrlForEnv` returns an absolute origin or
 * throws; it never returns a relative base.
 */
export const SOCKET_BASE_URL: string = resolveSocketBaseUrl(API_ENV);

// Names only - never a variable's value.
if (typeof window !== 'undefined') {
  console.log(
    `[API Base] http: ${API_BASE_URL || '(same-origin /api proxy)'} (source: ${API_BASE.source}) | socket: ${SOCKET_BASE_URL}`
  );
}
