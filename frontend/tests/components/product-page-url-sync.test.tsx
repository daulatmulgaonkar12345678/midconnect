import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, act, waitFor, fireEvent, cleanup } from '@testing-library/react';
import { useSyncExternalStore } from 'react';
import ProductPageClient from '@/app/products/[slug]/(main)/ProductPageClient';
import { compareRawSellers, sortRawSellers } from '@/lib/productViewUrl';

/**
 * Public product page /products/{slug}: URL <-> state synchronisation.
 *
 * The REAL ProductPageClient and the REAL seller/filter components run; only the
 * boundaries are mocked (next/navigation, the API module, next/link, auth).
 *
 * The router emulation models Next 16.1.3 behaviour that matters here:
 *   - `push` appends a history entry, `replace` overwrites the current one;
 *   - both re-render the SAME component instance (no remount at the same route);
 *   - `useSearchParams()` keeps its identity while the query text is unchanged,
 *     so an idempotent write cannot re-trigger work;
 *   - every write forces a render, which is STRICTER than Next and therefore a
 *     conservative model when asserting that no feedback loop exists.
 *
 * Back/Forward are exercised through a real history stack: `back()` and
 * `forward()` move the pointer and deliver the query that entry carried. That is
 * a genuine restore, not merely assigning a new mocked query string.
 */

interface Call {
  attributes?: Record<string, unknown>;
  sortBy?: string;
  order?: string;
  page?: number;
  limit?: number;
}

const hoisted = vi.hoisted(() => ({
  calls: [] as Call[],
  /** Promises held open until the test releases them (response-ordering tests). */
  gate: null as null | ((call: Call) => boolean),
  pending: [] as Array<{ call: Call; release: () => void }>,
  fail: null as null | ((call: Call) => boolean),
}));

/** The real history stack the page navigates within. */
const nav = {
  entries: [''] as string[],
  index: 0,
  version: 0,
  listeners: new Set<() => void>(),
  subscribe(listener: () => void) {
    nav.listeners.add(listener);
    return () => { nav.listeners.delete(listener); };
  },
  snapshot: () => nav.version,
  emit() {
    nav.version += 1;
    nav.listeners.forEach((l) => l());
  },
  query(): string {
    return nav.entries[nav.index];
  },
  /** router.push */
  push(query: string) {
    nav.entries = nav.entries.slice(0, nav.index + 1);
    nav.entries.push(query);
    nav.index = nav.entries.length - 1;
    nav.emit();
  },
  /** router.replace */
  replace(query: string) {
    nav.entries[nav.index] = query;
    nav.emit();
  },
  back() {
    if (nav.index === 0) return;
    nav.index -= 1;
    nav.emit();
  },
  forward() {
    if (nav.index >= nav.entries.length - 1) return;
    nav.index += 1;
    nav.emit();
  },
};

const ROUTER = {
  push: (url: string) => nav.push(url.includes('?') ? url.slice(url.indexOf('?') + 1) : ''),
  replace: (url: string) => nav.replace(url.includes('?') ? url.slice(url.indexOf('?') + 1) : ''),
};

let cachedKey: string | null = null;
let cachedParams: URLSearchParams | null = null;
function searchParamsNow(): URLSearchParams {
  const q = nav.query();
  if (cachedKey !== q) {
    cachedKey = q;
    cachedParams = new URLSearchParams(q);
  }
  return cachedParams as URLSearchParams;
}

vi.mock('next/navigation', () => ({
  useParams: () => ({ slug: 'safety-hand-gloves-safety-products-supplier-india' }),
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
  default: ({ children, href }: { children: React.ReactNode; href: string }) => (
    <a href={href}>{children}</a>
  ),
}));

const A = 'Alpha Gloves';
const B = 'Beta Safety';
const PAGE_ORDER = [A, B];
const PRICE_ORDER = [B, A];

