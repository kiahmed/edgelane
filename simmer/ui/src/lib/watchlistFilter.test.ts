import { describe, it, expect } from 'vitest';
import { cardConf, passesMinConf, rowStatus } from './watchlistFilter';
import type { WatchlistRow } from './types';

// Minimal row builder — only the fields the filter reads matter.
const row = (o: Partial<WatchlistRow>): WatchlistRow =>
	({ id: '1', symbol: 'X', expiration: null, position: 0, active: true, readiness: null, ...o }) as WatchlistRow;

describe('cardConf — the number the card shows', () => {
	it('uses the overnight (reconciled) read when present, NOT the readiness confidence', () => {
		// PCAR: tape flipped it to wait → reconciled 30, even though readiness conf is high
		expect(cardConf(row({ overnight_conf: 30, readiness: { confidence: 0.85 } as never }))).toBe(30);
	});
	it('falls back to readiness confidence (×100) when there is no overnight read', () => {
		expect(cardConf(row({ readiness: { confidence: 0.72 } as never }))).toBe(72);
	});
	it('is 0 when neither is present', () => {
		expect(cardConf(row({}))).toBe(0);
	});
});

describe('passesMinConf at min 80 — the reported bug', () => {
	it('EXCLUDES PCAR (overnight 30) even though its readiness confidence is 85', () => {
		expect(passesMinConf(row({ overnight_conf: 30, readiness: { confidence: 0.85 } as never }), 80)).toBe(false);
	});
	it('INCLUDES AMD (overnight 84)', () => {
		expect(passesMinConf(row({ overnight_conf: 84 }), 80)).toBe(true);
	});
	it('INCLUDES AVGO (overnight 82)', () => {
		expect(passesMinConf(row({ overnight_conf: 82 }), 80)).toBe(true);
	});
	it('a readiness-only name is judged on its readiness confidence', () => {
		expect(passesMinConf(row({ readiness: { confidence: 0.9 } as never }), 80)).toBe(true);
		expect(passesMinConf(row({ readiness: { confidence: 0.5 } as never }), 80)).toBe(false);
	});
	it('min 0 disables the filter (everything passes)', () => {
		expect(passesMinConf(row({ overnight_conf: 5 }), 0)).toBe(true);
	});
	it('SHOWS a pending RQ mover (overnight_pending, no verdict yet) even at min 80', () => {
		// pre-open: imported from RQ, baseline not captured → flagged pending; must not be hidden
		const pending = row({
			overrides: { overnight: { gap: 0.03 } },
			overnight_pending: true,
			overnight_conf: null
		});
		expect(passesMinConf(pending, 80)).toBe(true);
	});
	it('still FILTERS an RQ mover once its verdict lands below the floor', () => {
		const scoredLow = row({ overrides: { overnight: { gap: 0.03 } }, overnight_conf: 30 });
		expect(passesMinConf(scoredLow, 80)).toBe(false);
	});
	it('does NOT bypass a post-capture RQ row with null conf that is not pending', () => {
		// baseline captured (not pending) but analysis has no confidence → judged on readiness,
		// NOT silently shown; low readiness → hidden
		const noConf = row({
			overrides: { overnight: { gap: 0.03 } },
			overnight_pending: false,
			overnight_conf: null,
			readiness: { confidence: 0.4 } as never
		});
		expect(passesMinConf(noConf, 80)).toBe(false);
	});
});

describe('rowStatus — one status whichever engine owns the row', () => {
	const rq = (o: Partial<WatchlistRow>) => row({ overrides: { overnight: { gap: -0.05 } }, rq_owned: true, ...o });
	it('judges an RQ row the overnight engine cannot read on its readiness', () => {
		const r = rq({ rq_owned: false, readiness: { decision: 'vetoed' } as never });
		expect(rowStatus(r)).toBe('vetoed');
	});
	it('judges an RQ row on the overnight call, never on a leftover readiness', () => {
		const stale = { decision: 'ready' } as never;
		expect(rowStatus(rq({ overnight_call: 'wait', overnight_conf: 30, readiness: stale }))).toBe('watch');
		expect(rowStatus(rq({ overnight_call: 'skip', overnight_conf: 30 }))).toBe('avoid');
		expect(rowStatus(rq({ overnight_call: 'sell_bear_call', overnight_conf: 82 }))).toBe('ready');
		expect(rowStatus(rq({ overnight_call: 'sell_bear_call', overnight_conf: 55 }))).toBe('watch');
	});
	it('has no status while the RQ baseline is pending', () => {
		expect(rowStatus(rq({ overnight_pending: true }))).toBe(null);
	});
	it('uses readiness for a regular row', () => {
		expect(rowStatus(row({ readiness: { decision: 'vetoed' } as never }))).toBe('vetoed');
		expect(rowStatus(row({}))).toBe(null);
	});
});
