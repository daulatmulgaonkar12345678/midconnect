import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, act, fireEvent, waitFor } from '@testing-library/react';

/**
 * Batch E11 — ProductPageClient typing, guarded on behaviour.
 *
 * The three `any`s were replaced by real types. These tests pin what those types
 * describe, against the REAL page and the REAL child components, with only `fetch`
 * stubbed -- mocking `@/lib/api` or the calculator would pass while the shipping
 * code broke.
 *
 * Contracts taken from the source, not assumed:
 *   GET  /api/calculator/sellers-by-product/{id}  bare JSON array (configurable_calculator.py:899);
 *        seller fields come from a users $lookup and are nullable, `rate` is what the
 *        card prints, `rate_per_unit`/`rate_per_kg` are aliases of it, `leadTime` is
 *        Optional[int] on the listing (server.py:1756) so it may be null.
 *   POST /api/calculator/calculate                result handed to onCalculate, whose
 *        shape is DynamicCalculationResult (ModernDynamicCalculator.tsx).
 *   The raw-material branch is gated on product_type === 'raw_material' AND a linked
 *   calculator; the standard branch on product_type === 'standard_product'.
 */

const { routerMock } = vi.hoisted(() => ({
  routerMock: { push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() },
}));

vi.mock('next/navigation', () => ({
  useParams: () => ({ slug: 'prod-raw-1' }),
  useRouter: () => routerMock,
  // The page reads its sort/filter view from the query string. These tests cover
  // the calculator, not URL sync, so the view is simply empty (the defaults).
  useSearchParams: () => new URLSearchParams(''),
}));

vi.mock('@/context/AuthContext', () => ({
  useAuth: () => ({
    user: null,
    isAuthenticated: true,
    getIdToken: async () => 'test-token',
  }),
}));

const PRODUCT_ID = 'prod-raw-1';
const CATEGORY_ID = 'cat-metals';

const CALCULATION_RESULT = {
  calculator_name: 'Weight Calculator',
  material_name: 'Mild Steel',
  calculated_value: 3.14,
  output_unit: 'kg',
  output_label: 'Weight',
  value_per_piece: 3.14,
  total_value: 15.7,
  quantity: 5,
  field_summary: { length: '2 m' },
  formula_used: 'length * 1',
  formula_description: 'Weight = length',
};

// Two sellers: the cheaper one carries every nullable field as null, the dearer one
// carries them populated. Sorting is by rate ascending, so the null-filled one ranks
// first -- exercising the nullable path on the card that is actually rendered top.
const SELLERS_WITH_RATES = [
  {
    _id: 'sell-1',
    sellerId: 'seller-1',
    sellerName: 'Sharma Steel Works',
    companyName: 'Sharma Steel Works',
    city: null,
    state: null,
    badgeType: null,
    rating: null,
    reviewCount: null,
    rate: 50,
    rate_per_unit: 50,
    rate_per_kg: 50,
    rate_unit: 'kg',
    moq: 10,
    minOrderQty: 10,
    leadTime: null,
    stock: null,
    materialType: 'Mild Steel',
  },
  {
    _id: 'sell-2',
    sellerId: 'seller-2',
    sellerName: 'Metro Metals',
    companyName: 'Metro Metals',
    city: 'Pune',
    state: 'Maharashtra',
    badgeType: 'manufacturer',
    rating: 4,
    reviewCount: 12,
    rate: 80,
    rate_per_unit: 80,
    rate_per_kg: 80,
    rate_unit: 'kg',
    moq: 5,
    minOrderQty: 5,
    leadTime: 3,
    stock: 120,
    materialType: 'Mild Steel',
  },
];

interface FetchRecord {
  url: string;
  method: string;
  body: Record<string, unknown> | null;
}

function jsonResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as Response;
}

