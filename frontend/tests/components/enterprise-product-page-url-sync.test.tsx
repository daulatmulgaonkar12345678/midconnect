import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, act, waitFor, fireEvent, cleanup } from '@testing-library/react';
import { useSyncExternalStore } from 'react';
import EnterpriseProductPage from '@/app/ep/[slug]/page';

/**
 * Enterprise product page: URL <-> state synchronisation, and the filter-response
 * race. The REAL page and the REAL enterprise components run; only the boundaries
 * are mocked (next/navigation, the API module, next/link).
 *
 * `router.replace` is emulated with the Next 16.1.3 semantics that matter here:
 *   - the same route re-renders without remounting the page;
 *   - `useSearchParams()` keeps its identity while the query text is unchanged
 *     (the App Router memoises it on the canonical URL), so an idempotent write
 *     cannot re-trigger work;
 *   - every write forces a render, which is STRICTER than Next and therefore a
 *     conservative model when asserting that no feedback loop exists.
 *
 * The API mock models the real endpoint (backend/routers/enterprise_products.py):
 * with no attributes the same listings come back in a different order, and only a
 * supplied attribute narrows the set. That ordering difference is what proves the
 * base list is genuinely restored rather than merely re-rendered.
 */

interface Call {
  attributes?: Record<string, unknown>;
  sortBy?: string;
  order?: string;
  page?: number;
}

const hoisted = vi.hoisted(() => ({
  calls: [] as Call[],
  replaces: [] as string[],
  search: '',
  /** When set, a matching request's promise is held until the test releases it. */
  gate: null as null | ((call: Call) => boolean),
  pending: [] as Array<{ call: Call; release: () => void }>,
  /** When set, a matching request rejects. */
  fail: null as null | ((call: Call) => boolean),
}));

let cachedKey: string | null = null;
let cachedParams: URLSearchParams | null = null;
function searchParamsNow(): URLSearchParams {
  if (cachedKey !== hoisted.search) {
    cachedKey = hoisted.search;
    cachedParams = new URLSearchParams(hoisted.search);
  }
  return cachedParams as URLSearchParams;
}

/**
 * Stands in for the App Router's re-render. Subscribe rather than mutating anything
 * from inside a component, so a URL change is delivered the way React expects.
 */
const nav = {
  version: 0,
  listeners: new Set<() => void>(),
  subscribe(listener: () => void) {
    nav.listeners.add(listener);
    return () => { nav.listeners.delete(listener); };
  },
  snapshot: () => nav.version,
  emit() {
    nav.version += 1;
    nav.listeners.forEach((listener) => listener());
  },
};

const ROUTER = {
  push: () => {},
  replace: (url: string) => {
    hoisted.replaces.push(url);
    hoisted.search = url.includes('?') ? url.slice(url.indexOf('?') + 1) : '';
    nav.emit();
  },
};

vi.mock('next/navigation', () => ({
  useParams: () => ({ slug: 'ms-square-pipe' }),
  useSearchParams: () => searchParamsNow(),
  useRouter: () => ROUTER,
}));

vi.mock('@/context/AuthContext', () => ({
  useAuth: () => ({
    getIdToken: async () => 'tok',
    isAuthenticated: false,
    loading: false,
    error: null,
    user: null,
    profile: null,
  }),
}));

vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a>,
}));

const seller = (companyName: string, lowestPrice: number, i: number) => ({
  listingId: `l-${companyName}`,
  sellerId: `s-${i}`,
  companyName,
  location: 'Pune, MH',
  city: 'Pune',
  state: 'MH',
  sellerRole: 'manufacturer',
  gstVerified: true,
  searchableAttributes: { thickness: 3 },
  attributeLabels: { thickness: 'Thickness' },
  pricingTiers: [],
  lowestPrice,
  minimumOrderQuantity: 10,
  leadTime: 3,
  stock: 100,
  rankingScore: 90 - i,
});

