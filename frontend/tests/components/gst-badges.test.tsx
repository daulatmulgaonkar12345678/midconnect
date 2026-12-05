import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import StandardSellerCard from '@/components/product/StandardSellerCard';
import SellerCard from '@/components/enterprise/SellerCard';
import RawMaterialSellerCard from '@/components/product/RawMaterialSellerCard';
import { SellerPriceCard } from '@/components/calculator/SellerPriceComparison';
import type { EnterpriseProductSeller } from '@/lib/api';

// Only next/navigation needs mocking: SellerPriceCard calls useRouter().
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => '/',
  useSearchParams: () => new URLSearchParams(),
}));

const GST_TESTID = 'gst-verified-badge';
const GST_TEXT = 'GST Verified';

// Realistic enterprise seller fixture. `extra` lets tests inject fields that are
// NOT part of the GST contract (email verification, legacy isVerified, etc.).
function enterpriseSeller(
  overrides: Partial<EnterpriseProductSeller> = {},
  extra: Record<string, unknown> = {},
): EnterpriseProductSeller {
  return {
    listingId: 'listing-1',
    sellerId: 'seller-1',
    companyName: 'Sharma Steel Works',
    location: 'Pune, Maharashtra',
    city: 'Pune',
    state: 'Maharashtra',
    sellerRole: 'manufacturer',
    searchableAttributes: {},
    attributeLabels: {},
    pricingTiers: [{ minQty: 1, maxQty: 10, pricePerUnit: 100 }] as EnterpriseProductSeller['pricingTiers'],
    lowestPrice: 100,
    moq: 1,
    stock: 50,
    images: [],
    stockStatus: 'in_stock',
    ...overrides,
    ...(extra as Partial<EnterpriseProductSeller>),
  } as EnterpriseProductSeller;
}

function standardSeller(overrides: Partial<EnterpriseProductSeller> = {}, extra: Record<string, unknown> = {}) {
  return enterpriseSeller(overrides, extra);
}

const noop = () => {};

function renderStandard(seller: EnterpriseProductSeller) {
  return render(
    <StandardSellerCard seller={seller} onRequestQuote={noop} />,
  );
}

function renderEnterprise(seller: EnterpriseProductSeller) {
  return render(
    <SellerCard
      seller={seller}
      isCompareSelected={false}
      onCompareToggle={noop}
      onInquiry={noop}
    />,
  );
}

const rawCalculation = {
  calculator_name: 'Round Bar Weight',
  material_name: 'MS Round Bar',
  output_unit: 'kg',
  output_label: 'Weight',
  value_per_piece: 5,
  total_value: 50,
  quantity: 10,
  field_summary: {},
};

function rawSeller(overrides: Record<string, unknown> = {}, extra: Record<string, unknown> = {}) {
  return {
    _id: 'raw-1',
    sellerId: 'seller-raw-1',
    sellerName: 'Patel Metals',
    companyName: 'Patel Metals Pvt Ltd',
    businessName: 'Patel Metals',
    rate: 60,
    rate_unit: 'kg',
    listingId: 'raw-listing-1',
    city: 'Ahmedabad',
    state: 'Gujarat',
    ...overrides,
    ...extra,
  };
}

function renderRaw(seller: ReturnType<typeof rawSeller>) {
  return render(
    <RawMaterialSellerCard
      // The test fixture is intentionally loose; the component contract is what is under test.
      seller={seller as unknown as Parameters<typeof RawMaterialSellerCard>[0]['seller']}
      calculationResult={rawCalculation}
      rank={2}
      onRequestQuote={noop}
    />,
  );
}

function priceSeller(overrides: Record<string, unknown> = {}, extra: Record<string, unknown> = {}) {
  return {
    listingId: 'price-1',
    sellerId: 'seller-price-1',
    sellerName: 'Verma Traders',
    rate_per_kg: 62,
    location: 'Delhi',
    stock: 20,
    moq: 5,
    ...overrides,
    ...extra,
  };
}

