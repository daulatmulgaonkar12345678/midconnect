// Server-rendered product descriptive content and internal links (P3).
//
// Why this exists: the descriptive body and the internal-link block used to be
// rendered only by the 'use client' island (`ProductSEO.tsx`, hydrated after a
// useEffect fetch). The server HTML therefore carried ~111 visible words and
// zero in-body links, so Googlebot saw a near-empty page for every product.
//
// This component renders the SAME data (the payload already fetched server-side
// for the hero) in the initial HTML. It is a plain server component: no hooks,
// no fetching. The client island keeps its own copy for interactivity, and both
// use the shared formatter in `lib/productSeoContent.ts` so output stays equal.

import Link from 'next/link';

import {
  buildRelatedSearchLinks,
  formatSeoContent,
  type InternalLinks,
} from '@/lib/productSeoContent';
import { toRelativeUrl } from '@/lib/siteUrl';

export type ProductSeoContentProps = {
  productName: string;
  productSlug?: string;
  seoContent?: string | null;
  internalLinks?: InternalLinks | null;
};

export default function ProductSeoContent({
  productName,
  productSlug,
  seoContent,
  internalLinks,
}: ProductSeoContentProps) {
  const hasLinks =
    internalLinks &&
    ((internalLinks.similarProducts?.length ?? 0) > 0 ||
      (internalLinks.cityPages?.length ?? 0) > 0 ||
      (internalLinks.intentCityPages?.length ?? 0) > 0 ||
      Boolean(internalLinks.category));

  if (!seoContent && !hasLinks) return null;

  const related = internalLinks
    ? buildRelatedSearchLinks(internalLinks, productName, productSlug, toRelativeUrl)
    : [];

  return (
    <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
      {seoContent && (
        <div className="bg-white rounded-xl p-6 shadow-sm border border-gray-100 mt-8">
          <details className="group" open>
            <summary className="flex items-center justify-between cursor-pointer list-none">
              <h2 className="text-lg font-semibold text-gray-900">About {productName}</h2>
              <span className="text-gray-500 group-open:rotate-180 transition-transform">
                <svg className="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
                </svg>
              </span>
            </summary>
            <div
              className="mt-6 prose prose-slate max-w-none"
              data-testid="product-seo-content"
              dangerouslySetInnerHTML={{ __html: formatSeoContent(seoContent) }}
            />
          </details>
        </div>
      )}

      {internalLinks && (
        <div className="bg-white rounded-xl p-6 shadow-sm border border-gray-100 mt-6 mb-8">
          {internalLinks.category?.url && (
            <p className="text-gray-600 mb-4">
              Browse all{' '}
              <Link
                href={toRelativeUrl(internalLinks.category.url)}
                className="text-blue-600 hover:underline font-medium"
              >
                {internalLinks.category.name}
              </Link>{' '}
              on UdyogConnect.
            </p>
          )}

          {(internalLinks.similarProducts?.length ?? 0) > 0 && (
            <div className="mb-6">
              <h3 className="text-base font-semibold text-gray-900 mb-3">Similar Products</h3>
              <ul className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
                {internalLinks.similarProducts!.slice(0, 12).map((p) => (
                  <li key={p.url}>
                    <Link href={toRelativeUrl(p.url)} className="text-blue-600 hover:underline text-sm">
                      {p.name}
                    </Link>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {related.length > 0 && (
            <div>
              <h3 className="text-base font-semibold text-gray-900 mb-3">Related Searches</h3>
              <div className="flex flex-wrap gap-2">
                {related.map((l) => (
                  <Link
                    key={l.key}
                    href={l.href}
                    className="text-xs px-3 py-1.5 bg-slate-50 hover:bg-slate-100 border border-slate-200 rounded-full text-slate-700"
                  >
                    {l.label}
                  </Link>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