const A = 'Base Seller A';
const B = 'Base Seller B';
const Z = 'Filtered Seller Z';
const S = 'Stock Seller S';
const PRODUCT_ORDER = [A, B];
const PRICE_ORDER = [B, A];

const sellersFor = (names: string[]) =>
  names.map((name, i) => seller(name, name === A ? 300 : name === B ? 100 : 50, i));

function responseFor(call: Call) {
  const attrs = call.attributes ?? {};
  if (Object.keys(attrs).length > 0) {
    return { results: sellersFor([Z]), total: 1, page: call.page ?? 1, pages: 1, fallbackLevel: 0, appliedFilters: attrs };
  }
  if (call.sortBy === 'stock') {
    return { results: sellersFor([S]), total: 1, page: call.page ?? 1, pages: 1, fallbackLevel: 0, appliedFilters: {} };
  }
  const order = call.sortBy === 'price' && call.order === 'asc' ? PRICE_ORDER : PRODUCT_ORDER;
  return { results: sellersFor(order), total: 2, page: call.page ?? 1, pages: 3, fallbackLevel: 0, appliedFilters: {} };
}

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    getEnterpriseProduct: async () => ({
      product: { _id: 'p1', name: 'MS Square Pipe', images: [], categoryId: 'c1', categoryName: 'Steel' },
      summary: { sellerCount: 3, variantCount: 1, totalPages: 1 },
      availableFacets: { thickness: [2, 3, 4] },
      sellers: sellersFor(PRODUCT_ORDER),
      pagination: { page: 1, limit: 20, total: 2, pages: 1 },
    }),
    getProductFacets: async () => ({
      productId: 'p1',
      facets: {
        thickness: {
          values: [2, 3, 4],
          count: 3,
          metadata: { label: 'Thickness', fieldType: 'number', unit: 'mm', filterable: true },
        },
      },
      totalListings: 3,
    }),
    filterProductListings: async (_id: string, f: Record<string, unknown>) => {
      const call: Call = {
        attributes: f.attributes as Record<string, unknown> | undefined,
        sortBy: f.sortBy as string,
        order: f.order as string,
        page: f.page as number,
      };
      hoisted.calls.push(call);
      const gate = hoisted.gate;
      if (gate && gate(call)) {
        await new Promise<void>((release) => { hoisted.pending.push({ call, release }); });
      }
      if (hoisted.fail && hoisted.fail(call)) throw new Error('listing request failed');
      return responseFor(call);
    },
  };
});

function Harness() {
  // Re-render whenever the router "navigates", exactly as the real App Router would.
  useSyncExternalStore(nav.subscribe, nav.snapshot, nav.snapshot);
  return <EnterpriseProductPage />;
}

const settle = async (ms = 900) => {
  await act(async () => { await new Promise((r) => setTimeout(r, ms)); });
};

/**
 * Mount on the current URL and let the page's own mount request settle before
 * resetting the counters, so later assertions measure only the user's action.
 */
async function mount() {
  const utils = render(<Harness />);
  await waitFor(() => expect(screen.queryByTestId('enterprise-product-page')).toBeTruthy());
  await settle();
  hoisted.calls.length = 0;
  hoisted.replaces.length = 0;
  return utils;
}

/**
 * Wait past DEBOUNCE_MS so the request an interaction scheduled has actually been
 * sent. Asserting the URL alone is not enough: the URL is written immediately while
 * the listing request is debounced by 300 ms.
 */
const afterDebounce = async () => { await settle(500); };
const names = () =>
  Array.from(document.querySelectorAll('[data-testid="seller-name"]')).map((n) => n.textContent);
const clearAllButtons = () => screen.queryAllByTestId('clear-all-filters');

const sortButton = (label: string) =>
  Array.from(document.querySelectorAll('button')).find(
    (b) => b.textContent?.trim() === label && (b.className ?? '').includes('px-3 py-1.5')
  ) as HTMLButtonElement | undefined;