/** Stub fetch for every endpoint this page touches; record each request. */
function stubPageFetch(productType: string | undefined): FetchRecord[] {
  const calls: FetchRecord[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      calls.push({
        url,
        method,
        body: typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : null,
      });
      const has = (fragment: string) => url.includes(fragment);

      if (has('/enterprise')) {
        return jsonResponse({
          product: {
            _id: PRODUCT_ID,
            name: 'Mild Steel Round Bar 20mm',
            images: [],
            categoryId: CATEGORY_ID,
            categoryName: 'Metals',
            product_type: productType,
          },
          summary: { sellerCount: 0, variantCount: 1, totalPages: 1 },
          availableFacets: {},
          sellers: [],
          pagination: { page: 1, total: 0, pages: 1 },
        });
      }
      if (has('/facets')) {
        return jsonResponse({ productId: PRODUCT_ID, facets: {}, totalListings: 0 });
      }
      if (has('/filter')) {
        // The page applies filters once the product loads (FilterResponse).
        return jsonResponse({
          results: [],
          total: 0,
          page: 1,
          pages: 1,
          fallbackLevel: 0,
          appliedFilters: {},
        });
      }
      if (has('/api/calculator/unit-groups')) {
        return jsonResponse([
          {
            name: 'length',
            display_name: 'Length',
            base_unit: 'm',
            units: [{ key: 'm', label: 'Metres', conversion_to_base: 1 }],
          },
        ]);
      }
      // The page resolves the template by category, then the calculator component
      // re-fetches it by id; both must answer with the same template.
      if (has('/api/calculator/calculators/')) {
        return jsonResponse({
          _id: 'calc-1',
          name: 'Weight Calculator',
          slug: 'weight',
          fields: [
            {
              key: 'length',
              label: 'Length',
              unit_group: 'length',
              default_unit: 'm',
              required: true,
              order: 1,
            },
          ],
          formula_expression: 'length * 1',
          output_unit: 'kg',
          output_label: 'Weight',
          use_material_density: false,
        });
      }
      if (has('/api/calculator/sellers-by-product/')) {
        return jsonResponse(SELLERS_WITH_RATES);
      }
      if (has('/api/calculator/calculate')) {
        return jsonResponse(CALCULATION_RESULT);
      }
      if (has('/seo')) {
        // One city only: the suppliers-by-city block needs more than one, so it stays out.
        return jsonResponse({ sellersByCity: {}, minPrice: 50, maxPrice: 80 });
      }
      return jsonResponse({});
    }),
  );
  return calls;
}

const calculatorRequests = (calls: FetchRecord[]) =>
  calls.filter((c) => c.url.includes('/api/calculator/sellers-by-product/'));

const calculateCalls = (calls: FetchRecord[]) =>
  calls.filter((c) => c.url.includes('/api/calculator/calculate'));

/** Flush the microtasks the async effects resolve on. */
const settle = async () => {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
};

