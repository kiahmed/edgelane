// Paper account math for the Performance tab. The backend only records trades
// (app/simmer_paper.py); balance, the week view and the win rate are worked out here.

export interface PaperTrade {
	id: string;
	symbol: string;
	session_date: string; // YYYY-MM-DD, the trading day it was opened
	structure: 'sell_bull_put' | 'sell_bear_call' | 'buy_bull_call' | 'buy_bear_put' | 'buy_call' | 'buy_put';
	/** rq: overnight · watchlist: a news signal · move: a confirmed move, paper only (never sent to a broker) */
	origin?: 'rq' | 'watchlist' | 'move';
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
	/** the whole position's bid / ask per share at open and close; null = not recorded */
	entry_bid?: number | null;
	entry_ask?: number | null;
	exit_bid?: number | null;
	exit_ask?: number | null;
	status: 'open' | 'closed';
	source: 'live' | 'backtest';
}

export interface PaperAccount {
	starting_balance: number;
	paper_enabled: boolean;
	broker: 'webull' | 'tradier' | 'snaptrade' | null;
	created_at: string;
	/** news trades' exits, % of the entry premium; null = the default (25 / 40) */
	watchlist_sl_pct?: number | null;
	watchlist_tp_pct?: number | null;
}

/** News trades' exit defaults and bounds (the backend's; migration 0059). */
export const NEWS_EXITS = {
	sl: { default: 25, min: 5, max: 90 },
	tp: { default: 40, min: 5, max: 500 }
} as const;