async function clickSort(label: string) {
  const btn = sortButton(label);
  expect(btn, `sort button "${label}"`).toBeTruthy();
  await act(async () => { fireEvent.click(btn as HTMLButtonElement); });
}

async function applyThicknessMin(value = '3') {
  // The facet section starts collapsed; only expand it when the inputs are hidden,
  // so calling this twice does not collapse the section again.
  if (screen.queryAllByTestId('filter-min-thickness').length === 0) {
    const toggles = screen.getAllByTestId('filter-toggle-thickness');
    await act(async () => { fireEvent.click(toggles[0]); });
  }
  const mins = screen.getAllByTestId('filter-min-thickness');
  await act(async () => { fireEvent.change(mins[0], { target: { value } }); });
}

async function clearAll() {
  const btn = clearAllButtons()[0];
  expect(btn, 'Clear All control').toBeTruthy();
  await act(async () => { fireEvent.click(btn); });
}

/** Move to page 2 through the pagination control that only renders for >1 page. */
async function goToPage2() {
  const label = Array.from(document.querySelectorAll('span')).find((s) =>
    /Page\s*\d+\s*of\s*\d+/.test(s.textContent ?? '')
  );
  const container = label?.parentElement as HTMLElement;
  const buttons = container.querySelectorAll('button');
  await act(async () => { fireEvent.click(buttons[buttons.length - 1] as HTMLButtonElement); });
}

/** Simulate a browser Back/Forward: the query changes, the page does not remount. */
async function navigateTo(query: string) {
  hoisted.search = query;
  await act(async () => { nav.emit(); });
  await settle();
}

beforeEach(() => {
  cleanup();
  hoisted.calls.length = 0;
  hoisted.replaces.length = 0;
  hoisted.pending.length = 0;
  hoisted.gate = null;
  hoisted.fail = null;
  hoisted.search = '';
  cachedKey = null;
  cachedParams = null;
});

