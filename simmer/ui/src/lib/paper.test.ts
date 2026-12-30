import { describe, expect, it } from 'vitest';
import {
	cautiousPnl,
	cautiousTotal,
	addWeeks,
	biasEffect,
	marketSource,
	pageOf,
	callChange,
	marketChange,
	maxLoss,
	mondayOf,
	summarize,
	viewCarried,
	viewTrades,
	originGroup,
	ORIGIN_LABEL,
	weekLabel,
	weekTrades,
	type PaperTrade,
} from './paper';

const t = (over: Partial<PaperTrade>): PaperTrade => ({
	id: 'x',
	symbol: 'NVDA',
	session_date: '2026-12-17',
	structure: 'sell_bull_put',
	expiration: '2026-12-18',
	short_strike: 130,
	long_strike: 129,
	qty: 1,
	entry_credit: 0.4,
	entry_at: '2026-12-17T14:31:00Z',
	entry_conf: 78,
	entry_spot: 131,
	exit_debit: 0.1,
	exit_at: '2026-12-17T20:55:00Z',
	exit_spot: 132,
	exit_reason: 'close',
	exit_call: 'close',
	pnl: 30,
	status: 'closed',
	source: 'live',
	...over,
});

describe('paper account math', () => {
	it('finds the Monday of any day, Sunday included', () => {
		expect(mondayOf('2026-12-18')).toBe('2026-12-14');
		expect(mondayOf('2026-12-14')).toBe('2026-12-14');
		expect(mondayOf('2026-12-20')).toBe('2026-12-14');
		expect(addWeeks('2026-12-14', -1)).toBe('2026-12-07');
		expect(weekLabel('2026-12-14')).toBe('Dec 14 – Dec 18, 2026');
	});

	it('keeps only the week asked for, oldest first', () => {
		const rows = [
			t({
				id: 'b',
				entry_at: '2026-12-18T15:00:00Z',
				session_date: '2026-12-18',
			}),
			t({ id: 'a' }),
			t({ id: 'old', session_date: '2026-12-11' }),
		];
		expect(weekTrades(rows, '2026-12-14').map((r) => r.id)).toEqual(['a', 'b']);
	});

	it('balance is the start plus realized P&L; open trades count as risk, not P&L', () => {
		const s = summarize(
			[
				t({ pnl: 30 }),
				t({ pnl: -50 }),
				t({ status: 'open', pnl: null, exit_debit: null, entry_credit: 0.25 }),
			],
			10000,
		);
		expect(s).toMatchObject({
			balance: 9980,
			realized: -20,
			closed: 2,
			wins: 1,
			winRate: 0.5,
			open: 1,
			atRisk: 75,
			backtest: 0
		});
		expect(
			maxLoss(t({ short_strike: 100, long_strike: 95, entry_credit: 1.2 })),
		).toBe(380);
	});

	it('keeps rolled-off trades in the balance, win rate and backtest share', () => {
		expect(summarize([t({ pnl: 30, source: 'backtest' }), t({ pnl: 10 })], 10000).backtest).toBe(30);
		expect(
			summarize([t({ pnl: 30 })], 10000, { pnl: -100, backtest: -40, trades: 4, wins: 1 })
		).toMatchObject({ balance: 9930, realized: -70, closed: 5, wins: 2, winRate: 0.4, backtest: -40 });
	});

	it('each view is one strategy and one variant', () => {
		const rows = [
			t({ id: 'cb' }),
			t({ id: 'cx', variant: 'bias' }),
			t({ id: 'db', kind: 'debit', variant: 'base', structure: 'buy_bull_call' }),
			t({ id: 'dx', kind: 'debit', variant: 'bias', structure: 'buy_bull_call' })
		];
		const ids = (s: 'credit' | 'debit' | 'all', b: boolean) => viewTrades(rows, s, b).map((r) => r.id);
		expect(ids('credit', false)).toEqual(['cb']);
		expect(ids('credit', true)).toEqual(['cx']);
		expect(ids('debit', true)).toEqual(['dx']);
		expect(ids('all', false)).toEqual(['cb', 'db']);
	});

	it('carried totals follow the view', () => {
		const c = [
			{ kind: 'credit', variant: 'base', pnl: 10, backtest_pnl: 0, trades: 2, wins: 1 },
			{ kind: 'debit', variant: 'base', pnl: -5, backtest_pnl: 0, trades: 1, wins: 0 },
			{ kind: 'credit', variant: 'bias', pnl: 40, backtest_pnl: 0, trades: 2, wins: 2 }
		] as const;
		expect(viewCarried([...c], 'credit', true)).toEqual({ pnl: 40, backtest: 0, trades: 2, wins: 2 });
		expect(viewCarried([...c], 'all', false).pnl).toBe(5);
	});

	it('a debit spread risks what was paid', () => {
		expect(maxLoss(t({ kind: 'debit', structure: 'buy_bull_call', entry_credit: 0.45 }))).toBe(45);
		expect(maxLoss(t({ entry_credit: 0.4 }))).toBe(60);
	});
});

