'use client';

import { useEffect, useState } from 'react';
import { getSellerListingSeoStatus, type SellerSeoStatus, type SellerSeoState } from '@/lib/api';

// Seller-facing SEO status. Read-only: it never sets approval and never implies
// that approval alone makes a product visible. Every publication reason is shown
// separately so the seller can see GST, listing, SEO and category gates individually.

const STATE_LABEL: Record<SellerSeoState, string> = {
  PENDING: 'SEO generation pending',
  PROCESSING: 'SEO generation running',
  APPROVED: 'SEO content approved',
  REJECTED: 'SEO content rejected',
  FAILED: 'SEO generation failed',
  STALE: 'SEO needs regeneration',
};

const STATE_TONE: Record<SellerSeoState, string> = {
  PENDING: 'bg-gray-100 text-gray-700',
  PROCESSING: 'bg-blue-100 text-blue-700',
  APPROVED: 'bg-green-100 text-green-700',
  REJECTED: 'bg-red-100 text-red-700',
  FAILED: 'bg-red-100 text-red-700',
  STALE: 'bg-yellow-100 text-yellow-800',
};

const AREA_HINT: Record<string, string> = {
  PRODUCT: 'The product itself is deactivated or deleted.',
  SEO: 'SEO content must be approved before the product can be shown publicly.',
  CATEGORY: 'SEO must be regenerated for the current category version.',
  LISTING: 'Your listing must be active.',
  GST: 'Your GST registration must be verified.',
  SELLER: 'Your seller account is restricted.',
};

interface Props {
  token: string | null;
  listingId: string;
}

export default function SeoStatusPanel({ token, listingId }: Props) {
  const [status, setStatus] = useState<SellerSeoStatus | null>(null);
  const [error, setError] = useState<string>('');
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!token || !listingId) return;
    let cancelled = false;
    setLoading(true);
    setError('');
    getSellerListingSeoStatus(token, listingId)
      .then((data) => { if (!cancelled) setStatus(data); })
      .catch(() => { if (!cancelled) setError('Could not load SEO status. Try again later.'); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [token, listingId]);

  if (!token) return null;

  return (
    <section
      data-testid="seo-status-panel"
      className="bg-white border border-gray-200 rounded-lg p-4 mb-4"
      aria-label="SEO status"
    >
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-sm font-semibold text-gray-900">SEO and publication status</h2>
        {status && (
          <span
            data-testid="seo-state"
            className={`px-2 py-0.5 text-xs font-medium rounded-full ${STATE_TONE[status.seoState]}`}
          >
            {STATE_LABEL[status.seoState]}
          </span>
        )}
      </div>

      {loading && <p className="mt-2 text-sm text-gray-500">Loading SEO status…</p>}
      {error && <p className="mt-2 text-sm text-red-600" role="alert">{error}</p>}

      {status && (
        <div className="mt-3 space-y-3 text-sm">
          {status.seoState === 'FAILED' && status.lastFailureMessage && (
            <p className="text-red-700" data-testid="seo-failure">
              Last attempt failed: {status.lastFailureMessage}
            </p>
          )}

          {status.seoState === 'REJECTED' && status.seoValidationErrors.length > 0 && (
            <div data-testid="seo-validation-errors">
              <p className="font-medium text-gray-800">Why the SEO content was rejected:</p>
              <ul className="list-disc ml-5 text-red-700">
                {status.seoValidationErrors.map((msg, i) => (
                  <li key={i}>{msg}</li>
                ))}
              </ul>
            </div>
          )}

          {status.lastProcessedAt && (
            <p className="text-gray-500">
              Last SEO processing: {new Date(status.lastProcessedAt).toLocaleString()}
            </p>
          )}

          <div
            data-testid="publication-status"
            className={status.publication.eligible ? 'text-green-700' : 'text-gray-800'}
          >
            <p className="font-medium">
              {status.publication.eligible ? 'Publicly visible' : 'Not publicly visible yet'}
            </p>
            <p className="text-gray-600">{status.publication.explanation}</p>
          </div>

          {status.publication.blockers.length > 0 && (
            <ul data-testid="publication-blockers" className="space-y-1">
              {status.publication.blockers.map((b) => (
                <li key={b.area} className="flex gap-2">
                  <span className="text-xs font-semibold text-gray-500 uppercase w-20 shrink-0">{b.area}</span>
                  <span className="text-gray-700">
                    {b.message} <span className="text-gray-500">({AREA_HINT[b.area]})</span>
                  </span>
                </li>
              ))}
            </ul>
          )}

          <p className="text-xs text-gray-500">
            SEO approval is one requirement. It does not by itself make a product visible; GST, listing,
            seller and category checks must also pass.
          </p>
        </div>
      )}
    </section>
  );
}