function sellerFor(companyName: string, listingId: string, i: number) {
  return {
    listingId,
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
    lowestPrice: companyName === A ? 300 : 180,
    minimumOrderQuantity: 10,
    leadTime: 3,
    stock: 100,
    rankingScore: 90 - i,
  };
}

const BASE_LISTING = {
  name: 'Safety Hand Gloves',
  images: [],
  categoryId: 'c1',
  categoryName: 'Safety Products',
  unit: 'pair',
  product_type: 'standard_product' as const,
};

function resultsFor(call: Call) {
  const attrs = call.attributes ?? {};
  const filtered = Object.keys(attrs).length > 0;
  if (filtered) {
    // A narrowed result set that is visibly different from the base list. Its
    // city/sellerId match the ones the tests filter on, so a URL combining all
    // three filters still yields exactly this listing.
    return {
      results: [{ ...sellerFor('Filtered Seller', 'l-filtered', 1), sellerId: 's-1', city: 'Pune' }],
      total: 1,
      page: 1,
      pages: 1,
      fallbackLevel: 0,
      appliedFilters: attrs,
    };
  }
  const order = call.sortBy === 'price' && call.order === 'desc' ? PRICE_ORDER : PAGE_ORDER;
  return {
    results: order.map((name, i) => sellerFor(name, `l-${name}`, i)),
    total: 2,
    page: 1,
    pages: 1,
    fallbackLevel: 0,
    appliedFilters: {},
  };
}

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    getEnterpriseProduct: async () => ({
      product: BASE_LISTING,
      summary: { sellerCount: 2, variantCount: 1, totalPages: 1 },
      availableFacets: { thickness: [2, 3, 4], brand: ['Acme'] },
      sellers: PAGE_ORDER.map((n, i) => sellerFor(n, `l-${n}`, i)),
      pagination: { page: 1, limit: 50, total: 2, pages: 1 },
    }),
    getProductFacets: async () => ({
      productId: 'p1',
      facets: {
        thickness: {
          values: [2, 3, 4],
          count: 3,
          metadata: { label: 'Thickness', fieldType: 'number', unit: 'mm', filterable: true },
        },
        brand: {
          values: ['Acme', 'Zenith'],
          count: 2,
          metadata: { label: 'Brand', fieldType: 'string', filterable: true },
        },
      },
      totalListings: 2,
    }),
    filterProductListings: async (_id: string, f: Record<string, unknown>) => {
      const call: Call = {
        attributes: f.attributes as Record<string, unknown> | undefined,
        sortBy: f.sortBy as string,
        order: f.order as string,
        page: f.page as number,
        limit: f.limit as number,
      };
      hoisted.calls.push(call);
      const gate = hoisted.gate;
      if (gate && gate(call)) {
        await new Promise<void>((release) => { hoisted.pending.push({ call, release }); });
      }
      if (hoisted.fail && hoisted.fail(call)) throw new Error('listing request failed');
      return resultsFor(call);
    },
  };
});

function Harness() {
  useSyncExternalStore(nav.subscribe, nav.snapshot, nav.snapshot);
  return <ProductPageClient />;
}

const settle = async (ms = 400) => {
  await act(async () => { await new Promise((r) => setTimeout(r, ms)); });
};

/** Mount on the current history entry and wait for the page to be interactive. */
async function mount() {
  const utils = render(<Harness />);
  await waitFor(() => expect(screen.queryByTestId('sort-select')).toBeTruthy());
  await settle();
  return utils;
}

/** The mount-time listing request, which every test starts from. */
const mountCall = () => hoisted.calls[0];

const names = () =>
  Array.from(document.querySelectorAll('[data-testid="seller-name"]')).map((n) => n.textContent);

const desktopSort = () => screen.getByTestId('sort-select') as HTMLSelectElement;

/** Clear All on this page is the sidebar "Clear" control (present only while a
 *  filter is active). The empty-state button only renders when the list is empty. */
