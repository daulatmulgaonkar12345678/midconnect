import type { Metadata } from 'next';
import { notFound } from 'next/navigation';
import { fetchCityData, renderCityPage } from '@/lib/cityPageRenderer';
import { decideCityPageCanonical } from '@/lib/seoIndexability';
import { canonicalSelfUrl } from '@/lib/siteUrl';

interface CityPageProps {
  params: Promise<{ slug: string; city: string }>;
}

export async function generateMetadata({ params }: CityPageProps): Promise<Metadata> {
  const { slug, city } = await params;
  const data = await fetchCityData(slug, city);
  if (!data) return { title: 'Product Not Found | UdyogConnect', robots: { index: false, follow: false } };

  // P4 (2026-12-19): canonical and indexability come from ONE decision.
  //
  // Previously this page unconditionally self-canonicalised with
  // `robots: index` even though the backend declares the product page as
  // canonical — so thousands of template-identical city pages were indexed
  // against the product page instead of consolidating onto it.
  //
  // Now: real local supply -> self-canonical and index; otherwise canonical
  // to the product page and `noindex, follow`. The page itself is unchanged
  // for buyers: still HTTP 200, still linked, still fully usable.
  const { canonical, index } = decideCityPageCanonical(
    data.seo,
    `/products/${slug}/in/${city}`,
    slug,
  );
  // Final safety net: whatever the policy chose is re-anchored on the
  // approved apex origin here, so a stale cached payload can never leak
  // the retired www host into canonical or og:url.
  const pageCanonical = canonicalSelfUrl(canonical, `/products/${slug}/in/${city}`);
  return {
    title: data.seo?.title || `${data.product?.name} in ${city} | UdyogConnect`,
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

export default async function CityProductPage({ params }: CityPageProps) {
  const { slug, city } = await params;
  const data = await fetchCityData(slug, city);
  // B4: a product-city pair without eligible supply is a real 404, not a
  // soft-404 rendered with HTTP 200.
  if (!data) notFound();
  return renderCityPage(data, slug, city, undefined);
}
