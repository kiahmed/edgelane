// News (watchlist) paper trades on the Performance page: source / ticker filters,
// sorting, return %, hold time, and the per-user exit inputs (spec §18.16).
import { describe, expect, it } from 'vitest';
import {
	fmtHold,
	holdMin,
	ORIGIN_LABEL,
	parseExitPct,
	returnPct,
	sortTrades,
	tickersOf,
	viewTrades,
	type PaperTrade
} from './paper';
import { itemPaper, orderedSteps, paperLine } from './listen';

const t = (over: Partial<PaperTrade>): PaperTrade => ({
	id: 'x',
	symbol: 'NVDA',
	session_date: '2026-12-22',
	structure: 'sell_bull_put',
	origin: 'rq',
	kind: 'credit',
	variant: 'base',
	expiration: '2026-12-24',
	short_strike: 130,
	long_strike: 129,
	qty: 1,
	entry_credit: 0.4,
	entry_at: '2026-12-22T14:31:00Z',
	entry_conf: 78,
	entry_spot: 131,
	exit_debit: 0.1,
	exit_at: '2026-12-22T15:31:00Z',
	exit_spot: 132,
	exit_reason: 'close',
	exit_call: 'close',
	pnl: 30,
	status: 'closed',
	source: 'live',
	...over
});

const news = (over: Partial<PaperTrade>) =>
	t({ origin: 'watchlist', kind: 'debit', structure: 'buy_call', short_strike: null, long_strike: 100, entry_credit: 2.5, ...over });

describe('news trades on the Performance page', () => {
	const rows = [
		t({ id: 'rq-base' }),
		t({ id: 'rq-bias', variant: 'bias' }),
		t({ id: 'rq-debit', kind: 'debit', structure: 'buy_bull_call' }),
		news({ id: 'n1', symbol: 'AMD' })
	];
	const ids = (...a: Parameters<typeof viewTrades>) => viewTrades(...a).map((r) => r.id);

	it('filters by source; news trades have no bias twin and are never "credit"', () => {
		expect(ids(rows, 'credit', false, 'all')).toEqual(['rq-base']);
		expect(ids(rows, 'all', true, 'all')).toEqual(['rq-bias', 'n1']);
		expect(ids(rows, 'debit', false, 'all')).toEqual(['rq-debit', 'n1']);
		expect(ids(rows, 'credit', true, 'watchlist')).toEqual(['n1']);
		expect(ids(rows, 'all', false, 'rq')).toEqual(['rq-base', 'rq-debit']);
		expect(ids(rows, 'credit', false)).toEqual(['rq-base']); // the old 3-arg call is unchanged
	});

	it('labels origins without engine names', () => {
		expect(ORIGIN_LABEL).toEqual({ rq: 'Overnight', watchlist: 'News', move: 'Confirmed move · paper only' });
	});

	it('lists tickers A–Z', () => {
		expect(tickersOf(rows)).toEqual(['AMD', 'NVDA']);
	});

	it('return % is P&L over the money at risk; hold time in minutes', () => {
		expect(returnPct(news({ pnl: 100 }))).toBe(40); // $100 on a $250 premium
		expect(returnPct(t({ pnl: 30 }))).toBe(50); // credit: (1 − 0.40) × 100 = $60 max loss
		expect(returnPct(news({ status: 'open', pnl: null }))).toBeNull();
		expect(holdMin(t({}))).toBe(60);
		expect(holdMin(news({ status: 'open', exit_at: null }), Date.parse('2026-12-22T14:41:00Z'))).toBe(10);
		expect(fmtHold(60)).toBe('1h 00m');
		expect(fmtHold(7)).toBe('7m');
		expect(fmtHold(null)).toBe('—');
	});

	it('sorts by each column, newest first by default, open P&L last', () => {
		const a = news({ id: 'a', symbol: 'TSLA', pnl: -50, entry_at: '2026-12-22T15:00:00Z', exit_at: '2026-12-22T15:05:00Z' });
		const b = news({ id: 'b', symbol: 'AMD', pnl: 120, entry_at: '2026-12-22T16:00:00Z', exit_at: '2026-12-22T18:00:00Z' });
		const c = news({ id: 'c', symbol: 'NVDA', status: 'open', pnl: null, exit_at: null, entry_at: '2026-12-22T17:00:00Z' });
		const now = Date.parse('2026-12-22T17:30:00Z');
		const order = (k: Parameters<typeof sortTrades>[1], d: 'asc' | 'desc') => sortTrades([a, b, c], k, d, now).map((x) => x.id);
		expect(order('opened', 'desc')).toEqual(['c', 'b', 'a']);
		expect(order('opened', 'asc')).toEqual(['a', 'b', 'c']);
		expect(order('ticker', 'asc')).toEqual(['b', 'c', 'a']);
		expect(order('pnl', 'desc')).toEqual(['b', 'a', 'c']);
		expect(order('pnl', 'asc')).toEqual(['a', 'b', 'c']);
		expect(order('ret', 'desc')).toEqual(['b', 'a', 'c']);
		expect(order('hold', 'desc')).toEqual(['b', 'c', 'a']); // 120m, 30m (open), 5m
	});

	it('parses the exit inputs: blank = default, bounds enforced', () => {
		expect(parseExitPct('', 'sl')).toEqual({ ok: true, value: null });
		expect(parseExitPct(' 30 ', 'sl')).toEqual({ ok: true, value: 30 });
		expect(parseExitPct('4', 'sl').ok).toBe(false);
		expect(parseExitPct('91', 'sl').ok).toBe(false);
		expect(parseExitPct('500', 'tp')).toEqual({ ok: true, value: 500 });
		expect(parseExitPct('501', 'tp').ok).toBe(false);
		expect(parseExitPct('abc', 'tp').ok).toBe(false);
	});
});

describe('the Listeners page paper step', () => {
	const step = (data: Record<string, unknown>, ok = true) => ({ name: 'paper', ok, reason: '', data });

	it('shows booked for N users @ $x, or why not', () => {
		const p = itemPaper({
			steps: [step({ booked: 3, entry: 2.5, contract: { strike: 99, side: 'call', expiration: '2026-12-24' } })]
		} as never);
		expect(p).toEqual({ booked: 3, entry: 2.5, contract: '99C 12-24', text: 'paper trade booked for 3 users @ $2.50' });
		const q = itemPaper({ steps: [step({ booked: 0, reason: 'only a same-day expiration is quoted (no 0DTE)' }, false)] } as never);
		expect(q?.text).toBe('no paper trade: only a same-day expiration is quoted (no 0DTE)');
		expect(itemPaper({ steps: [] } as never)).toBeNull();
	});

	it('adds a paper box only when the item has one', () => {
		expect(orderedSteps({ steps: [] } as never).map((s) => s.name)).not.toContain('paper');
		expect(orderedSteps({ steps: [step({ booked: 1 })] } as never).map((s) => s.name).at(-1)).toBe('paper');
	});

	it('header line', () => {
		expect(paperLine(null)).toBe('Paper trading not running.');
		expect(paperLine({ state: 'off' })).toContain('listen only');
		expect(paperLine({ state: 'on', booked: 2, refused: 1, open: 1, closed: 1, window: '09:33–15:40 ET', exits: 'SL 25% / TP 40%' })).toContain(
			'2 booked, 1 not booked, 1 closed; 1 open now'
		);
	});
});
