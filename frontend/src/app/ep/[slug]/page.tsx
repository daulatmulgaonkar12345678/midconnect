'use client';

import { useState, useEffect, useCallback, useMemo } from 'react';
import { useParams, useSearchParams, useRouter } from 'next/navigation';
import Link from 'next/link';
import { 
  Loader2, 
  Package, 
  Filter, 
  ArrowLeft, 
  ArrowUpDown,
  LayoutGrid,
  List,
  ChevronLeft,
  ChevronRight
} from 'lucide-react';

import { 
  getEnterpriseProduct, 
  getProductFacets, 
  filterProductListings,
  type EnterpriseProductResponse,
  type ProductFacetsResponse,
  type FilterResponse,
  type EnterpriseProductSeller
} from '@/lib/api';

import {
  IdentityBlock,
  FilterPanel,
  SellerCard,
  ComparisonTable,
  MobileFilterDrawer,
  EmptyState,
  InquiryModal,
  FloatingCompareBar
} from '@/components/enterprise';

const DEBOUNCE_MS = 300;
const MAX_COMPARE = 3;
const PAGE_SIZE = 20;

type SortOption = 'price' | 'leadTime' | 'stock' | 'updatedAt' | 'ranking';
type SortOrder = 'asc' | 'desc';

/**
 * The default view is the one the URL leaves implicit: newest-style ranking, no
 * filter, first page. Initial state, URL hydration, the encode/decode pair and the
 * base-list test all read these two constants, so they cannot disagree again.
 */
const DEFAULT_SORT: SortOption = 'ranking';
const DEFAULT_ORDER: SortOrder = 'desc';
const SORT_OPTIONS: SortOption[] = ['ranking', 'price', 'leadTime', 'stock', 'updatedAt'];
const RESERVED_QUERY_KEYS = ['page', 'sort', 'order'];

/** The complete, serialisable description of what the page is showing. */
interface View {
  filters: Record<string, unknown>;
  sortBy: SortOption;
  sortOrder: SortOrder;
  page: number;
}

/**
 * One filter value as a query-string token. A range keeps the original `min-max`
 * form, with an empty side meaning "unbounded"; objects that are not ranges are
 * not representable on the URL and are skipped, as before.
 */
function encodeFilterValue(value: unknown): string | null {
  if (typeof value === 'object' && value !== null) {
    const range = value as Record<string, number>;
    if (range.$gte !== undefined || range.$lte !== undefined) {
      return `${range.$gte ?? ''}-${range.$lte ?? ''}`;
    }
    return null;
  }
  if (value === null || value === undefined) return null;
  return String(value);
}

/**
 * The canonical query string for a view. Keys are sorted so the encoding is
 * deterministic, and the default sort is left out because it is what the URL
 * implies when nothing is present - which keeps a freshly opened page on the
 * clean URL it arrived with instead of rewriting it.
 */
function encodeQuery(view: View): string {
  const params = new URLSearchParams();
  Object.keys(view.filters)
    .sort()
    .forEach((key) => {
      const token = encodeFilterValue(view.filters[key]);
      if (token !== null) params.set(key, token);
    });
  if (view.page > 1) params.set('page', String(view.page));
  if (view.sortBy !== DEFAULT_SORT || view.sortOrder !== DEFAULT_ORDER) {
    params.set('sort', view.sortBy);
    params.set('order', view.sortOrder);
  }
  return params.toString();
}

/**
 * The inverse of encodeQuery. An empty range side is parsed as "unbounded"
 * rather than as zero: `thickness=3-` must mean `>= 3`, and it round-trips.
 */
function parseFiltersFromQuery(searchParams: URLSearchParams): Record<string, unknown> {
  const filters: Record<string, unknown> = {};
  searchParams.forEach((value, key) => {
    if (RESERVED_QUERY_KEYS.includes(key)) return;
    if (value.includes('-')) {
      const [rawMin, rawMax] = value.split('-');
      const min = rawMin === '' ? Number.NaN : Number(rawMin);
      const max = rawMax === '' ? Number.NaN : Number(rawMax);
      const range: Record<string, number> = {};
      if (!Number.isNaN(min)) range.$gte = min;
      if (!Number.isNaN(max)) range.$lte = max;
      if (Object.keys(range).length > 0) filters[key] = range;
      return;
    }
    filters[key] = Number.isNaN(Number(value)) ? value : Number(value);
  });
  return filters;
}

