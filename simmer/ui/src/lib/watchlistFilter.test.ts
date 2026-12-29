import { describe, it, expect } from 'vitest';
import { cardConf, passesMinConf, rowStatus, unreadLabel } from './watchlistFilter';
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

describe('unreadLabel — a row with no reading says why', () => {
	const row = (o: Partial<WatchlistRow> = {}): WatchlistRow =>
		({ id: '1', symbol: 'COGT', expiration: null, position: 0, active: true, readiness: null, ...o }) as WatchlistRow;
	const st = (market_open: boolean, errs: Record<string, string> = {}) => ({ market_open, last_error_by_symbol: errs });

	it('market closed: reads at open — never a bare "pending"', () => {
		expect(unreadLabel(row(), st(false))).toMatchObject({ text: 'reads at open', fault: false });
		// a failure left over from the session does not turn a closed-market row into a fault
		expect(unreadLabel(row(), st(false, { COGT: 'DataGap: x' })).text).toBe('reads at open');
	});
	it('market open: being read now', () => {
		expect(unreadLabel(row(), st(true))).toMatchObject({ text: 'reading…', fault: false });
	});
	it('market open and the read failed: a fault, without the engine error text', () => {
		const l = unreadLabel(row(), st(true, { COGT: 'RuntimeError: no chain for COGT at tradier' }));
		expect(l).toMatchObject({ text: 'not read', fault: true });
		expect(l.help).not.toMatch(/RuntimeError|tradier/i);
		expect(unreadLabel(row(), st(true, { MSTR: 'x' })).text).toBe('reading…'); // another ticker's failure
	});
	it('the overnight engine\'s rows keep their own wording', () => {
		expect(unreadLabel(row({ rq_owned: true }), st(true)).text).toBe('pending');
		expect(unreadLabel(row({ overnight_pending: true }), st(false)).text).toBe('pending');
	});
	it('no status yet', () => {
		expect(unreadLabel(row(), null).text).toBe('pending');
	});
	it('market open but nothing is being read: says when, or that it is not', () => {
		const eng = (readiness_reads: 'closed' | 'opening' | 'setup' | 'paused' | 'now', market_open = true) => ({
			market_open,
			last_error_by_symbol: {},
			readiness_reads,
			opening_read: '09:33'
		});
		const o = unreadLabel(row(), eng('opening'));
		expect(o).toMatchObject({ text: 'reads at 9:33', fault: false });
		expect(o.help).toContain('at 9:33 AM ET');
		expect(unreadLabel(row(), { ...eng('opening'), opening_read: undefined }).text).toBe('reads shortly');
		expect(unreadLabel(row(), eng('paused'))).toMatchObject({ text: 'not reading', fault: true });
		expect(unreadLabel(row(), eng('paused')).help).toContain('switched off');
		expect(unreadLabel(row(), eng('setup'))).toMatchObject({ text: 'not reading', fault: true });
		expect(unreadLabel(row(), eng('now')).text).toBe('reading…');
		// the engine's answer wins over the plain open flag
		expect(unreadLabel(row(), eng('closed', true)).text).toBe('reads at open');
	});
});