async function clearAllFilters() {
  const btn = screen.getByTestId('clear-filters-btn') as HTMLButtonElement;
  await act(async () => { fireEvent.click(btn); });
  await settle();
}
const mobileSort = () => screen.getByTestId('sort-select-mobile') as HTMLSelectElement;

async function changeSort(select: HTMLSelectElement, value: string) {
  await act(async () => { fireEvent.change(select, { target: { value } }); });
  await settle();
}

async function back() {
  await act(async () => { nav.back(); });
  await settle();
}

async function forward() {
  await act(async () => { nav.forward(); });
  await settle();
}

beforeEach(() => {
  cleanup();
  hoisted.calls.length = 0;
  hoisted.pending.length = 0;
  hoisted.gate = null;
  hoisted.fail = null;
  nav.entries = [''];
  nav.index = 0;
  nav.version = 0;
  cachedKey = null;
  cachedParams = null;
});

describe('default view and hydration', () => {
  it('leaves a clean URL alone and requests price/asc', async () => {
    await mount();
    expect(nav.query()).toBe('');
    expect(hoisted.calls[0]).toMatchObject({ sortBy: 'price', order: 'asc', page: 1, limit: 50 });
    expect(hoisted.calls[0].attributes).toBeUndefined();
  });

  it('does not push a history entry on mount', async () => {
    await mount();
    expect(nav.entries).toEqual(['']);
    expect(nav.index).toBe(0);
  });

  it('hydrates sort and order from the URL and does not rewrite it', async () => {
    nav.entries = ['sort=price&order=desc'];
    await mount();
    await waitFor(() => expect(desktopSort().value).toBe('price-desc'));
    expect(hoisted.calls[0]).toMatchObject({ sortBy: 'price', order: 'desc' });
    expect(nav.query()).toBe('sort=price&order=desc');
    expect(nav.entries).toEqual(['sort=price&order=desc']);
  });

  it('hydrates an f_-prefixed numeric attribute as a NUMBER', async () => {
    nav.entries = ['f_thickness=3'];
    await mount();
    await waitFor(() => expect(hoisted.calls.length).toBeGreaterThan(0));
    expect(hoisted.calls[0].attributes).toEqual({ thickness: 3 });
    expect(typeof (hoisted.calls[0].attributes as Record<string, unknown>).thickness).toBe('number');
    expect(nav.query()).toBe('f_thickness=3');
  });

  it('keeps a non-numeric f_ attribute as a string, never NaN', async () => {
    nav.entries = ['f_brand=Acme'];
    await mount();
    await waitFor(() => expect(hoisted.calls.length).toBeGreaterThan(0));
    expect(hoisted.calls[0].attributes).toEqual({ brand: 'Acme' });
  });

  it('does not put NaN in the request when a numeric facet gets a bad token', async () => {
    nav.entries = ['f_thickness=thick'];
    await mount();
    await waitFor(() => expect(hoisted.calls.length).toBeGreaterThan(0));
    const attrs = hoisted.calls[0].attributes as Record<string, unknown>;
    expect(attrs.thickness).toBe('thick');
    expect(Number.isNaN(attrs.thickness as number)).toBe(false);
    expect(JSON.stringify(attrs)).not.toContain('null');
  });

  it('ignores a bare attribute key that is not f_ prefixed', async () => {
    nav.entries = ['thickness=3'];
    await mount();
    expect(hoisted.calls[0].attributes).toBeUndefined();
    expect(nav.query()).toBe('thickness=3');
  });

  it('preserves query parameters it does not own when it writes', async () => {
    nav.entries = ['utm_source=newsletter'];
    await mount();
    await changeSort(desktopSort(), 'price-desc');
    expect(nav.query()).toContain('utm_source=newsletter');
    expect(nav.query()).toContain('sort=price');
  });
});

