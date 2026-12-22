// Paper account math for the Performance tab. The backend only records trades
// (app/simmer_paper.py); balance, the week view and the win rate are worked out here.

export interface PaperTrade {
	id: string;
	symbol: string;
	session_date: string; // YYYY-MM-DD, the trading day it was opened
	structure: 'sell_bull_put' | 'sell_bear_call' | 'buy_bull_call' | 'buy_bear_put' | 'buy_call' | 'buy_put';
	/** where it came from: rq (overnight movers, Path B) or watchlist (Path A2) */
	origin?: 'rq' | 'watchlist';
	/** credit spread, or its debit shadow (same direction, opened and closed with it) */
	kind?: 'credit' | 'debit';
	/** base = the engine's call; bias = with the user's market bias for that day */
	variant?: 'base' | 'bias';
	entry_grade?: string | null;
	exit_grade?: string | null;
	/** the user's market bias when it opened / closed (null = none) */
	entry_bias?: string | null;
	exit_bias?: string | null;
	bias_mode?: 'auto' | 'manual' | null;
	bias_source?: 'rq_breadth' | 'matrix' | null;
	/** auto: how many times the bias reading changed that day before it opened */
	bias_changes?: number | null;
	expiration: string;
	/** null for a single long option (buy_call / buy_put) */
	short_strike: number | null;
	long_strike: number;
	qty: number;
	/** price per share at entry: credit received, or debit paid for a debit spread */
	entry_credit: number;
	entry_at: string;
	entry_conf: number | null;
	entry_spot: number | null;
	exit_debit: number | null;
	exit_at: string | null;
	exit_spot: number | null;
	exit_reason: 'exit' | 'flip' | 'close' | 'stop' | 'target' | 'expired' | null;
	exit_call: string | null;
	pnl: number | null;
	status: 'open' | 'closed';
	source: 'live' | 'backtest';
}

export interface PaperAccount {
	starting_balance: number;
	paper_enabled: boolean;
	broker: 'webull' | 'tradier' | 'snaptrade' | null;
	created_at: string;
}

/** Totals of trades rolled off after 90 days, per strategy and view. */
export interface PaperCarried {
	kind: 'credit' | 'debit';
	variant: 'base' | 'bias';
	pnl: number;
	backtest_pnl: number;
	trades: number;
	wins: number;
}

export interface BiasDay {
	session_date: string;
	mode: 'auto' | 'manual';
	bias: string | null;
	source?: 'rq_breadth' | 'matrix';
}

export type Strategy = 'credit' | 'debit' | 'all';

/** The trades one view shows: the strategy picked, with or without the market bias. */
export function viewTrades(trades: PaperTrade[], strategy: Strategy, withBias: boolean): PaperTrade[] {
	const variant = withBias ? 'bias' : 'base';
	return trades.filter(
		(t) =>
			(t.variant ?? 'base') === variant &&
			(strategy === 'all' || (t.kind ?? 'credit') === strategy)
	);
}

/** The rolled-off totals for the same view. */
export function viewCarried(carried: PaperCarried[], strategy: Strategy, withBias: boolean) {
	const variant = withBias ? 'bias' : 'base';
	const rows = carried.filter((c) => c.variant === variant && (strategy === 'all' || c.kind === strategy));
	const add = (k: 'pnl' | 'backtest_pnl' | 'trades' | 'wins') =>
		rows.reduce((s, c) => s + Number(c[k] ?? 0), 0);
	return { pnl: add('pnl'), backtest: add('backtest_pnl'), trades: add('trades'), wins: add('wins') };
}

export const BIAS_LABEL: Record<string, string> = {
	bullish: 'Bullish',
	mild_bullish: 'Mild bullish',
	neutral: 'Neutral',
	mild_bearish: 'Mild bearish',
	bearish: 'Bearish'
};

const DAY = 86_400_000;
const iso = (d: Date): string => d.toISOString().slice(0, 10);
const utc = (s: string): Date => new Date(s.slice(0, 10) + 'T00:00:00Z');

/** The Monday of the week holding `day` (YYYY-MM-DD in, YYYY-MM-DD out). */
export function mondayOf(day: string): string {
	const d = utc(day);
	return iso(new Date(d.getTime() - ((d.getUTCDay() + 6) % 7) * DAY));
}

export const addWeeks = (monday: string, n: number): string =>
	iso(new Date(utc(monday).getTime() + n * 7 * DAY));

/** Today in New York, YYYY-MM-DD. */
export const todayET = (now: Date = new Date()): string =>
	now.toLocaleDateString('en-CA', { timeZone: 'America/New_York' });

/** 'Dec 14 – Dec 18, 2026' for the Monday–Friday week. */
export function weekLabel(monday: string): string {
	const f = (d: Date) =>
		d.toLocaleDateString('en-US', {
			month: 'short',
			day: 'numeric',
			timeZone: 'UTC',
		});
	const fri = new Date(utc(monday).getTime() + 4 * DAY);
	return `${f(utc(monday))} – ${f(fri)}, ${fri.getUTCFullYear()}`;
}

