import type { Metadata } from 'next';
import Link from 'next/link';
import Image from 'next/image';
import { getPublicCategories } from '@/lib/api';
import { SITE_URL } from '@/lib/siteUrl';
import { Package, ArrowRight, Zap, Layers, FlaskRound, Building2, Settings, Shield } from 'lucide-react';

// P2 (2026-12-19): this page is a SERVER component. It used to be
// 'use client' with useState/useEffect, which meant Googlebot received an
// empty shell: no category links, no canonical and only the site-wide
// fallback title. It is the only hub that distributes crawl equity into the
// category pages, so it must render on the server.

export const revalidate = 300;

export const metadata: Metadata = {
  title: 'Industrial Product Categories | UdyogConnect',
  description:
    'Browse industrial product categories on UdyogConnect — electrical equipment, metals and raw materials, lighting, cleaning products and more, from verified Indian suppliers.',
  alternates: { canonical: `${SITE_URL}/categories` },
  openGraph: {
    title: 'Industrial Product Categories | UdyogConnect',
    description:
      'Browse industrial product categories from verified Indian suppliers on UdyogConnect.',
    url: `${SITE_URL}/categories`,
    siteName: 'UdyogConnect',
    type: 'website',
    locale: 'en_IN',
  },
  robots: { index: true, follow: true },
};

interface PublicCategory {
  _id: string;
  name: string;
  slug?: string;
  image?: string;
  icon?: string;
  productCount: number;
  listingCount: number;
}

const ICON_BY_KEY: { [key: string]: React.ReactNode } = {
  electric: <Zap className="h-12 w-12" />,
  'flash-outline': <Zap className="h-12 w-12" />,
  layers: <Layers className="h-12 w-12" />,
  'cube-outline': <Package className="h-12 w-12" />,
  chemical: <FlaskRound className="h-12 w-12" />,
  'flask-outline': <FlaskRound className="h-12 w-12" />,
  building: <Building2 className="h-12 w-12" />,
  'business-outline': <Building2 className="h-12 w-12" />,
  settings: <Settings className="h-12 w-12" />,
  'settings-outline': <Settings className="h-12 w-12" />,
  shield: <Shield className="h-12 w-12" />,
  'shield-outline': <Shield className="h-12 w-12" />,
};

function iconForCategory(category: PublicCategory): React.ReactNode {
  if (category.icon && ICON_BY_KEY[category.icon]) return ICON_BY_KEY[category.icon];
  const name = (category.name || '').toLowerCase();
  if (name.includes('electric') || name.includes('motor')) return ICON_BY_KEY.electric;
  if (name.includes('chemical')) return ICON_BY_KEY.chemical;
  if (name.includes('build') || name.includes('construction')) return ICON_BY_KEY.building;
  if (name.includes('safety') || name.includes('protect')) return ICON_BY_KEY.shield;
  return <Package className="h-12 w-12" />;
}

function CategoryCard({ category }: { category: PublicCategory }) {
  const hasImage = Boolean(category.image && category.image.length > 0);
  // A category address must be a real slug. Never emit an ObjectId URL: it is
  // a redirect stub, not a page, and linking to it wastes crawl budget.
  const href = category.slug
    ? `/categories/${category.slug}`
    : `/categories/${category._id}`;

  return (
    <Link href={href} data-testid={`category-card-${category._id}`}>
      <div className="bg-white rounded-xl shadow-sm border border-gray-100 hover:shadow-lg hover:border-blue-200 transition-all group overflow-hidden h-full">
        <div className="relative w-full h-32 sm:h-36 md:h-40 lg:h-44 bg-gradient-to-br from-gray-50 to-gray-100 overflow-hidden">
          {hasImage ? (
            <Image
              src={category.image!}
              alt={`${category.name} on UdyogConnect`}
              fill
              className="object-cover group-hover:scale-105 transition-transform duration-300"
              sizes="(max-width: 640px) 100vw, (max-width: 1024px) 50vw, 25vw"
            />
          ) : (
            <div className="absolute inset-0 flex items-center justify-center text-blue-600/80 group-hover:scale-110 transition-transform duration-300">
              {iconForCategory(category)}
            </div>
          )}

          {category.productCount > 0 && (
            <div className="absolute top-3 right-3 px-2 py-1 bg-white/90 backdrop-blur-sm rounded-full text-xs font-medium text-gray-700 shadow-sm">
              {category.productCount} products
            </div>
          )}
        </div>

        <div className="p-4">
          <div className="flex items-center justify-between">
            <h3 className="font-semibold text-gray-900 group-hover:text-blue-600 transition-colors line-clamp-1">
              {category.name}
            </h3>
            <ArrowRight className="h-4 w-4 text-blue-600 opacity-0 group-hover:opacity-100 group-hover:translate-x-1 transition-all" />
          </div>
        </div>
      </div>
    </Link>
  );
}

export default async function CategoriesPage() {
  let categories: PublicCategory[] = [];
  let failed = false;
  try {
    categories = await getPublicCategories();
  } catch (error) {
    console.error('Failed to fetch categories:', error);
    failed = true;
  }

  return (
    <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
      <div className="mb-8">
        <h1 className="text-3xl font-bold text-gray-900">All Categories</h1>
        <p className="text-gray-500 mt-2">
          Browse industrial products across {categories.length} categories
        </p>
      </div>

      {failed && (
        <div className="bg-red-50 border border-red-200 rounded-lg p-4 mb-6">
          <p className="text-red-600">Failed to load categories</p>
        </div>
      )}

      {categories.length > 0 ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-6">
          {categories.map((category) => (
            <CategoryCard key={category._id} category={category} />
          ))}
        </div>
      ) : (
        !failed && (
          <div className="text-center py-16 bg-gradient-to-br from-gray-50 to-white rounded-xl border border-gray-100">
            <div className="bg-blue-50 w-20 h-20 rounded-full flex items-center justify-center mx-auto mb-6">
              <Package className="h-10 w-10 text-blue-500" />
            </div>
            <h3 className="text-xl font-semibold text-gray-900 mb-3">Categories Coming Soon</h3>
            <p className="text-gray-500 max-w-md mx-auto mb-2">
              We&apos;re onboarding verified industrial suppliers across India.
            </p>
            <p className="text-sm text-gray-400 max-w-md mx-auto">
              Categories will appear here once sellers start listing their products. Check back soon!
            </p>
          </div>
        )
      )}
    </div>
  );
}