describe('URL synchronisation', () => {
  it('leaves a clean URL alone: no redundant rewrite on mount, base list shown', async () => {
    render(<Harness />);
    await waitFor(() => expect(screen.queryByTestId('enterprise-product-page')).toBeTruthy());
    await settle();
    // Still one request (the product page's own listing fetch) but no URL write.
    expect(hoisted.replaces).toEqual([]);
    expect(hoisted.search).toBe('');
    expect(names()).toEqual(PRODUCT_ORDER);
  });

  it('hydrates a deep link with thickness, price/ascending and page 2', async () => {
    hoisted.search = 'thickness=3-5&sort=price&order=asc&page=2';
    render(<Harness />);
    await waitFor(() => expect(screen.queryByTestId('enterprise-product-page')).toBeTruthy());
    await settle(1200);
    expect(hoisted.calls[0]).toMatchObject({
      attributes: { thickness: { $gte: 3, $lte: 5 } },
      sortBy: 'price',
      order: 'asc',
      page: 2,
    });
    // The URL already said exactly that, so it is not rewritten.
    expect(hoisted.replaces).toEqual([]);
  });

  it('encodes price/ascending faithfully, so it survives a reload', async () => {
    await mount();
    await clickSort('Price');
    await waitFor(() => expect(hoisted.search).toBe('sort=price&order=asc'));
    expect(hoisted.replaces).toEqual(['/?sort=price&order=asc']);

    // Reload on the written URL: the sort comes back, not the default.
    const written = hoisted.search;
    cleanup();
    hoisted.calls.length = 0;
    hoisted.replaces.length = 0;
    hoisted.search = written;
    render(<Harness />);
    await waitFor(() => expect(screen.queryByTestId('enterprise-product-page')).toBeTruthy());
    await settle(1200);
    expect(hoisted.calls[0]).toMatchObject({ sortBy: 'price', order: 'asc', page: 1 });
    expect(sortButton('Price')?.className).toContain('bg-blue-100');
  });

  it('switches between Price and Stock, writing the URL and fetching once each', async () => {
    await mount();
    await clickSort('Price');
    await waitFor(() => expect(hoisted.search).toBe('sort=price&order=asc'));
    await afterDebounce();
    await clickSort('Stock');
    await waitFor(() => expect(hoisted.search).toBe('sort=stock&order=asc'));
    await afterDebounce();
    expect(hoisted.replaces).toEqual(['/?sort=price&order=asc', '/?sort=stock&order=asc']);
    expect(hoisted.calls.map((c) => `${c.sortBy}/${c.order}`)).toEqual(['price/asc', 'stock/asc']);
  });

  it('keeps page and filter changes in the URL together', async () => {
    await mount();
    await goToPage2();
    await waitFor(() => expect(hoisted.search).toBe('page=2'));
    await afterDebounce();
    expect(hoisted.calls[0]).toMatchObject({ page: 2, attributes: undefined });

    await applyThicknessMin('3');
    await waitFor(() => expect(hoisted.search).toBe('thickness=3-'));
    await afterDebounce();
    expect(hoisted.calls[1]).toMatchObject({ page: 1, attributes: { thickness: { $gte: 3 } } });

    const written = hoisted.search;
    cleanup();
    hoisted.calls.length = 0;
    hoisted.replaces.length = 0;
    hoisted.search = written;
    render(<Harness />);
    await waitFor(() => expect(screen.queryByTestId('enterprise-product-page')).toBeTruthy());
    await settle(1200);
    expect(hoisted.calls[0]).toMatchObject({ page: 1, attributes: { thickness: { $gte: 3 } } });
  });

  it('restores the view on browser Back and Forward', async () => {
    await mount();
    expect(names()).toEqual(PRODUCT_ORDER);

    await clickSort('Price');
    await waitFor(() => expect(hoisted.search).toBe('sort=price&order=asc'));
    await afterDebounce();
    expect(names()).toEqual(PRICE_ORDER);

    // Back to the clean URL.
    await navigateTo('');
    await waitFor(() => expect(hoisted.calls.length).toBe(2));
    expect(hoisted.calls[1]).toMatchObject({ sortBy: 'ranking', order: 'desc', page: 1 });
    await waitFor(() => expect(names()).toEqual(PRODUCT_ORDER));
    expect(sortButton('Best Match')?.className).toContain('bg-blue-100');

    // Forward again to the sorted URL.
    await navigateTo('sort=price&order=asc');
    await waitFor(() => expect(hoisted.calls.length).toBe(3));
    expect(hoisted.calls[2]).toMatchObject({ sortBy: 'price', order: 'asc' });
    await waitFor(() => expect(names()).toEqual(PRICE_ORDER));
    expect(sortButton('Price')?.className).toContain('bg-blue-100');
  });

  it('a navigation into a different view does not rewrite the URL it landed on', async () => {
    // Entering the page from a filter link: the destination URL must be preserved.
    await mount();
    hoisted.replaces.length = 0;
    await navigateTo('thickness=2-4&sort=stock&order=desc&page=3');
    await waitFor(() => expect(hoisted.calls.length).toBeGreaterThan(0));
    const landed = hoisted.calls.find((c) => c.page === 3);
    expect(landed).toMatchObject({
      attributes: { thickness: { $gte: 2, $lte: 4 } },
      sortBy: 'stock',
      order: 'desc',
      page: 3,
    });
    expect(hoisted.replaces).toEqual([]);
    expect(hoisted.search).toBe('thickness=2-4&sort=stock&order=desc&page=3');
  });

  it('an equivalent URL with parameters in another order is not rewritten', async () => {
    // ?page=2&sort=price&order=asc means the same view as ?sort=price&order=asc&page=2.
    hoisted.search = 'page=2&sort=price&order=asc';
    render(<Harness />);
    await waitFor(() => expect(screen.queryByTestId('enterprise-product-page')).toBeTruthy());
    await settle(1200);
    expect(hoisted.replaces).toEqual([]);
    expect(hoisted.calls[0]).toMatchObject({ sortBy: 'price', order: 'asc', page: 2 });
  });
});

