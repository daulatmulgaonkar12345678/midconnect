// The ONE buyer-facing price rule on the client side.
//
// The rule itself lives on the backend (services/listing_price_service.py) and
// travels with the payload: `lowestPrice` / `moqPrice` is already the price
// available at the listing's minimum order quantity, and
// `minimumOrderQuantity` is the quantity it applies to. The browser must never
// re-derive it -- the legacy `pricingTiers[0]` and `Math.min(...tiers)` shortcuts
// both advertised a volume rate as an unconditional starting price.
//
// What the client still has to decide, because a payload can be stale or typed
// loosely, is whether a value is USABLE: a finite, strictly positive number. A
// missing, zero, negative, NaN or Infinity value means "no published price", so
// the surface shows a quote request rather than a number.

/** A payload price, only when it can truthfully be printed. */
export function usablePrice(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) return null;
  return value;
}

/**
 * A quantity that may be printed next to a price: a finite whole number of at
 * least 1. A fractional value is refused rather than rounded -- "2.7 units" is
 * not an order anybody can place.
 */
export function usableQuantity(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 1) return null;
  if (!Number.isInteger(value)) return null;
  return value;
}

/** True when a boundary was simply not stated (absent or null). */
function isMissingBound(value: unknown): boolean {
  return value === null || value === undefined;
}

/**
 * A tier's quantity range as the page labels it ("51+" or "11-50").
 *
 * The two ways an upper bound can fail to be a number are NOT the same:
 *
 *   - MISSING or null ``maxQty`` -- a legacy open-ended tier. That genuinely
 *     means unlimited, so it is labelled ``"51+"``.
 *   - MALFORMED ``maxQty`` -- present but not a whole positive quantity
 *     (``"abc"``, ``0``, ``-5``, ``2.5``, ``NaN``, ``true``). Nobody can say what
 *     quantity that tier covers, so it is labelled ``null`` rather than
 *     ``"51+"``: printing "and up" for junk would advertise a bulk rate with no
 *     upper limit the seller never set.
 *
 * A missing lower bound is never printable, matching the backend's
 * ``tier_range_label`` (a label must name a stated threshold), so it is ``null``.
 */
export function tierRangeLabel(tier: { minQty?: unknown; maxQty?: unknown } | null): string | null {
  if (tier === null || tier === undefined) return null;
  // A lower bound is required to print anything at all.
  if (isMissingBound(tier.minQty)) return null;
  const low = usableQuantity(tier.minQty);
  if (low === null) return null;

  if (isMissingBound(tier.maxQty)) return `${low}+`;
  const high = usableQuantity(tier.maxQty);
  if (high === null) return null;
  if (high < low) return null;
  return `${low}-${high}`;
}

/** INR, no decimals -- the marketplace's price format on every surface. */
export function formatINR(value: number): string {
  return `₹${value.toLocaleString('en-IN', { maximumFractionDigits: 0 })}`;
}

// ---------------------------------------------------------------------------
// Writing a new daily price WITHOUT destroying the ladder
// ---------------------------------------------------------------------------
//
// The daily form changes one number: the per-unit price. It used to post
// `[{ minQty: 1, maxQty: ..., pricePerUnit: basePrice }, ...rest]` unconditionally,
// which for a MOQ-150 listing replaced its `150+` entry tier with a `1+` tier and
// advertised the bulk rate as a price available from one unit.
//
// The rule below mirrors `services/listing_price_service.tiers_for_price`, which
// the backend re-validates on the way in -- this is the form's own copy so a bad
// request is refused with a readable message instead of a round trip, and the two
// must agree on the outcome.

/** A whole quantity of at least 1, or null when the value is not one. */
function wholeQuantity(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 1) return null;
  return Number.isInteger(value) ? value : null;
}

export interface TierDraft {
  minQty: unknown;
  maxQty?: unknown;
  pricePerUnit: unknown;
}