function renderPrice(seller: ReturnType<typeof priceSeller>) {
  return render(
    <SellerPriceCard
      seller={seller as unknown as Parameters<typeof SellerPriceCard>[0]['seller']}
      totalWeight={100}
    />,
  );
}

// Each surface: render helper, plus a way to build a seller with a given gstVerified value.
type Surface = {
  name: string;
  render: (seller: any) => ReturnType<typeof render>;
  build: (gst: Record<string, unknown>, extra?: Record<string, unknown>) => any;
};

const surfaces: Surface[] = [
  {
    name: 'StandardSellerCard',
    render: (s) => renderStandard(s),
    build: (gst, extra = {}) => standardSeller(gst as Partial<EnterpriseProductSeller>, extra),
  },
  {
    name: 'enterprise SellerCard',
    render: (s) => renderEnterprise(s),
    build: (gst, extra = {}) => enterpriseSeller(gst as Partial<EnterpriseProductSeller>, extra),
  },
  {
    name: 'RawMaterialSellerCard',
    render: (s) => renderRaw(s),
    build: (gst, extra = {}) => rawSeller(gst, extra),
  },
  {
    name: 'SellerPriceCard',
    render: (s) => renderPrice(s),
    build: (gst, extra = {}) => priceSeller(gst, extra),
  },
];

describe.each(surfaces)('$name GST verification badge', ({ render: renderSurface, build }) => {
  it('shows the GST Verified badge with visible text when gstVerified === true', () => {
    renderSurface(build({ gstVerified: true }));

    const badge = screen.getByTestId(GST_TESTID);
    expect(badge).toBeInTheDocument();
    expect(badge).toBeVisible();
    expect(badge).toHaveTextContent(GST_TEXT);
    expect(screen.getByText(GST_TEXT)).toBeVisible();
  });

  it('hides the badge when gstVerified === false', () => {
    renderSurface(build({ gstVerified: false }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
    expect(screen.queryByText(GST_TEXT)).not.toBeInTheDocument();
  });

  it('hides the badge when gstVerified is missing', () => {
    renderSurface(build({}));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
    expect(screen.queryByText(GST_TEXT)).not.toBeInTheDocument();
  });

  it('hides the badge when gstVerified is undefined', () => {
    renderSurface(build({ gstVerified: undefined }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
    expect(screen.queryByText(GST_TEXT)).not.toBeInTheDocument();
  });

  it('hides the badge when gstVerified is null', () => {
    renderSurface(build({ gstVerified: null }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
    expect(screen.queryByText(GST_TEXT)).not.toBeInTheDocument();
  });

  it('hides the badge for non-boolean truthy values such as the string "true"', () => {
    renderSurface(build({ gstVerified: 'true' }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
  });

  it('does not infer GST verification from a Choice badge alone', () => {
    renderSurface(build({}, { badgeType: 'choice', sellerBadge: 'choice' }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
    expect(screen.queryByText(GST_TEXT)).not.toBeInTheDocument();
  });

  it('does not infer GST verification from a Trusted badge alone', () => {
    renderSurface(build({}, { badgeType: 'trusted', sellerBadge: 'trusted' }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
    expect(screen.queryByText(GST_TEXT)).not.toBeInTheDocument();
  });

  it('does not infer GST verification from the manufacturer role alone', () => {
    renderSurface(build({ sellerRole: 'manufacturer' }, { role: 'manufacturer' }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
  });

  it('does not infer GST verification from the distributor role alone', () => {
    renderSurface(build({ sellerRole: 'distributor' }, { role: 'distributor' }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
  });

  it('does not infer GST verification from email verification alone', () => {
    renderSurface(build({}, { emailVerified: true, isEmailVerified: true }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
  });

  it('does not infer GST verification from legacy root-level isVerified alone', () => {
    renderSurface(build({}, { isVerified: true }));
    expect(screen.queryByTestId(GST_TESTID)).not.toBeInTheDocument();
  });
});