describe('Clear All', () => {
  it('removes the filters from the URL and restores the base list', async () => {
    await mount();
    await applyThicknessMin('3');
    await waitFor(() => expect(hoisted.search).toBe('thickness=3-'));
    await waitFor(() => expect(names()).toEqual([Z]));

    await clearAll();
    await waitFor(() => expect(hoisted.search).toBe(''));
    await afterDebounce();
    await waitFor(() => expect(names()).toEqual(PRODUCT_ORDER));
    // The base list must be requested again with no attributes, not merely re-rendered.
    expect(hoisted.calls.some((c) => c.attributes === undefined)).toBe(true);
    expect(clearAllButtons().length).toBe(0);
  });

  it('restores the base list when the sort is not the default, and keeps the sort', async () => {
    await mount();
    await applyThicknessMin('3');
    await waitFor(() => expect(names()).toEqual([Z]));
    await clickSort('Price');
    await waitFor(() => expect(hoisted.search).toBe('thickness=3-&sort=price&order=asc'));

    await clearAll();
    await waitFor(() => expect(hoisted.search).toBe('sort=price&order=asc'));
    await afterDebounce();
    await waitFor(() => expect(names()).toEqual(PRICE_ORDER));
    expect(hoisted.calls.some((c) => c.attributes === undefined)).toBe(true);
  });
});