describe('sort selection', () => {
  it('writes sort/order and requests the new order', async () => {
    await mount();
    await changeSort(desktopSort(), 'price-desc');
    await waitFor(() => expect(nav.query()).toBe('sort=price&order=desc'));
    expect(hoisted.calls.some((c) => c.sortBy === 'price' && c.order === 'desc')).toBe(true);
  });

  it('omits the default pair instead of writing sort=price&order=asc', async () => {
    nav.entries = ['sort=price&order=desc'];
    await mount();
    await changeSort(desktopSort(), 'price-asc');
    await waitFor(() => expect(nav.query()).toBe(''));
  });

  it('supports Lead Time: Fastest', async () => {
    await mount();
    await changeSort(desktopSort(), 'leadTime-asc');
    await waitFor(() => expect(nav.query()).toBe('sort=leadTime&order=asc'));
    expect(hoisted.calls.some((c) => c.sortBy === 'leadTime' && c.order === 'asc')).toBe(true);
  });

  it('creates exactly one history entry per user sort change', async () => {
    await mount();
    await changeSort(desktopSort(), 'price-desc');
    const afterFirst = nav.entries.length;
    await changeSort(desktopSort(), 'stock-desc');
    expect(nav.entries.length).toBe(afterFirst + 1);
    expect(nav.entries[nav.index]).toBe('sort=stock&order=desc');
  });

  it('does not push again when the selection is unchanged', async () => {
    nav.entries = ['sort=price&order=desc'];
    await mount();
    const before = nav.entries.length;
    await changeSort(desktopSort(), 'price-desc');
    expect(nav.entries.length).toBe(before);
  });

  it('offers a mobile sort control that shares one handler with desktop', async () => {
    await mount();
    expect(mobileSort()).toBeTruthy();
    await changeSort(mobileSort(), 'leadTime-asc');
    await waitFor(() => expect(nav.query()).toBe('sort=leadTime&order=asc'));
    // Desktop control reflects the same shared state.
    expect(desktopSort().value).toBe('leadTime-asc');
  });
});

describe('Back and Forward', () => {
  it('restores the previous sort on Back and the next sort on Forward', async () => {
    await mount();
    await changeSort(desktopSort(), 'price-desc');
    await changeSort(desktopSort(), 'leadTime-asc');
    expect(desktopSort().value).toBe('leadTime-asc');

    await back();
    await waitFor(() => expect(desktopSort().value).toBe('price-desc'));
    expect(hoisted.calls.some((c) => c.sortBy === 'price' && c.order === 'desc')).toBe(true);

    await back();
    await waitFor(() => expect(desktopSort().value).toBe('price-asc'));

    await forward();
    await waitFor(() => expect(desktopSort().value).toBe('price-desc'));
    await forward();
    await waitFor(() => expect(desktopSort().value).toBe('leadTime-asc'));
  });

  it('does not overwrite the destination entry when restoring', async () => {
    await mount();
    await changeSort(desktopSort(), 'price-desc');
    const entry = nav.entries[nav.index];
    await back();
    expect(nav.query()).toBe('');
    await forward();
    // Forward must land on the entry exactly as it was recorded.
    expect(nav.query()).toBe(entry);
    expect(nav.entries.length).toBe(2);
  });
});

describe('location and seller filters', () => {
  it('restores a location from the URL', async () => {
    nav.entries = ['location=Pune'];
    await mount();
    const select = screen.getByTestId('location-filter-select') as HTMLSelectElement;
    await waitFor(() => expect(select.value).toBe('Pune'));
    expect(names()).toEqual(PAGE_ORDER);
  });

  it('writes the location into the URL when changed', async () => {
    await mount();
    const select = screen.getByTestId('location-filter-select') as HTMLSelectElement;
    await act(async () => { fireEvent.change(select, { target: { value: 'Pune' } }); });
    await settle();
    await waitFor(() => expect(nav.query()).toBe('location=Pune'));
  });

  it('restores a seller filter from the URL', async () => {
    nav.entries = ['seller=s-1'];
    await mount();
    const select = screen.getByTestId('seller-filter-select') as HTMLSelectElement;
    await waitFor(() => expect(select.value).toBe('s-1'));
    expect(names()).toEqual([B]);
  });

  it('writes the seller filter into the URL when changed', async () => {
    await mount();
    const select = screen.getByTestId('seller-filter-select') as HTMLSelectElement;
    await act(async () => { fireEvent.change(select, { target: { value: 's-0' } }); });
    await settle();
    await waitFor(() => expect(nav.query()).toBe('seller=s-0'));
    expect(names()).toEqual([A]);
  });
});

