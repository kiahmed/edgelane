// Watchlist filter/sort helpers — pure so they're unit-testable (watchlistFilter.test.ts)
// and the dashboard and the test can't drift apart.
import type { WatchlistRow } from './types';

/** The confidence the card actually SHOWS, on a 0–100 scale. The overnight (reconciled)
 *  read when the name has one — that's the number the Overnight tab displays, e.g. a name
 *  the tape flipped to 'wait' reads ~30% even though its frozen combiner was ~82% — else
 *  the readiness confidence (a 0–1 fraction). The min-conf filter and the sort both judge
 *  a row on this, so a name is filtered on what the user sees, never a stale frozen value. */
export function cardConf(r: WatchlistRow): number {
	return r.overnight_conf != null ? r.overnight_conf : (r.readiness?.confidence ?? 0) * 100;
}

/** Is this an RQ overnight-mover row (carries the overnight overlay)? */
export function isRQRow(r: WatchlistRow): boolean {
	return !!(r.overrides && (r.overrides as Record<string, unknown>).overnight);
}

/** Does the row clear the min-confidence filter (percent)? `minConf` 0 disables it.
 *  A PENDING RQ mover — imported from RelativeQs but with no premium baseline captured
 *  yet (pre-open the chain has no quotes), flagged `overnight_pending` by the backend —
 *  has nothing to judge, so it's shown rather than hidden from the pre-market list. The
 *  bypass is tied to that explicit flag, NOT to a null confidence: a POST-capture row
 *  whose analysis merely lacks a confidence is still filtered on its readiness. */
export function passesMinConf(r: WatchlistRow, minConf: number): boolean {
	if (minConf <= 0) return true;
	if (isRQRow(r) && r.overnight_pending) return true;
	return cardConf(r) >= minConf;
}
