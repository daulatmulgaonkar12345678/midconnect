// Server-only cache invalidation endpoint.
//
// POST /internal/revalidate-tags
//   Header:  x-revalidate-secret: <REVALIDATE_SECRET>   (server-only env)
//   Body:    { "tags": ["product:<24-hex id>", ...] }    (1..MAX_TAGS, allowlisted)
//
// Security:
//   * Disabled (404) when REVALIDATE_SECRET is unset: the route cannot be used
//     until the operator configures it.
//   * Secret compared in constant time; never logged, never echoed.
//   * Only tags built by lib/cacheTags.ts are accepted. No paths, no wildcard,
//     no purge-all. Any invalid tag rejects the whole request (400).
//   * Not under /api/*, so the /api rewrite to the backend does not capture it.
//   * Not a NEXT_PUBLIC_ variable: the secret never reaches the browser bundle.

import { revalidateTag } from 'next/cache';
import { NextResponse } from 'next/server';

import { constantTimeEquals, isAllowedCacheTag } from '@/lib/cacheTags';

export const dynamic = 'force-dynamic';

const MAX_TAGS = 20;

export async function POST(request: Request) {
  const expected = process.env.REVALIDATE_SECRET ?? '';
  if (!expected) {
    return NextResponse.json({ error: 'not found' }, { status: 404 });
  }

  const provided = request.headers.get('x-revalidate-secret') ?? '';
  if (!provided || !constantTimeEquals(provided, expected)) {
    return NextResponse.json({ error: 'unauthorized' }, { status: 401 });
  }

  let body: unknown;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: 'invalid body' }, { status: 400 });
  }

  const tags = (body as { tags?: unknown } | null)?.tags;
  if (!Array.isArray(tags) || tags.length === 0 || tags.length > MAX_TAGS) {
    return NextResponse.json({ error: 'invalid tags' }, { status: 400 });
  }
  if (!tags.every(isAllowedCacheTag)) {
    return NextResponse.json({ error: 'invalid tags' }, { status: 400 });
  }

  const unique = Array.from(new Set(tags as string[]));
  for (const tag of unique) {
    // 'max' = stale-while-revalidate: the next request refetches in the background.
    revalidateTag(tag, 'max');
  }
  return NextResponse.json({ revalidated: unique.length });
}