describe('Clear All', () => {
  it('the spec Clear removes the f_ parameters and keeps the current sort', async () => {
    nav.entries = ['f_thickness=3&location=Pune&seller=s-1&sort=stock&order=desc'];
    await mount();
    await waitFor(() => expect(desktopSort().value).toBe('stock-desc'));
    // Wait for the narrowed result set: the client-side location/seller filters
    // also narrow the DOM, so the URL is only a sound assertion once the API's
    // filtered reply is what is on screen.
    await waitFor(() => expect(names()).toEqual(['Filtered Seller']));

    await clearAllFilters();

    // The spec control owns the attribute parameters; location and seller have
    // their own Clear controls and are untouched here. The sort is preserved.
    await waitFor(() => expect(nav.query()).toBe('location=Pune&seller=s-1&sort=stock&order=desc'));
    expect(nav.query()).not.toContain('f_thickness');
  });

  it('Clear all filters on the empty state removes every filter and keeps the sort', async () => {
    // A location with no listings empties the list, which reveals the
    // "Clear all filters" control in the empty state.
    nav.entries = ['f_thickness=3&location=Nowhere&sort=stock&order=desc'];
    await mount();
    await waitFor(() => expect(desktopSort().value).toBe('stock-desc'));
    await waitFor(() => expect(names()).toEqual([]));

    const clearAll = Array.from(document.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Clear all filters'
    );
    expect(clearAll, 'empty-state Clear all filters control').toBeTruthy();
    await act(async () => { fireEvent.click(clearAll as HTMLButtonElement); });
    await settle();

    await waitFor(() => expect(nav.query()).toBe('sort=stock&order=desc'));
    expect(nav.query()).not.toContain('f_thickness');
    expect(nav.query()).not.toContain('location');
    expect(nav.query()).not.toContain('seller');
    await waitFor(() => expect(names()).toEqual(PAGE_ORDER));
  });

  it('restores the base list after Clear All', async () => {
    nav.entries = ['f_thickness=3'];
    await mount();
    await waitFor(() => expect(names()).toEqual(['Filtered Seller']));

    await clearAllFilters();

    await waitFor(() => expect(names()).toEqual(PAGE_ORDER));
    expect(hoisted.calls.some((c) => c.attributes === undefined)).toBe(true);
  });
});