describe('Filter response race', () => {
  it('an older filtered reply cannot overwrite Clear All', async () => {
    await mount();
    expect(names()).toEqual(PRODUCT_ORDER);

    // Hold the next narrowed request so its reply can land late.
    hoisted.gate = (call) => Object.keys(call.attributes ?? {}).length > 0;
    await applyThicknessMin('3');
    await settle(700);
    expect(hoisted.pending.length).toBe(1);

    // The user clears the filters while that reply is still in flight.
    await clearAll();
    await waitFor(() => expect(hoisted.search).toBe(''));
    await waitFor(() => expect(names()).toEqual(PRODUCT_ORDER));

    // The superseded reply now lands. It must be ignored entirely.
    await act(async () => { hoisted.pending[0].release(); });
    await settle(400);

    expect(names()).toEqual(PRODUCT_ORDER);
    expect(hoisted.search).toBe('');
    expect(hoisted.replaces[hoisted.replaces.length - 1]).toBe('/');
  });

  it('a cancelled request cannot rewrite the URL', async () => {
    await mount();
    hoisted.gate = () => true;
    await applyThicknessMin('3');
    await settle(700);
    const urlsBefore = hoisted.replaces.length;

    // Move to another view before the reply lands: the request is superseded.
    await clickSort('Stock');
    await settle(100);
    const urlsAfterNavigation = hoisted.replaces.slice();

    await act(async () => { hoisted.pending[0].release(); });
    await settle(400);
    await act(async () => { hoisted.pending[hoisted.pending.length - 1].release(); });
    await settle(400);

    expect(hoisted.replaces.slice(0, urlsBefore + 1)).toEqual(urlsAfterNavigation);
    // Changing the sort keeps the filter the user applied; what must not happen is the
    // abandoned reply writing anything of its own.
    expect(hoisted.search).toBe('thickness=3-&sort=stock&order=asc');
    expect(hoisted.replaces[hoisted.replaces.length - 1]).toBe('/?thickness=3-&sort=stock&order=asc');
  });

  it('rapid filter changes are coalesced, so only the latest is fetched and shown', async () => {
    await mount();

    // Two changes inside the debounce window: the panel's facet inputs are still
    // rendered, and the first (cancelled) timer must never produce a request.
    await applyThicknessMin('2');
    await applyThicknessMin('4');
    await afterDebounce();

    expect(hoisted.calls.length).toBe(1);
    expect(hoisted.calls[0]).toMatchObject({ attributes: { thickness: { $gte: 4 } }, page: 1 });
    expect(hoisted.search).toBe('thickness=4-');
    expect(names()).toEqual([Z]);
  });

  it('of two superseded replies only the latest may be displayed', async () => {
    await mount();
    hoisted.gate = () => true; // hold both listing replies

    // Sort controls stay available while listings load, so two requests can overlap.
    await clickSort('Price');
    await settle(500);
    await clickSort('Stock');
    await settle(500);
    expect(hoisted.pending.length).toBe(2);
    expect(hoisted.pending.map((p) => p.call.sortBy)).toEqual(['price', 'stock']);

    // Release newer then older: the older reply lands LAST and must still lose.
    await act(async () => { hoisted.pending[1].release(); });
    await settle(300);
    expect(names()).toEqual([S]);

    await act(async () => { hoisted.pending[0].release(); });
    await settle(300);
    expect(names()).toEqual([S]);
    expect(hoisted.search).toBe('sort=stock&order=asc');
  });

  it('reports a failed listing request instead of silently showing old data', async () => {
    await mount();
    hoisted.fail = () => true;
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    await applyThicknessMin('3');
    await waitFor(() => expect(screen.queryByTestId('empty-state-error')).toBeTruthy());
    expect(hoisted.replaces).toEqual(['/?thickness=3-']);
    errorSpy.mockRestore();
  });

  it('does not display stale listings when the newer filter request fails', async () => {
    await mount();
    // The base view has already loaded successfully and is on screen.
    expect(names()).toEqual(PRODUCT_ORDER);

    // Now every later request fails: the narrowed view never arrives.
    hoisted.fail = (call) => Object.keys(call.attributes ?? {}).length > 0;
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    await applyThicknessMin('3');
    // Wait on the failed REQUEST itself, so this assertion does not depend on how
    // the failure is rendered - only on what is presented as the current result.
    await waitFor(() =>
      expect(
        hoisted.calls.some((c) => Object.keys(c.attributes ?? {}).length > 0)
      ).toBe(true)
    );
    await settle(500);

    // The listings held in state belong to the PREVIOUS view, so none of them may
    // be presented as the result of the current URL's filters.
    expect(names()).toEqual([]);
    await waitFor(() => expect(screen.queryByTestId('listings-error')).toBeTruthy());
    expect(screen.queryByTestId('listings-error-context')).toBeTruthy();
    expect(screen.queryByTestId('sellers-count-unavailable')).toBeTruthy();
    // The error keeps its own recovery control.
    expect(screen.getByTestId('empty-state-error')).toBeTruthy();

    // ...and the URL is unaffected: the failure cannot corrupt it.
    expect(hoisted.replaces).toEqual(['/?thickness=3-']);
    errorSpy.mockRestore();
  });

  it('shows listings again once a later request for the same view succeeds', async () => {
    await mount();
    hoisted.fail = (call) => Object.keys(call.attributes ?? {}).length > 0;
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    await applyThicknessMin('3');
    await waitFor(() => expect(screen.queryByTestId('listings-error')).toBeTruthy());

    // Stop failing and ask for a different view: the error clears and results return.
    hoisted.fail = null;
    await clickSort('Stock');
    await waitFor(() => expect(screen.queryByTestId('listings-error')).toBeNull());
    await waitFor(() => expect(names().length).toBeGreaterThan(0));
    errorSpy.mockRestore();
  });

  it('clears the spinner when a request is superseded rather than answered', async () => {
    await mount();
    hoisted.gate = () => true;
    await applyThicknessMin('3');
    await settle(700);
    // A superseded request must not leave the page stuck in its loading state.
    await clickSort('Stock');
    await settle(400);
    await act(async () => { hoisted.pending[hoisted.pending.length - 1].release(); });
    await settle(500);
    // The listings area is interactive again: Clear All still works.
    expect(names().length).toBeGreaterThan(0);
  });
});
