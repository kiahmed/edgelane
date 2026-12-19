import { describe, expect, it } from 'vitest';
import {
	addWeeks,
	maxLoss,
	mondayOf,
	summarize,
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
});