async function importPage() {
  const mod = await import('@/app/products/[slug]/(main)/ProductPageClient');
  return mod.default;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

describe('ProductPageClient — raw material calculator and seller rates', () => {
  it('maps the sellers-by-product response, including null seller fields, and carries the calculator result into the inquiry', async () => {
    const calls = stubPageFetch('raw_material');
    const Page = await importPage();

    await act(async () => {
      render(<Page />);
    });

    // The calculator only mounts inside the raw-material branch.
    await waitFor(() => expect(screen.getByTestId('modern-dynamic-calculator')).toBeInTheDocument(), {
      timeout: 5000,
    });

    // The raw-material listing really was requested (not the standard path).
    expect(calculatorRequests(calls)).toHaveLength(1);

    // Drive the real form: the calculator auto-runs 500 ms after a field changes.
    await act(async () => {
      fireEvent.change(screen.getByTestId('field-length'), { target: { value: '2' } });
    });

    await waitFor(() => expect(screen.getAllByTestId('request-quote-btn')).toHaveLength(2), {
      timeout: 5000,
    });

    expect(calculateCalls(calls).length).toBeGreaterThanOrEqual(1);

    // Both sellers rendered from the response, and the cheaper one sorted first.
    const cheap = screen.getByText('Sharma Steel Works');
    const dear = screen.getByText('Metro Metals');
    expect(
      cheap.compareDocumentPosition(dear) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.getAllByText('Best Price')).toHaveLength(1);

    // Nullable fields degrade to the card's placeholders instead of throwing.
    expect(screen.getByText('- days')).toBeInTheDocument();

    // Request a quote from the top (cheapest) card: the enriched seller crosses the
    // cast into the comparison type, and the note comes from dynamicCalcResult.
    await act(async () => {
      fireEvent.click(screen.getAllByTestId('request-quote-btn')[0]);
    });
    await settle();

    expect(screen.getByTestId('raw-material-inquiry-modal')).toBeInTheDocument();

    const note = screen.getByDisplayValue(/=== WEIGHT CALCULATION DETAILS ===/);
    const noteValue = (note as HTMLTextAreaElement).value;
    // Every field the inquiry logic reads from the calculator result.
    expect(noteValue).toContain('Calculator: Weight Calculator');
    expect(noteValue).toContain('Material: Mild Steel');
    expect(noteValue).toContain('LENGTH: 2 m');
    expect(noteValue).toContain('Quantity: 5 pcs');
    expect(noteValue).toContain('Weight per piece: 3.140 kg');
    expect(noteValue).toContain('Total Weight: 15.700 kg');

    // The modal reads the nullable seller fields too.
    expect(screen.getByText(/MOQ: 10/)).toBeInTheDocument();
    expect(screen.getAllByText('Sharma Steel Works').length).toBeGreaterThanOrEqual(1);
  }, 20000);

  it('submits the enquiry through the live dynamic-calculator handler', async () => {
    // Batch E12 removed a dead duplicate enquiry handler. The modal's submit must still
    // run the live one and post the dynamic calculator payload, not the legacy fields.
    const calls = stubPageFetch('raw_material');
    const Page = await importPage();

    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(screen.getByTestId('modern-dynamic-calculator')).toBeInTheDocument(), {
      timeout: 5000,
    });

    await act(async () => {
      fireEvent.change(screen.getByTestId('field-length'), { target: { value: '2' } });
    });
    await waitFor(() => expect(screen.getAllByTestId('request-quote-btn')).toHaveLength(2), {
      timeout: 5000,
    });

    await act(async () => {
      fireEvent.click(screen.getAllByTestId('request-quote-btn')[0]);
    });
    await settle();

    const submit = screen.getByTestId('submit-raw-material-inquiry-btn');
    await act(async () => {
      fireEvent.click(submit);
    });
    await settle();

    const posted = calls.filter((c) => c.method === 'POST' && c.url.includes('/api/inquiries'));
    expect(posted).toHaveLength(1);
    const body = posted[0].body as {
      sellerId: string;
      quantity: number;
      calculationData: Record<string, unknown>;
    };
    expect(body.sellerId).toBe('seller-1');
    expect(body.quantity).toBe(5);
    // The dynamic-calculator fields the live handler sends; the removed handler sent
    // legacy material/shape/dimensions instead, so these pin the live path.
    expect(body.calculationData).toMatchObject({
      calculator_name: 'Weight Calculator',
      material_name: 'Mild Steel',
      quantity: 5,
      weight_per_piece: 3.14,
      total_weight: 15.7,
      output_unit: 'kg',
      rate_per_kg: 50,
      calculated_price: 785,
    });
    // The live handler closes the modal on success. The success banner itself renders
    // only inside the standard-product branch, so it is correctly absent here.
    expect(screen.queryByTestId('raw-material-inquiry-modal')).toBeNull();
  }, 20000);
});

describe('ProductPageClient — product_type gating of the raw-material branch', () => {
  it('does not load the calculator or seller rates for a machine-type product', async () => {
    const calls = stubPageFetch('machine');
    const Page = await importPage();

    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(calls.some((c) => c.url.includes('/facets'))).toBe(true), {
      timeout: 5000,
    });
    await settle();

    expect(screen.queryByTestId('modern-dynamic-calculator')).toBeNull();
    expect(calculatorRequests(calls)).toHaveLength(0);
    // Neither branch's body renders: the gate is an exact match on the two known
    // types, so 'machine' matches nothing. Pinned here because it is real today.
    expect(screen.queryByTestId('sort-select')).toBeNull();
  });

  it('still renders the standard-product branch (control for the above)', async () => {
    const calls = stubPageFetch('standard_product');
    const Page = await importPage();

    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(calls.some((c) => c.url.includes('/facets'))).toBe(true), {
      timeout: 5000,
    });
    await settle();

    expect(screen.queryByTestId('modern-dynamic-calculator')).toBeNull();
    expect(calculatorRequests(calls)).toHaveLength(0);
    expect(screen.getByTestId('sort-select')).toBeInTheDocument();
  });
});