/** A typed exit % → the number to save, null to clear (the default), or an error. */
export function parseExitPct(
	raw: string,
	which: 'sl' | 'tp'
): { ok: true; value: number | null } | { ok: false; error: string } {
	const b = NEWS_EXITS[which];
	const v = raw.trim();
	if (v === '') return { ok: true, value: null };
	const n = Number(v);
	if (!Number.isFinite(n) || n < b.min || n > b.max)
		return { ok: false, error: `${which === 'sl' ? 'Stop loss' : 'Take profit'} must be ${b.min}–${b.max}%` };
	return { ok: true, value: Math.round(n * 100) / 100 };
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

/** Which of the two lists a trade belongs to: the overnight one, or the news one (every other origin). */
export function originGroup(t: Pick<PaperTrade, 'origin'>): 'rq' | 'watchlist' {
	return (t.origin ?? 'rq') === 'rq' ? 'rq' : 'watchlist';
}

/** The trades one view shows: the strategy picked, with or without the market bias. */
export function viewTrades(
	trades: PaperTrade[],
	strategy: Strategy,
	withBias: boolean,
	source: Source = 'all'
): PaperTrade[] {
	const variant = withBias ? 'bias' : 'base';
	return trades.filter((t) => {
		// every origin that is not the overnight one is listed with the news trades — a
		// confirmed move too (it was filtered as an overnight trade, and missing under "news")
		const group = originGroup(t);
		if (source !== 'all' && group !== source) return false;
		// news trades have no market-bias twin (one row each) and are always long options
		if (group === 'watchlist') return source === 'watchlist' || strategy !== 'credit';
		return (t.variant ?? 'base') === variant && (strategy === 'all' || (t.kind ?? 'credit') === strategy);
	});
}

/** Where a trade came from: news (the listeners) or overnight movers (RQ). */
export type Source = 'all' | 'watchlist' | 'rq';

/** The tickers in these trades, A–Z. */
export const tickersOf = (trades: PaperTrade[]): string[] => [...new Set(trades.map((t) => t.symbol))].sort();

/** Return on the money at risk: P&L ÷ the debit paid (or a credit spread's max loss). */
export function returnPct(t: PaperTrade): number | null {
	if (t.status !== 'closed' || t.pnl == null) return null;
	const basis = maxLoss(t);
	return basis > 0 ? Math.round((Number(t.pnl) / basis) * 1000) / 10 : null;
}

/** Minutes held (to now while open). */
export function holdMin(t: PaperTrade, now: number = Date.now()): number | null {
	const a = Date.parse(t.entry_at);
	const b = t.exit_at ? Date.parse(t.exit_at) : now;
	return Number.isFinite(a) && Number.isFinite(b) ? Math.max(0, Math.round((b - a) / 60_000)) : null;
}

export const fmtHold = (m: number | null): string =>
	m == null ? '—' : m < 60 ? `${m}m` : `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;

export type SortKey = 'opened' | 'ticker' | 'pnl' | 'ret' | 'hold';

/** Sorted copy; missing values (open trades' P&L) always last. Ties → newest first. */
export function sortTrades(trades: PaperTrade[], key: SortKey, dir: 'asc' | 'desc', now: number = Date.now()): PaperTrade[] {
	const val = (t: PaperTrade): number | string | null =>
		key === 'opened'
			? t.entry_at
			: key === 'ticker'
				? t.symbol
				: key === 'pnl'
					? t.status === 'closed' && t.pnl != null ? Number(t.pnl) : null
					: key === 'ret'
						? returnPct(t)
						: holdMin(t, now);
	const sign = dir === 'asc' ? 1 : -1;
	return [...trades].sort((a, b) => {
		const x = val(a);
		const y = val(b);
		if (x == null || y == null) {
			if (x == null && y == null) return b.entry_at.localeCompare(a.entry_at);
			return x == null ? 1 : -1;
		}
		const c = typeof x === 'string' ? x.localeCompare(y as string) : x - (y as number);
		return c !== 0 ? sign * c : b.entry_at.localeCompare(a.entry_at);
	});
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

/** The P&L with worse fills: each side fills halfway between the mid and the worst price (sold at
 *  the bid, bought at the ask). Null while open or when the quotes were not saved. News trades
 *  already buy at the ask and sell at the bid, so a price with no saved quote is kept as it is. */
export function cautiousPnl(t: PaperTrade): number | null {
	if (t.status !== 'closed' || t.exit_debit == null) return null;
	const debit = (t.kind ?? 'credit') === 'debit';
	const top = t.short_strike == null ? Infinity : Math.abs(t.short_strike - t.long_strike);
	const fill = (px: number, bid: number | null | undefined, ask: number | null | undefined, buy: boolean) => {
		if (bid == null || ask == null) return originGroup(t) === 'watchlist' ? Number(px) : null;
		const held = Math.min(Math.max(Number(buy ? ask : bid), 0), top); // never worth < 0 or > the width
		const worst = buy ? Math.max(held, Number(px)) : Math.min(held, Number(px)); // never a better fill
		return (Number(px) + worst) / 2;
	};
	const open = fill(t.entry_credit, t.entry_bid, t.entry_ask, debit);
	const close = fill(t.exit_debit, t.exit_bid, t.exit_ask, !debit);
	if (open == null || close == null) return null;
	return Math.round((debit ? close - open : open - close) * 100 * (t.qty || 1) * 100) / 100;
}

/** Both results over the same trades: those whose quotes were saved. */
export function cautiousTotal(trades: PaperTrade[]): { count: number; mid: number; cautious: number } {
	const out = { count: 0, mid: 0, cautious: 0 };
	for (const t of trades) {
		const c = cautiousPnl(t);
		if (c == null || t.pnl == null) continue;
		out.count++;
		out.mid += Number(t.pnl);
		out.cautious += c;
	}
	out.mid = Math.round(out.mid * 100) / 100;
	out.cautious = Math.round(out.cautious * 100) / 100;
	return out;
}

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
	rq: 'Overnight',
	watchlist: 'News',
	move: 'Confirmed move · paper only'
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
	if ((t.origin ?? 'rq') !== 'rq') return '—'; // the setting never touches news trades
	const word = (b: string | null | undefined) => (b ? (BIAS_LABEL[b] ?? b) : 'off');
	return t.status === 'closed' ? `${word(t.entry_bias)} → ${word(t.exit_bias)}` : word(t.entry_bias);
}

/** Where the market reading came from, for the trade that used it. */
export function marketSource(t: PaperTrade): string {
	if ((t.origin ?? 'rq') !== 'rq' || !t.bias_mode) return '';
	if (t.bias_mode === 'manual') return 'set by you';
	return t.bias_source === 'matrix' ? 'Engine bias' : 'RQ breadth';
}

/** One plain line: what the market bias changed in one week of overnight trades. */
export function biasEffect(trades: PaperTrade[], strategy: Strategy, monday: string, on: boolean): string {
	const base = weekTrades(viewTrades(trades, strategy, false, 'rq'), monday);
	const bias = weekTrades(viewTrades(trades, strategy, true, 'rq'), monday);
	if (!base.length && !bias.length) return '';
	if (!on) return 'Market bias was off this week, so the results are the same with and without it.';
	const total = (ts: PaperTrade[]) =>
		Math.round(ts.reduce((s, t) => s + (t.status === 'closed' ? Number(t.pnl ?? 0) : 0), 0) * 100) / 100;
	const near = (a: PaperTrade, b: PaperTrade) =>
		a.symbol === b.symbol &&
		a.structure === b.structure &&
		Math.abs(Date.parse(a.entry_at) - Date.parse(b.entry_at)) < 60_000;
	const held = base.filter((t) => !bias.some((x) => near(t, x))).length;
	const [w, wo] = [total(bias), total(base)];
	if (!held && w === wo)
		return 'Market bias held back no trades this week: none went against a strong market after 10:00 AM. The results are the same with and without it.';
	const what = held
		? `held back or delayed ${held} trade${held === 1 ? '' : 's'}`
		: 'closed some trades at a different time';
	return `Market bias ${what} this week: ${usd(w, true)} with it, ${usd(wo, true)} without.`;
}

export const PAGE_SIZES = [5, 10, 15];

/** One page of rows (0-based). A page past the end shows the last one. */
export function pageOf<T>(rows: T[], page: number, size: number) {
	const pages = Math.max(1, Math.ceil(rows.length / size));
	const at = Math.min(Math.max(0, page), pages - 1);
	const from = at * size;
	return { rows: rows.slice(from, from + size), page: at, pages, from, to: Math.min(from + size, rows.length) };
}

export const EXIT_LABEL: Record<string, string> = {
	exit: 'Exit alert',
	flip: 'Call flipped',
	close: 'End of day',
	stop: 'Stop',
	target: 'Target',
	expired: 'Expired'
};