/** Trades opened in the Monday–Sunday week starting `monday`, oldest first. */
export function weekTrades(trades: PaperTrade[], monday: string): PaperTrade[] {
	const end = addWeeks(monday, 1);
	return trades
		.filter((t) => t.session_date >= monday && t.session_date < end)
		.sort((a, b) => a.entry_at.localeCompare(b.entry_at));
}

/** Dollars at risk if the spread goes fully against it: (width − credit) × 100 × qty for a
 *  credit spread, the debit paid × 100 × qty for a debit spread. */
export const maxLoss = (t: PaperTrade): number => {
	const per =
		(t.kind ?? 'credit') === 'debit'
			? t.entry_credit
			: Math.abs((t.short_strike ?? t.long_strike) - t.long_strike) - t.entry_credit;
	return Math.round(per * 100 * (t.qty || 1) * 100) / 100;
};

export interface PaperSummary {
	balance: number;
	realized: number;
	closed: number;
	wins: number;
	winRate: number | null;
	open: number;
	atRisk: number;
	/** the part of `realized` that came from backtest rows (replayed, not traded live) */
	backtest: number;
}

export function summarize(
	trades: PaperTrade[],
	starting: number,
	carried: { pnl?: number; backtest?: number; trades?: number; wins?: number } = {}
): PaperSummary {
	const closed = trades.filter((t) => t.status === 'closed' && t.pnl != null);
	const open = trades.filter((t) => t.status === 'open');
	const realized =
		Math.round(
			(closed.reduce((s, t) => s + Number(t.pnl), 0) + Number(carried.pnl ?? 0)) * 100
		) / 100;
	const wins = closed.filter((t) => Number(t.pnl) > 0).length + Number(carried.wins ?? 0);
	const count = closed.length + Number(carried.trades ?? 0);
	const backtest = closed
		.filter((t) => t.source === 'backtest')
		.reduce((s, t) => s + Number(t.pnl), Number(carried.backtest ?? 0));
	return {
		balance: Math.round((Number(starting) + realized) * 100) / 100,
		realized,
		closed: count,
		wins,
		winRate: count ? wins / count : null,
		open: open.length,
		atRisk: Math.round(open.reduce((s, t) => s + maxLoss(t), 0) * 100) / 100,
		backtest: Math.round(backtest * 100) / 100
	};
}

export const usd = (v: number | null | undefined, sign = false): string => {
	if (v == null || Number.isNaN(Number(v))) return '—';
	const n = Number(v);
	const s = Math.abs(n).toLocaleString('en-US', {
		style: 'currency',
		currency: 'USD',
	});
	return n < 0 ? `−${s}` : sign && n > 0 ? `+${s}` : s;
};

export const STRUCTURE_LABEL: Record<string, string> = {
	sell_bull_put: 'Bull put',
	sell_bear_call: 'Bear call',
	buy_bull_call: 'Bull call debit',
	buy_bear_put: 'Bear put debit',
	buy_call: 'Long call',
	buy_put: 'Long put'
};

/** "180/179" for a spread, "181" for a single option. */
export const strikes = (t: { short_strike: number | null; long_strike: number }): string =>
	t.short_strike == null ? `${t.long_strike}` : `${t.short_strike}/${t.long_strike}`;

export const ORIGIN_LABEL: Record<string, string> = {
	rq: 'RQ',
	watchlist: 'Watchlist'
};

/** The engine's call the trade was opened on → what it was when it closed. */
export function callChange(t: PaperTrade): string {
	const side: Record<string, string> = {
		sell_bull_put: 'Bull put',
		buy_bull_call: 'Bull put',
		sell_bear_call: 'Bear call',
		buy_bear_put: 'Bear call'
	};
	const was = side[t.structure];
	if (!was || (t.origin ?? 'rq') !== 'rq') return '—';
	if (t.status === 'open') return was;
	const now: Record<string, string> = { ...side, wait: 'Wait', skip: 'Skip' };
	return `${was} → ${t.exit_reason === 'close' ? was : (now[t.exit_call ?? ''] ?? '—')}`;
}

/** The overall market when it opened → when it closed; "off" = the setting was off. */
export function marketChange(t: PaperTrade): string {
	const word = (b: string | null | undefined) => (b ? (BIAS_LABEL[b] ?? b) : 'off');
	return t.status === 'closed' ? `${word(t.entry_bias)} → ${word(t.exit_bias)}` : word(t.entry_bias);
}

export const EXIT_LABEL: Record<string, string> = {
	exit: 'Exit alert',
	flip: 'Call flipped',
	close: 'End of day',
	stop: 'Stop',
	target: 'Target',
	expired: 'Expired'
};