function viewFromQuery(searchParams: URLSearchParams): View {
  const sort = searchParams.get('sort') as SortOption | null;
  const order = searchParams.get('order') as SortOrder | null;
  const page = Number(searchParams.get('page'));
  return {
    filters: parseFiltersFromQuery(searchParams),
    sortBy: sort && SORT_OPTIONS.includes(sort) ? sort : DEFAULT_SORT,
    sortOrder: order === 'asc' || order === 'desc' ? order : DEFAULT_ORDER,
    page: Number.isFinite(page) && page > 1 ? Math.floor(page) : 1,
  };
}

/** Two views are the same when they encode to the same query. */
const sameView = (a: View, b: View): boolean => encodeQuery(a) === encodeQuery(b);

/** Semantic query comparison: `?a=1&b=2` equals `?b=2&a=1`. */
function sameQuery(a: string, b: string): boolean {
  if (a === b) return true;
  const left = [...new URLSearchParams(a).entries()].sort().map(String);
  const right = [...new URLSearchParams(b).entries()].sort().map(String);
  return left.length === right.length && left.every((entry, index) => entry === right[index]);
}

export default function EnterpriseProductPage() {
  const params = useParams();
  const searchParams = useSearchParams();
  const router = useRouter();

  const productId = params?.slug as string;

  // Data states
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [productData, setProductData] = useState<EnterpriseProductResponse | null>(null);
  const [facetsData, setFacetsData] = useState<ProductFacetsResponse | null>(null);
  const [filterResults, setFilterResults] = useState<FilterResponse | null>(null);
  const [filterError, setFilterError] = useState<string | null>(null);
  // Which view's request is in flight. Only the newest request may write it, so it
  // doubles as the guard that keeps an older reply from touching the spinner.
  const [inflightKey, setInflightKey] = useState<string | null>(null);

  // UI states
  const [mobileFilterOpen, setMobileFilterOpen] = useState(false);
  const [compareSelected, setCompareSelected] = useState<Set<string>>(new Set());
  const [showComparison, setShowComparison] = useState(false);
  const [inquirySeller, setInquirySeller] = useState<EnterpriseProductSeller | null>(null);

  // Filter, sort and page live in one object: a URL navigation can hand the page a
  // whole view, and every consumer below reads them through the same names as before.
  const [view, setView] = useState<View>(() => viewFromQuery(new URLSearchParams(searchParams.toString())));
  const { filters: activeFilters, sortBy, sortOrder, page: currentPage } = view;

  // ---- URL -> state -------------------------------------------------------
  // The query string is the source of truth. It is decoded during render rather
  // than in an effect, and the decoded view is adopted only when the query text
  // actually changed - so this page's own URL write cannot bounce back into state,
  // and a Back/Forward navigation that changes the query does restore the view.
  const urlView = useMemo(() => viewFromQuery(new URLSearchParams(searchParams.toString())), [searchParams]);
  const currentQuery = searchParams.toString();
  const [syncedQuery, setSyncedQuery] = useState(() => searchParams.toString());
  if (syncedQuery !== currentQuery) {
    setSyncedQuery(currentQuery);
    if (!sameView(view, urlView)) setView(urlView);
  }

  // ---- state -> URL -------------------------------------------------------
  // One effect owns every URL write, so a request reply can never rewrite the URL.
  // It compares the queries semantically, so an already-correct URL (including one
  // whose parameters are merely in a different order) is left alone.
  const desiredQuery = useMemo(() => encodeQuery(view), [view]);
  useEffect(() => {
    if (!productId) return;
    if (sameQuery(desiredQuery, currentQuery)) return;
    const basePath = window.location.pathname;
    router.replace(desiredQuery ? `${basePath}?${desiredQuery}` : basePath, { scroll: false });
  }, [productId, desiredQuery, currentQuery, router]);

  // Initial data fetch
  useEffect(() => {
    if (!productId) return;
    let cancelled = false;

    async function loadData() {
      try {
        setLoading(true);
        const [product, facets] = await Promise.all([
          getEnterpriseProduct(productId, 1, PAGE_SIZE),
          getProductFacets(productId)
        ]);
        if (cancelled) return;
        setProductData(product);
        setFacetsData(facets);
        setError(null);
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : 'Failed to load product');
      } finally {
        if (!cancelled) setLoading(false);
      }
    }

    loadData();
    return () => { cancelled = true; };
  }, [productId]);

  // Debounced listing fetch. `requestKey` identifies the view, so the effect runs
  // once per distinct view and the cleanup cancels both the pending timer and any
  // reply already on its way. A superseded reply therefore cannot write results,
  // the error, the spinner or the URL.
  const requestKey = useMemo(() => encodeQuery(view), [view]);
  useEffect(() => {
    if (!productId || loading) return;
    let cancelled = false;

    const timer = setTimeout(() => {
      if (cancelled) return;
      setInflightKey(requestKey);
      (async () => {
        try {
          const results = await filterProductListings(productId, {
            attributes: Object.keys(view.filters).length > 0 ? view.filters : undefined,
            sortBy: view.sortBy,
            order: view.sortOrder,
            page: view.page,
            limit: PAGE_SIZE
          });
          if (cancelled) return;
          setFilterResults(results);
          setFilterError(null);
        } catch (err) {
          if (cancelled) return;
          console.error('Filter error:', err);
          setFilterError(err instanceof Error ? err.message : 'Failed to load listings');
        } finally {
          if (!cancelled) setInflightKey(null);
        }
      })();
    }, DEBOUNCE_MS);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [productId, requestKey, view, loading]);

  const isFiltering = inflightKey !== null && inflightKey === requestKey;

  // Handle filter changes
  const handleFilterChange = useCallback((newFilters: Record<string, unknown>) => {
    setFilterResults(null);
    setView(prev => ({ ...prev, filters: newFilters, page: 1 }));
  }, []);

  // Clear all filters
  const handleClearFilters = useCallback(() => {
    setFilterResults(null);
    setFilterError(null);
    setView(prev => ({ ...prev, filters: {}, page: 1 }));
  }, []);

  // Handle sort change
  const handleSortChange = useCallback((newSort: SortOption) => {
    setView(prev => {
      if (newSort === prev.sortBy) {
        // For ranking, don't toggle - it's always desc
        if (newSort === 'ranking') return prev.page === 1 ? prev : { ...prev, page: 1 };
        return {
          ...prev,
          sortOrder: prev.sortOrder === 'asc' ? 'desc' : 'asc',
          page: 1,
        };
      }
      return {
        ...prev,
        sortBy: newSort,
        // Ranking defaults to desc, others to asc
        sortOrder: newSort === 'ranking' ? 'desc' : 'asc',
        page: 1,
      };
    });
  }, []);

  const handlePageChange = useCallback((next: (page: number) => number) => {
    setView(prev => ({ ...prev, page: Math.max(1, next(prev.page)) }));
  }, []);

  // Compare functionality
  const handleCompareToggle = useCallback((sellerId: string) => {
    setCompareSelected(prev => {
      const next = new Set(prev);
      if (next.has(sellerId)) {
        next.delete(sellerId);
      } else if (next.size < MAX_COMPARE) {
        next.add(sellerId);
      }
      return next;
    });
  }, []);

  const handleRemoveFromCompare = useCallback((sellerId: string) => {
    setCompareSelected(prev => {
      const next = new Set(prev);
      next.delete(sellerId);
      return next;
    });
  }, []);

  // Get current sellers to display
  const displaySellers = useMemo(() => {
    if (filterResults) {
      return filterResults.results;
    }
    return productData?.sellers || [];
  }, [filterResults, productData]);

  // Get sellers for comparison
  const compareSellers = useMemo(() => {
    return displaySellers.filter(s => compareSelected.has(s.listingId));
  }, [displaySellers, compareSelected]);

  // Pagination info
  const pagination = useMemo(() => {
    if (filterResults) {
      return {
        total: filterResults.total,
        pages: filterResults.pages,
        page: filterResults.page
      };
    }
    return productData?.pagination || { total: 0, pages: 1, page: 1 };
  }, [filterResults, productData]);

  // Facets for filter panel
  const facets = useMemo(() => {
    return facetsData?.facets || {};
  }, [facetsData]);

  // What the FAILED request was asking for. `filterResults` still holds the last
  // successful reply, so it describes a different view than the URL does now;
  // saying which one failed is what keeps the message honest.
  const failedView = useMemo(() => {
    if (!filterError) return null;
    const parts: string[] = [];
    if (sortBy === 'price') parts.push(sortOrder === 'asc' ? 'price low to high' : 'price high to low');
    else if (sortBy === 'leadTime') parts.push(sortOrder === 'asc' ? 'shortest lead time' : 'longest lead time');
    else if (sortBy === 'stock') parts.push(sortOrder === 'asc' ? 'lowest stock' : 'highest stock');
    else parts.push('best match');
    if (Object.keys(activeFilters).length > 0) parts.push(`${Object.keys(activeFilters).length} filter(s)`);
    if (currentPage > 1) parts.push(`page ${currentPage}`);
    return parts.join(', ');
  }, [filterError, sortBy, sortOrder, activeFilters, currentPage]);

  // Loading state
  if (loading) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center">
        <div className="text-center">
          <Loader2 className="h-10 w-10 animate-spin text-blue-600 mx-auto mb-4" />
          <p className="text-gray-600">Loading product...</p>
        </div>
      </div>
    );
  }

  // Error state
  if (error || !productData) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center">
        <div className="text-center max-w-md mx-auto px-4">
          <Package className="h-16 w-16 text-gray-300 mx-auto mb-4" />
          <h2 className="text-xl font-semibold text-gray-900 mb-2">Product Not Found</h2>
          <p className="text-gray-500 mb-6">{error || 'This product is not available'}</p>
          <Link 
            href="/products" 
            className="inline-flex items-center gap-2 text-blue-600 hover:text-blue-800 font-medium"
          >
            <ArrowLeft className="h-4 w-4" />
            Back to Products
          </Link>
        </div>
      </div>
    );
  }

  const { product, summary, availableFacets } = productData;

  return (
    <div className="min-h-screen bg-gray-50" data-testid="enterprise-product-page">
      {/* Identity Block */}
      <IdentityBlock 
        product={product} 
        summary={summary} 
        specSummary={availableFacets}
      />

      {/* Main Content */}
      <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6">
        {/* Mobile Filter Button */}
        <div className="lg:hidden mb-4 flex items-center justify-between">
          <button
            onClick={() => setMobileFilterOpen(true)}
            className="flex items-center gap-2 px-4 py-2 bg-white border border-gray-200 rounded-lg text-gray-700 font-medium hover:bg-gray-50"
            data-testid="mobile-filter-btn"
          >
            <Filter className="h-4 w-4" />
            Filters
            {Object.keys(activeFilters).length > 0 && (
              <span className="bg-blue-100 text-blue-700 text-xs px-1.5 py-0.5 rounded-full">
                {Object.keys(activeFilters).length}
              </span>
            )}
          </button>

          {/* Sort Dropdown (Mobile) */}
          <select
            value={`${sortBy}-${sortOrder}`}
            onChange={(e) => {
              const [sort, order] = e.target.value.split('-') as [SortOption, SortOrder];
              // Exact pair chosen by the user, so it replaces both fields at once.
              setView(prev => ({ ...prev, sortBy: sort, sortOrder: order, page: 1 }));
            }}
            className="px-3 py-2 border border-gray-200 rounded-lg text-sm bg-white"
          >
            <option value="ranking-desc">Best Match</option>
            <option value="price-asc">Price: Low to High</option>
            <option value="price-desc">Price: High to Low</option>
            <option value="leadTime-asc">Lead Time: Shortest</option>
            <option value="stock-desc">Stock: Highest</option>
          </select>
        </div>

        <div className="flex gap-6">
          {/* Desktop Filter Sidebar */}
          <aside className="hidden lg:block w-64 flex-shrink-0">
            <div className="sticky top-24">
              <FilterPanel
                facets={facets}
                activeFilters={activeFilters}
                onFilterChange={handleFilterChange}
                onClearFilters={handleClearFilters}
                isLoading={isFiltering}
              />
            </div>
          </aside>

          {/* Results Area */}
          <main className="flex-1 min-w-0">
            {/* Results Header */}
            <div className="bg-white rounded-lg border border-gray-200 px-4 py-3 mb-4 flex items-center justify-between">
              <div className="flex items-center gap-4">
                <span className="text-sm text-gray-600">
                  {filterError ? (
                    // No count: the number in state belongs to the previous view.
                    <span className="text-red-700" data-testid="sellers-count-unavailable">
                      Seller count unavailable
                    </span>
                  ) : (
                    <>
                      <span className="font-semibold text-gray-900">{pagination.total}</span> sellers
                    </>
                  )}
                  {isFiltering && <Loader2 className="inline h-4 w-4 ml-2 animate-spin" />}
                </span>
                
                {/* Compare Button */}
                {compareSelected.size > 0 && (
                  <button
                    onClick={() => setShowComparison(true)}
                    className="hidden sm:flex items-center gap-1.5 text-sm font-medium text-blue-600 hover:text-blue-800"
                  >
                    <LayoutGrid className="h-4 w-4" />
                    Compare ({compareSelected.size})
                  </button>
                )}
              </div>

              {/* Sort Options (Desktop) */}
              <div className="hidden lg:flex items-center gap-2">
                <span className="text-sm text-gray-500">Sort by:</span>
                {(['ranking', 'price', 'leadTime', 'stock'] as SortOption[]).map((option) => (
                  <button
                    key={option}
                    onClick={() => handleSortChange(option)}
                    className={`px-3 py-1.5 text-sm rounded-lg transition-colors ${
                      sortBy === option 
                        ? 'bg-blue-100 text-blue-700 font-medium' 
                        : 'text-gray-600 hover:bg-gray-100'
                    }`}
                  >
                    {option === 'ranking' && 'Best Match'}
                    {option === 'price' && 'Price'}
                    {option === 'leadTime' && 'Lead Time'}
                    {option === 'stock' && 'Stock'}
                    {sortBy === option && option !== 'ranking' && (
                      <ArrowUpDown className="inline h-3 w-3 ml-1" />
                    )}
                  </button>
                ))}
              </div>
            </div>

            {/* Fallback Banner */}
            {filterResults && filterResults.fallbackLevel > 0 && (
              <EmptyState
                type="no-results"
                fallbackLevel={filterResults.fallbackLevel}
                fallbackMessage={filterResults.fallbackMessage}
                onClearFilters={handleClearFilters}
              />
            )}

            {/* The listing request for the current view failed. The listings held
                in state belong to the PREVIOUS view, so they are not shown: they
                would contradict the filters, sort and page in the URL. The error
                (with its Refresh control) is the whole answer for this view. */}
            {filterError ? (
              <div data-testid="listings-error" data-area="listings">
                <EmptyState type="error" />
                {failedView && (
                  <p className="mt-3 text-center text-sm text-gray-600" data-testid="listings-error-context">
                    Could not load sellers for {failedView}.
                  </p>
                )}
              </div>
            ) : displaySellers.length > 0 ? (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {displaySellers.map((seller) => (
                  <SellerCard
                    key={seller.listingId}
                    seller={seller}
                    isCompareSelected={compareSelected.has(seller.listingId)}
                    onCompareToggle={handleCompareToggle}
                    onInquiry={setInquirySeller}
                    compareDisabled={compareSelected.size >= MAX_COMPARE}
                    showRankingScore={sortBy === 'ranking'}
                  />
                ))}
              </div>
            ) : (
              <EmptyState
                type={summary.sellerCount === 0 ? 'no-listings' : 'no-results'}
                onClearFilters={handleClearFilters}
                categoryId={product.categoryId}
              />
            )}

            {/* Pagination describes the last SUCCESSFUL reply, so it is not
                offered while the current view has failed to load. */}
            {!filterError && pagination.pages > 1 && (
              <div className="flex items-center justify-center gap-2 mt-6">
                <button
                  onClick={() => handlePageChange(p => p - 1)}
                  disabled={currentPage === 1}
                  className="p-2 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  <ChevronLeft className="h-5 w-5" />
                </button>
                
                <span className="px-4 py-2 text-sm text-gray-600">
                  Page <span className="font-semibold text-gray-900">{currentPage}</span> of {pagination.pages}
                </span>
                
                <button
                  onClick={() => handlePageChange(p => Math.min(pagination.pages, p + 1))}
                  disabled={currentPage === pagination.pages}
                  className="p-2 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  <ChevronRight className="h-5 w-5" />
                </button>
              </div>
            )}
          </main>
        </div>

        {/* Mobile Compare Bar */}
        {compareSelected.size > 0 && !showComparison && (
          <div className="fixed bottom-0 left-0 right-0 bg-white border-t border-gray-200 p-4 lg:hidden z-40">
            <button
              onClick={() => setShowComparison(true)}
              className="w-full py-3 bg-blue-600 text-white rounded-lg font-semibold"
            >
              Compare {compareSelected.size} Sellers
            </button>
          </div>
        )}
      </div>

      {/* Mobile Filter Drawer */}
      <MobileFilterDrawer
        isOpen={mobileFilterOpen}
        onClose={() => setMobileFilterOpen(false)}
        facets={facets}
        activeFilters={activeFilters}
        onFilterChange={handleFilterChange}
        onClearFilters={handleClearFilters}
        isLoading={isFiltering}
        resultCount={pagination.total}
      />

      {/* Comparison Table */}
      {showComparison && compareSellers.length > 0 && (
        <ComparisonTable
          sellers={compareSellers}
          onRemove={handleRemoveFromCompare}
          onInquiry={setInquirySeller}
          onClose={() => setShowComparison(false)}
        />
      )}

      {/* Inquiry Modal */}
      <InquiryModal
        isOpen={inquirySeller !== null}
        onClose={() => setInquirySeller(null)}
        seller={inquirySeller}
        productId={product._id}
        productName={product.name}
        productDescription={product.description}
      />

      {/* Floating Compare Bar */}
      <FloatingCompareBar
        selectedCount={compareSelected.size}
        maxCount={MAX_COMPARE}
        onViewCompare={() => setShowComparison(true)}
        onClearAll={() => setCompareSelected(new Set())}
      />
    </div>
  );
}