describe('call and market columns', () => {
	it('shows what the call turned into, credit or debit', () => {
		expect(callChange(t({ exit_reason: 'exit', exit_call: 'wait' }))).toBe('Bull put → Wait');
		expect(callChange(t({ exit_reason: 'flip', exit_call: 'sell_bear_call' }))).toBe('Bull put → Bear call');
		expect(callChange(t({}))).toBe('Bull put → Bull put'); // closed for the day, call still on
		expect(callChange(t({ structure: 'buy_bear_put', exit_reason: 'exit', exit_call: 'skip' }))).toBe(
			'Bear call → Skip'
		);
		expect(callChange(t({ status: 'open' }))).toBe('Bull put');
		expect(callChange(t({ origin: 'watchlist' }))).toBe('—');
	});

	it('says "off" instead of a blank when the market bias was off', () => {
		expect(marketChange(t({}))).toBe('off → off');
		expect(marketChange(t({ origin: 'watchlist' }))).toBe('—');
		expect(marketChange(t({ entry_bias: 'neutral', exit_bias: 'bearish' }))).toBe('Neutral → Bearish');
	});
});

describe('paging', () => {
	it('cuts pages and never runs past the end', () => {
		const rows = Array.from({ length: 12 }, (_, i) => i);
		expect(pageOf(rows, 0, 5)).toEqual({ rows: [0, 1, 2, 3, 4], page: 0, pages: 3, from: 0, to: 5 });
		expect(pageOf(rows, 9, 5)).toMatchObject({ rows: [10, 11], page: 2, to: 12 });
		expect(pageOf([], 0, 10)).toMatchObject({ rows: [], pages: 1, to: 0 });
	});
});

describe('what the market bias did', () => {
	const pair = (over: Partial<PaperTrade>) => [t({ variant: 'base', ...over }), t({ variant: 'bias', ...over })];
	const W = '2026-12-14';

	it('names the source of the reading', () => {
		expect(marketSource(t({ bias_mode: 'auto', bias_source: 'matrix' }))).toBe('Engine bias');
		expect(marketSource(t({ bias_mode: 'auto', bias_source: 'rq_breadth' }))).toBe('RQ breadth');
		expect(marketSource(t({ bias_mode: 'manual' }))).toBe('set by you');
		expect(marketSource(t({}))).toBe('');
		expect(marketSource(t({ bias_mode: 'auto', origin: 'watchlist' }))).toBe('');
	});

	it('says so when nothing was held back, or the setting was off', () => {
		expect(biasEffect(pair({}), 'credit', W, true)).toContain('held back no trades');
		expect(biasEffect(pair({}), 'credit', W, false)).toContain('was off');
		expect(biasEffect([], 'credit', W, true)).toBe('');
	});

	it('counts what was held back and both results', () => {
		const all = [...pair({ pnl: 10 }), t({ variant: 'base', symbol: 'LRCX', pnl: 32 })];
		expect(biasEffect(all, 'credit', W, true)).toBe(
			'Market bias held back or delayed 1 trade this week: +$10.00 with it, +$42.00 without.'
		);
		const early = [t({ variant: 'base', pnl: 10 }), t({ variant: 'bias', pnl: 4 })];
		expect(biasEffect(early, 'credit', W, true)).toContain('closed some trades at a different time');
	});
});

