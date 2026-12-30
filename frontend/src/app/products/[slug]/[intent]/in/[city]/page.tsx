import type { Metadata } from 'next';
import { CityDataUnavailableError, fetchCityData, renderCityPage } from '@/lib/cityPageRenderer';
import { notFound } from 'next/navigation';
import { decideCityPageCanonical } from '@/lib/seoIndexability';
import { canonicalSelfUrl } from '@/lib/siteUrl';

const SUPPORTED_INTENTS = ['price', 'buy', 'suppliers', 'wholesale', 'cheap'] as const;
type Intent = (typeof SUPPORTED_INTENTS)[number];

interface IntentCityPageProps {
  params: Promise<{ slug: string; intent: string; city: string }>;
}

function isValidIntent(s: string): s is Intent {
  return (SUPPORTED_INTENTS as readonly string[]).includes(s);
}

export async function generateMetadata({ params }: IntentCityPageProps): Promise<Metadata> {
  const { slug, intent, city } = await params;
  if (!isValidIntent(intent)) return { title: 'Not Found | UdyogConnect', robots: { index: false, follow: false } };

  let data;
  try {
    data = await fetchCityData(slug, city, intent);
  } catch (error) {
    // Backend failure, not a missing page: see the city route for the reasoning.
    if (error instanceof CityDataUnavailableError) {
      return { title: 'Unavailable | UdyogConnect', robots: { index: false, follow: false } };
    }
    throw error;
  }
  if (!data) return { title: 'Product Not Found | UdyogConnect', robots: { index: false, follow: false } };

  // P4 (2026-12-19): the "future extension" named in the old comment is now
  // in place — the backend publishes `seo.indexEligible` per page.
  //
  // Intent pages are the most template-identical surface on the site (same
  // body, a different title word). Only a page the backend marks eligible —
  // real local supply AND a real price anchor — self-canonicalises and is
  // indexable. Everything else canonicalises onto the product page with
  // `noindex, follow`: still HTTP 200, still usable, not a doorway.
  const { canonical, index } = decideCityPageCanonical(
    data.seo,
    `/products/${slug}/${intent}/in/${city}`,
    slug,
  );
  // Final safety net: re-anchor the chosen canonical on the approved apex
  // origin, so a stale cached payload can never leak the retired www host
  // into canonical or og:url.
  const pageCanonical = canonicalSelfUrl(canonical, `/products/${slug}/${intent}/in/${city}`);

  return {
    title: data.seo?.title,
    description: data.seo?.description,
    alternates: { canonical: pageCanonical },
    openGraph: {
      title: data.seo?.title,
      description: data.seo?.description,
      url: pageCanonical,
      siteName: 'UdyogConnect',
      type: 'website',
      locale: 'en_IN',
    },
    robots: index
      ? { index: true, follow: true }
      : { index: false, follow: true },
  };
}

export default async function IntentCityProductPage({ params }: IntentCityPageProps) {
  const { slug, intent, city } = await params;
  if (!isValidIntent(intent)) notFound();

  // A CityDataUnavailableError propagates (HTTP 500, nothing cached); only a
  // genuine backend 404 becomes notFound(). B4: a product-city pair without
  // eligible supply is a real 404, not a soft-404 rendered with HTTP 200.
  const data = await fetchCityData(slug, city, intent);
  if (!data) notFound();
  return renderCityPage(data, slug, city, intent);
}