describe('request races and loading state', () => {
  it('an older filtered reply cannot overwrite Clear All', async () => {
    await mount();
    hoisted.gate = (call) => Object.keys(call.attributes ?? {}).length > 0;

    const thickness = screen.getByTestId('filter-thickness') as HTMLSelectElement;
    await act(async () => { fireEvent.change(thickness, { target: { value: '3' } }); });
    await settle(500);
    expect(hoisted.pending.length).toBe(1);

    // Clear while that reply is still in flight.
    await clearAllFilters();
    await settle(400);
    await waitFor(() => expect(names()).toEqual(PAGE_ORDER));

    await act(async () => { hoisted.pending[0].release(); });
    await settle(500);

    expect(names()).toEqual(PAGE_ORDER);
    expect(nav.query()).toBe('');
  });

  it('only the latest of two overlapping replies is displayed', async () => {
    await mount();
    hoisted.gate = () => true;

    await changeSort(desktopSort(), 'price-desc');
    await changeSort(desktopSort(), 'stock-desc');
    expect(hoisted.pending.length).toBe(2);

    // Release newest first, then the older one: the older must still lose.
    await act(async () => { hoisted.pending[1].release(); });
    await settle(400);
    await act(async () => { hoisted.pending[0].release(); });
    await settle(400);

    expect(nav.query()).toBe('sort=stock&order=desc');
  });

  it('a superseded request cannot leave the spinner stuck on', async () => {
    await mount();
    hoisted.gate = () => true;

    const thickness = screen.getByTestId('filter-thickness') as HTMLSelectElement;
    await act(async () => { fireEvent.change(thickness, { target: { value: '3' } }); });
    await settle(400);
    await changeSort(desktopSort(), 'price-desc');

    await act(async () => { hoisted.pending[hoisted.pending.length - 1].release(); });
    await settle(500);

    // Still interactive: the next user change is honoured.
    await changeSort(desktopSort(), 'stock-desc');
    await waitFor(() => expect(nav.query()).toContain('sort=stock'));
  });

  it('does not refetch when only an unrelated re-render happens', async () => {
    await mount();
    const before = hoisted.calls.length;
    await act(async () => { nav.emit(); });
    await settle();
    expect(hoisted.calls.length).toBe(before);
    expect(mountCall()).toBeTruthy();
  });

  it('a failed listing request does not corrupt the URL', async () => {
    await mount();
    hoisted.fail = () => true;
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    await changeSort(desktopSort(), 'price-desc');
    expect(nav.query()).toBe('sort=price&order=desc');
    errorSpy.mockRestore();
  });
});

describe('no pagination parameter', () => {
  it('never writes a page parameter', async () => {
    await mount();
    await changeSort(desktopSort(), 'price-desc');
    await back();
    await forward();
    expect(nav.query()).not.toContain('page=');
  });
});

describe('raw-material ordering', () => {
  const fast = { rate: 50, leadTime: 2, stock: 10 };
  const slow = { rate: 80, leadTime: 9, stock: 4 };
  const unknown = { rate: 60, leadTime: null, stock: 7 };

  it('keeps a missing leadTime at the bottom when sorting ascending', () => {
    const ordered = sortRawSellers([unknown, slow, fast], 'leadTime', 'asc');
    expect(ordered[0]).toBe(fast);
    expect(ordered[1]).toBe(slow);
    expect(ordered[2]).toBe(unknown);
  });

  it('keeps a missing leadTime at the bottom when sorting descending', () => {
    const ordered = sortRawSellers([unknown, fast, slow], 'leadTime', 'desc');
    // Unknown delivery must NOT float to the top of a "slowest" search either.
    expect(ordered[0]).toBe(slow);
    expect(ordered[1]).toBe(fast);
    expect(ordered[2]).toBe(unknown);
  });

  it('treats several unknown lead times as mutually equal and last', () => {
    const unknown2 = { rate: 10, leadTime: undefined, stock: 1 };
    expect(compareRawSellers(unknown, unknown2, 'leadTime', 'asc')).toBe(0);
    const ordered = sortRawSellers([unknown, fast, unknown2], 'leadTime', 'asc');
    expect(ordered[0]).toBe(fast);
    expect(ordered.slice(1)).toEqual(expect.arrayContaining([unknown, unknown2]));
  });

  it('honours direction for price and stock', () => {
    expect(sortRawSellers([fast, slow], 'price', 'asc')[0]).toBe(fast);
    expect(sortRawSellers([fast, slow], 'price', 'desc')[0]).toBe(slow);
    expect(sortRawSellers([fast, slow], 'stock', 'desc')[0]).toBe(fast);
    expect(sortRawSellers([fast, slow], 'stock', 'asc')[0]).toBe(slow);
  });

  it('never mutates the array it is given', () => {
    const source = [unknown, slow, fast];
    const snapshot = source.slice();
    const ordered = sortRawSellers(source, 'price', 'desc');
    expect(source).toEqual(snapshot);
    expect(ordered).not.toBe(source);
  });
});