describe('cautious P&L', () => {
	const q = { entry_bid: 0.2, entry_ask: 0.6, exit_bid: 0, exit_ask: 0.2 };
	it('fills halfway to the worst price, both ways', () => {
		// credit: sold 0.40 → 0.30, bought back 0.10 → 0.15
		expect(cautiousPnl(t({ ...q, pnl: 30 }))).toBe(15);
		// debit: bought 0.40 → 0.50, sold 0.10 → 0.05
		expect(cautiousPnl(t({ ...q, kind: 'debit', structure: 'buy_bull_call', pnl: -30 }))).toBe(-45);
	});
	it('never prices a spread below zero or above its width', () => {
		// bid −0.50 counts as 0, ask 1.80 on a $1-wide spread as 1.00
		expect(cautiousPnl(t({ entry_bid: -0.5, entry_ask: 1.3, exit_bid: -1, exit_ask: 1.8 }))).toBe(-35);
	});
	it('is never better than the normal P&L, even when the mid itself is out of range', () => {
		// $1 wide, closed at a 1.10 mid: the ask is held to 1.00, which must not cheapen the buy-back
		expect(cautiousPnl(t({ entry_bid: 0.4, entry_ask: 0.4, exit_debit: 1.1, exit_bid: 0.4, exit_ask: 1.8 }))).toBe(-70);
		const debit = { kind: 'debit', structure: 'buy_bull_call', entry_bid: 0.4, entry_ask: 0.4 } as const;
		expect(cautiousPnl(t({ ...debit, exit_debit: -0.1, exit_bid: -0.5, exit_ask: 0.3 }))).toBe(-50);
	});
	it('has no number while open or without saved quotes, and keeps news fills as they are', () => {
		expect(cautiousPnl(t({ ...q, status: 'open', exit_debit: null }))).toBeNull();
		expect(cautiousPnl(t({ ...q, entry_bid: null, entry_ask: null }))).toBeNull();
		const news = { origin: 'watchlist', kind: 'debit', structure: 'buy_call', short_strike: null } as const;
		expect(cautiousPnl(t({ ...news, entry_credit: 1, exit_debit: 1.4 }))).toBe(40);
		// a confirmed move fills the same way (at the ask, out at the bid)
		expect(cautiousPnl(t({ ...news, origin: 'move', entry_credit: 1, exit_debit: 1.4 }))).toBe(40);
	});
	it('lists a confirmed move with the news trades, labelled paper only', () => {
		const move = t({ id: 'm1', origin: 'move', kind: 'debit', structure: 'buy_call', short_strike: null });
		const news = t({ id: 'w1', origin: 'watchlist', kind: 'debit', structure: 'buy_call', short_strike: null });
		const rq = t({ id: 'r1' });
		const ids = (source: 'all' | 'rq' | 'watchlist', s: 'credit' | 'debit' | 'all' = 'all') =>
			viewTrades([move, news, rq], s, false, source).map((r) => r.id);
		expect(ids('watchlist')).toEqual(['m1', 'w1']);
		expect(ids('rq')).toEqual(['r1']); // it was filtered as an overnight trade before
		expect(ids('all')).toEqual(['m1', 'w1', 'r1']);
		expect(ids('all', 'credit')).toEqual(['r1']); // long options, never in the credit view
		expect(originGroup(move)).toBe('watchlist');
		expect(originGroup(rq)).toBe('rq');
		expect(ORIGIN_LABEL.move).toBe('Confirmed move · paper only');
		// the overnight-only columns stay empty for it, as for a news trade
		expect(callChange(move)).toBe('—');
		expect(marketChange(move)).toBe('—');
	});
	it('totals both results over the same trades', () => {
		expect(cautiousTotal([t({ ...q, pnl: 30 }), t({ pnl: 99 })])).toEqual({ count: 1, mid: 30, cautious: 15 });
	});
});