export interface BuiltLadder {
  /** The ladder to post, or null when the price cannot be applied. */
  tiers: Array<{ minQty: number; maxQty: number | null; pricePerUnit: number }> | null;
  /** Why it cannot be applied, ready to show the seller. */
  error: string | null;
}

/**
 * Build the ladder for "set this listing's price to `price`".
 *
 * - The listing's MOQ is PRESERVED and becomes the entry tier's floor, so a
 *   MOQ-150 listing never gains a `1+` tier. A listing with no stated MOQ keeps
 *   the previous behaviour of pricing from quantity 1 (there is no quantity to
 *   preserve).
 * - Tiers above the MOQ are kept, so the volume ladder survives a daily edit.
 * - Tiers at or below the MOQ are replaced by the single new entry tier: each of
 *   them could have been the price a buyer paid, and there can only be one.
 * - A price that is not finite and strictly positive, or a MOQ that is not a
 *   whole number of units, yields `tiers: null` with a message. Nothing is
 *   rounded, defaulted or guessed.
 */
export function buildDailyPriceLadder(
  existingTiers: TierDraft[] | null | undefined,
  price: unknown,
  moq: unknown,
): BuiltLadder {
  const amount = usablePrice(price);
  if (amount === null) {
    return { tiers: null, error: 'Enter a price greater than 0.' };
  }

  const statedMoq = moq === null || moq === undefined ? null : wholeQuantity(moq);
  if (moq !== null && moq !== undefined && statedMoq === null) {
    return {
      tiers: null,
      error: 'This listing\'s minimum order quantity is not a whole number of units, so a price cannot be applied to it. Update the listing before repricing.',
    };
  }
  const floor = statedMoq ?? 1;

  const kept: Array<{ minQty: number; maxQty: number | null; pricePerUnit: number }> = [];
  for (const [index, tier] of (existingTiers ?? []).entries()) {
    const position = index + 1;
    // Three states per boundary, exactly as the backend resolves them:
    //   missing/null -> legacy default (floor 1, open-ended max)
    //   malformed    -> this tier is unusable; never defaulted, never dropped
    const low = isMissingBound(tier?.minQty) ? 1 : wholeQuantity(tier?.minQty);
    const high = isMissingBound(tier?.maxQty) ? null : wholeQuantity(tier?.maxQty);
    const keptPrice = usablePrice(tier?.pricePerUnit);

    if (low === null) {
      return {
        tiers: null,
        error:
          `Price tier ${position} has a minQty that is not a whole number of units, ` +
          `so its prices cannot be kept. Fix tier ${position} before changing the price -- ` +
          `saving now would discard it.`,
      };
    }
    if (!isMissingBound(tier?.maxQty) && high === null) {
      return {
        tiers: null,
        error:
          `Price tier ${position} has a maxQty that is not a whole number of units. ` +
          `Fix tier ${position} before changing the price -- saving now would discard it.`,
      };
    }
    if (high !== null && high < low) {
      return {
        tiers: null,
        error:
          `Price tier ${position} ends (${high}) below where it starts (${low}). ` +
          `Fix tier ${position} before changing the price.`,
      };
    }
    if (keptPrice === null) {
      return {
        tiers: null,
        error:
          `Price tier ${position} has no usable price. Enter a price greater than 0 ` +
          `for tier ${position} -- saving now would discard it.`,
      };
    }

    // Replaced by the entry tier: at or below the MOQ, only one of them could be
    // the price a buyer pays, and the entry tier states it.
    if (low <= floor) continue;
    kept.push({ minQty: low, maxQty: high, pricePerUnit: keptPrice });
  }

  kept.sort((a, b) => a.minQty - b.minQty);
  const nextFloor = kept.length > 0 ? kept[0].minQty : null;
  const entryMax = nextFloor !== null && nextFloor - 1 >= floor ? nextFloor - 1 : null;

  return {
    tiers: [{ minQty: floor, maxQty: entryMax, pricePerUnit: amount }, ...kept],
    error: null,
  };
}
