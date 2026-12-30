// The dashboard card's "News" tab (backend app/path_a/listen/public_api.py, spec §18.15).
// One ticker's listening result today: the day's theme, the material news items and the
// listening-only watch result. Nothing here places a trade.
//
// Licensing default: no third-party text. An item shows OUR model's gist, the source
// name and a link to the original — never the publisher's headline or a post's text.
//
// Tab dot for the parent card: read `has_news` from `getNewsToday(symbol)` (or call
// `hasNews(symbol)`) and pass that first result to <NewsTab initial={…}> so the tab
// does not read it again. Reads of the same symbol in flight at once are shared.
import { getJSON } from './api';

export type NewsState = 'listening' | 'closed' | 'off' | 'excluded' | 'not_watched';
export type Dir = 'up' | 'down' | null;

export interface NewsItem {
	heard_at: string | null;
	source: string;
	gist: string | null;
	direction: Dir;
	materiality: number | null;
	outcome: string | null;
	tier: string | null;
	confirm_s: number | null;
	lead_s: number | null;
	url?: string | null;
}

export interface NewsToday {
	symbol: string;
	day: string;
	state: NewsState;
	opens_at: string | null;
	has_news: boolean;
	theme: { at: string | null; gist: string; direction: Dir }[];
	/** The newest material item, with its decision path, sentence and chart. */
	latest: RichItem | null;
	items: NewsItem[];
	/** Earlier rows today with our own words to show (material or not), newest first. */
	earlier?: RichItem[];
	/** Volume spikes with nothing more to say (no reason found, nothing traded): counted, not listed. */
	volume_spikes?: { before_open: number; since_open: number } | null;
	pills?: NewsPills | null;
	watch_result: {
		count: number;
		direction: Dir;
		tier: string | null;
		confirm_s: number | null;
		gist: string | null;
		source: string | null;
		at: string | null;
		listening_only: boolean;
		/** Whether a paper trade was booked for this move (no user data). */
		paper?: PaperResult | null;
	} | null;
	grading: {
		fav_pct_10: number | null;
		adv_pct_10: number | null;
		fav_pct_20: number | null;
		adv_pct_20: number | null;
	} | null;
	/** The day signal the credit-readiness board scores with (spec §18.17). */
	signal?: DaySignal | null;
}

export type NodeState = 'passed' | 'stopped' | 'neutral' | 'checking' | 'not_reached';
export type NodeKey = 'heard' | 'fresh' | 'relevant' | 'material' | 'stock' | 'options' | 'trade';

export interface PathNode {
	key: NodeKey;
	label: string;
	state: NodeState;
	/** A short figure: "4 s", "0.6 · down", "+0.31%". */
	value: string;
	/** Our own plain sentence for this step. */
	why: string;
}

export interface NewsSummary {
	tone: 'stopped' | 'confirmed' | 'checking' | 'neutral';
	/** The step it stopped at / is waiting on ("Stock"), or null. */
	at: string | null;
	text: string;
}

export interface NewsChart {
	/** When it was heard (minute 0). */
	t0: string;
	/** "bars" (1-min closes) or "follow_ups" (the saved +1…+20 min prices). */
	source: 'bars' | 'follow_ups';
	/** [minutes from heard, % vs the price when heard] */
	points: [number, number][];
	move_min: number | null;
	confirm_min: number | null;
}

export interface RichItem extends NewsItem {
	paper?: PaperResult | null;
	path?: PathNode[];
	summary?: NewsSummary | null;
	outcome_word?: string;
	chart?: NewsChart | null;
}

export interface NewsPills {
	/** e.g. ["Benzinga", "X 2", "SEC"] — what listens for this ticker. */
	sources: string[];
	heard_n: number;
	material_n: number;
	/** News items today a paper trade was booked for (no user data). */
	paper_booked_n: number;
}

export interface PaperResult {
	booked: boolean;
	/** e.g. "134P Dec 24" */
	contract: string | null;
	entry: number | null;
	reason: string | null;
}

/** "Paper trade: 134P Dec 24 @ $1.10" / "No paper trade: <reason>" (null when none). */
export function paperLine(p: PaperResult | null | undefined): string | null {
	if (!p) return null;
	if (p.booked) {
		const at = typeof p.entry === 'number' && Number.isFinite(p.entry) ? ` @ $${p.entry.toFixed(2)}` : '';
		return `Paper trade: ${p.contract ?? 'option'}${at}`;
	}
	return `No paper trade: ${p.reason || 'not booked'}`;
}

export type SignalState =
	| 'none'
	| 'material_up'
	| 'material_down'
	| 'mixed'
	| 'unconfirmed'
	| 'unknown'
	| 'not_listening';

export interface DaySignal {
	state: SignalState;
	sentiment: number | null;
	materiality: number | null;
	confirmed: boolean;
	tier: string | null;
	items_n: number | null;
}

const inflight = new Map<string, Promise<NewsToday>>();

/** Today's news for a ticker; concurrent reads of one symbol share a request. */
export function getNewsToday(symbol: string): Promise<NewsToday> {
	const key = symbol.toUpperCase();
	const hit = inflight.get(key);
	if (hit) return hit;
	const p = getJSON<NewsToday>(`/simmer/news/${encodeURIComponent(key)}/today`).finally(() =>
		inflight.delete(key)
	);
	inflight.set(key, p);
	return p;
}

/** True when the ticker has material news today (for a dot on the tab). Errors → false. */
export async function hasNews(symbol: string): Promise<boolean> {
	try {
		return (await getNewsToday(symbol)).has_news;
	} catch {
		return false;
	}
}

/** Plain-words tier labels. */
export const TIER_LABEL: Record<string, string> = {
	strong: 'Strong — stock and options agree',
	stock_only: 'Stock only — big volume move',
	flow_lead: 'Options moved first'
};

export function tierLabel(tier: string | null | undefined): string {
	if (!tier) return '';
	return TIER_LABEL[tier] ?? tier.replace(/_/g, ' ');
}

/** "HH:MM ET" for an ISO time (empty for missing / bad input). */
export function hhmmET(iso: string | null | undefined): string {
	if (!iso) return '';
	const t = new Date(iso);
	if (Number.isNaN(t.getTime())) return '';
	return (
		t.toLocaleTimeString('en-US', {
			timeZone: 'America/New_York',
			hour: 'numeric',
			minute: '2-digit',
			hour12: true
		}) + ' ET'
	);
}

/** "45 s" / "3 min" / "" */
export function fmtSeconds(s: number | null | undefined): string {
	if (s == null || !Number.isFinite(s) || s < 0) return '';
	if (s < 90) return `${Math.round(s)} s`;
	return `${Math.round(s / 60)} min`;
}

/** Materiality 0…1 → "high" / "medium" / "low". */
export function materialityWord(m: number | null | undefined): string {
	if (m == null || !Number.isFinite(m)) return '';
	if (m >= 0.75) return 'high';
	if (m >= 0.5) return 'medium';
	return 'low';
}

/** How the stock moved after a watch result: "+1.2% for / −0.1% against". */
export function moveAfter(fav: number | null | undefined, adv: number | null | undefined): string {
	const f = fav != null && Number.isFinite(fav) ? `+${fav.toFixed(1)}% with the call` : '';
	const a = adv != null && Number.isFinite(adv) ? `${adv.toFixed(1)}% against` : '';
	return [f, a].filter(Boolean).join(' · ');
}

/** The empty-state line for a state with nothing to show (null = show content). */
export function emptyLine(d: NewsToday): string | null {
	if (d.state === 'excluded') return 'Not listened to for this ticker.';
	if (d.state === 'off') return d.has_news ? null : 'News listening is off.';
	if (d.state === 'not_watched') return d.has_news ? null : 'Not on the news watch list.';
	if (!d.has_news) {
		if (d.state === 'closed')
			return `Listening is closed${d.opens_at ? ` until ${hhmmET(d.opens_at)}` : ''}. Nothing material heard today.`;
		return 'Nothing material heard yet today.';
	}
	return null;
}

/**
 * The one thing a ticker's news says to a user: is there a call, or not (owner,
 * 2026-12-30: "I asked for a summarized directional verdict … we are not chart gazing").
 * A direction appears ONLY here and only when the system made a call — a headline the
 * stock confirmed. A headline that merely reads "down" is not a call and carries no
 * arrow or colour anywhere on these pages.
 */
export interface NewsVerdict {
	tone: 'up' | 'down' | 'checking' | 'none';
	title: string;
	lines: string[];
}

/** An item counts as "being checked" only this long after it was heard: the confirm
 *  window plus a margin. A row left "checking" by a restart is not a check in progress. */
export const CHECKING_FOR_MS = 15 * 60_000;

const CALL_WORD = { up: 'bullish (calls)', down: 'bearish (puts)' } as const;

export function newsVerdict(d: NewsToday | null | undefined, now: number = Date.now()): NewsVerdict | null {
	if (!d) return null;
	const w = d.watch_result;
	if (w && (w.direction === 'up' || w.direction === 'down')) {
		// the time is in the title: a call confirmed at 8:05 AM must not read as a call for now
		const fired = (d.items ?? []).filter((it) => it.outcome === 'would_trade' && (it.direction === 'up' || it.direction === 'down'));
		const same = fired.filter((it) => it.direction === w.direction).length;
		const other = fired.find((it) => it.direction !== w.direction);
		const how = [tierLabel(w.tier), w.confirm_s != null ? `confirmed in ${fmtSeconds(w.confirm_s)}` : ''].filter(Boolean);
		const after = d.grading ? moveAfter(d.grading.fav_pct_20, d.grading.adv_pct_20) : '';
		return {
			tone: w.direction,
			title: `${w.at ? `Signal at ${hhmmET(w.at)}` : 'Signal'}: ${CALL_WORD[w.direction]}`,
			lines: [
				w.gist ?? '',
				how.join(' · '),
				paperLine(w.paper) ?? '',
				after ? `+20 min: ${after}` : '',
				same > 1 ? `${same} ${w.direction === 'up' ? 'bullish' : 'bearish'} signals today.` : '',
				other ? `Earlier today${other.heard_at ? ` (${hhmmET(other.heard_at)})` : ''}: a ${CALL_WORD[other.direction as 'up' | 'down']} signal.` : ''
			].filter(Boolean)
		};
	}
	// not listened to at all, with nothing heard: the plain line says so (emptyLine)
	if (!d.has_news && (d.state === 'excluded' || d.state === 'off' || d.state === 'not_watched')) return null;
	const checking = [d.latest, ...(d.earlier ?? [])].some((it) => {
		if (it?.summary?.tone !== 'checking' || !it.heard_at) return false;
		const age = now - Date.parse(it.heard_at);
		return Number.isFinite(age) && age <= CHECKING_FOR_MS;
	});
	if (checking) return { tone: 'checking', title: 'Checking a headline now', lines: ['No signal yet.'] };
	// a confirmed move (no news behind it) that booked a paper trade is not a news signal,
	// but "nothing happened" above "Paper · 1 booked" would contradict itself
	if ((d.pills?.paper_booked_n ?? 0) > 0)
		return { tone: 'none', title: 'No news signal today', lines: ['A confirmed move booked a paper trade — see below.'] };
	// true whichever check it stopped at: the stock, the options, the close, an error
	const why = d.has_news ? 'News was heard, but it was not confirmed.' : 'Nothing that matters was heard.';
	const closed = d.state === 'closed' ? `Listening is closed${d.opens_at ? ` until ${hhmmET(d.opens_at)}` : ''}.` : '';
	return { tone: 'none', title: 'No signal today', lines: [[why, closed].filter(Boolean).join(' ')] };
}

// ------------------------------------------------------------- the path --

/** One line per step for the tooltip (what the step asks). */
export const NODE_HELP: Record<NodeKey, string> = {
	heard: 'picked up from a watched source',
	fresh: 'recent enough to act on',
	relevant: 'about this company, and new today',
	material: 'strong enough to move the stock, with a clear direction',
	stock: 'did the price follow on heavy volume within 5 minutes?',
	options: 'did option prices back the move?',
	trade: 'a paper trade when everything agrees'
};

export const STATE_WORD: Record<NodeState, string> = {
	passed: 'Passed',
	stopped: 'Stopped here',
	neutral: "Neutral, didn't block",
	checking: 'Checking now',
	not_reached: 'Not reached'
};

export const LEGEND: NodeState[] = ['passed', 'stopped', 'neutral', 'checking', 'not_reached'];

export function nodeGlyph(s: NodeState): string {
	return s === 'passed' ? '✓' : s === 'stopped' ? '✕' : s === 'neutral' ? '–' : s === 'checking' ? '…' : '·';
}

/** "Stock — did the price follow…? The price rose 0.31% instead of falling." */
export function nodeTitle(n: PathNode): string {
	const help = NODE_HELP[n.key] ?? '';
	const why = n.why || (n.state === 'not_reached' ? 'Not reached.' : STATE_WORD[n.state]);
	const lead = /[?.!]$/.test(help) ? help : `${help}.`;
	return `${n.label}: ${lead} ${why}`;
}

// ------------------------------------------------------------- the pills --

export function listeningPill(d: Pick<NewsToday, 'state' | 'opens_at'>): {
	text: string;
	tone: 'on' | 'idle';
	title: string;
} {
	switch (d.state) {
		case 'listening':
			return { text: 'Listening', tone: 'on', title: 'Listening 07:00–16:00 ET on trading days' };
		case 'closed':
			return {
				text: d.opens_at ? `Closed until ${hhmmET(d.opens_at)}` : 'Closed',
				tone: 'idle',
				title: 'Listening runs 07:00–16:00 ET on trading days'
			};
		case 'excluded':
			return { text: 'Not listened to', tone: 'idle', title: 'This ticker is excluded from news listening' };
		case 'not_watched':
			return { text: 'Not on the watch list', tone: 'idle', title: 'Only watched tickers are listened to' };
		default:
			return { text: 'Listening off', tone: 'idle', title: 'News listening is switched off' };
	}
}

export function sourcesPill(labels: string[] | null | undefined): string | null {
	return labels && labels.length ? `Sources · ${labels.join(' · ')}` : null;
}

export function heardPill(p: NewsPills | null | undefined): string | null {
	if (!p) return null;
	return `Heard today · ${p.material_n} material / ${p.heard_n}`;
}

export function paperPill(p: NewsPills | null | undefined): string | null {
	if (!p) return null;
	return p.paper_booked_n > 0 ? `Paper · ${p.paper_booked_n} booked` : 'Paper · none';
}

/** "12:05 PM ET · X · @deitaone · heard in 4 s" */
export function heardMeta(it: NewsItem): string {
	const lag = it.lead_s != null && it.lead_s >= 0 ? `heard in ${fmtSeconds(it.lead_s)}` : '';
	return [hhmmET(it.heard_at), it.source, lag].filter(Boolean).join(' · ');
}

// ------------------------------------------------------------- the chart --

/** "12:03" in ET from an ISO time plus minutes ("" for bad input). */
export function clockAt(iso: string | null | undefined, plusMin = 0): string {
	if (!iso) return '';
	const t = new Date(iso);
	if (Number.isNaN(t.getTime())) return '';
	return new Date(t.getTime() + plusMin * 60_000).toLocaleTimeString('en-US', {
		timeZone: 'America/New_York',
		hour: 'numeric',
		minute: '2-digit',
		hour12: true
	}).replace(/\s?[AP]M$/, '');
}

export interface ChartGeo {
	line: string;
	zeroY: number;
	heardX: number;
	moveX: number | null;
	confirmX: number | null;
	heardLabel: string;
	moveLabel: string;
	aria: string;
}

/** The SVG geometry for a chart in a w×h box (null when it cannot be drawn). */
export function chartGeo(c: NewsChart | null | undefined, symbol: string, w = 660, h = 80): ChartGeo | null {
	const pts = (c?.points ?? []).filter(
		(p) => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1])
	);
	if (!c || pts.length < 2) return null;
	const xs = pts.map((p) => p[0]).concat([0]);
	const ys = pts.map((p) => p[1]).concat([0]);
	const x0 = Math.min(...xs);
	const x1 = Math.max(...xs);
	let y0 = Math.min(...ys);
	let y1 = Math.max(...ys);
	if (y1 - y0 < 0.1) {
		y0 -= 0.05;
		y1 += 0.05;
	}
	const top = 16;
	const bottom = h - 10;
	const sx = (x: number) => (x1 === x0 ? w / 2 : ((x - x0) / (x1 - x0)) * w);
	const sy = (y: number) => bottom - ((y - y0) / (y1 - y0)) * (bottom - top);
	const r = (v: number) => Math.round(v * 10) / 10;
	const inX = (m: number | null) => (m != null && Number.isFinite(m) && m >= x0 && m <= x1 ? r(sx(m)) : null);
	const last = pts[pts.length - 1][1];
	const move = last >= 0 ? `up ${last.toFixed(2)}%` : `down ${Math.abs(last).toFixed(2)}%`;
	return {
		line: pts.map((p) => `${r(sx(p[0]))},${r(sy(p[1]))}`).join(' '),
		zeroY: r(sy(0)),
		heardX: r(sx(0)),
		moveX: inX(c.move_min),
		confirmX: inX(c.confirm_min),
		heardLabel: `heard ${clockAt(c.t0)}`,
		moveLabel: c.move_min != null ? `move ${clockAt(c.t0, c.move_min)}` : '',
		aria: `${symbol} price from ${clockAt(c.t0, x0)} to ${clockAt(c.t0, x1)}, ${move} from when the news was heard`
	};
}

/** The one line for today's plain volume spikes: "4 volume spikes before the open · 2 since the open". */
export function spikesLine(v: NewsToday['volume_spikes']): string {
	const n = (x: unknown) => (typeof x === 'number' && x > 0 ? Math.floor(x) : 0);
	const before = n(v?.before_open);
	const since = n(v?.since_open);
	const word = (k: number) => `${k} volume spike${k === 1 ? '' : 's'}`;
	if (before && since) return `${word(before)} before the open · ${since} since the open`;
	if (before) return `${word(before)} before the open`;
	if (since) return `${word(since)} since the open`;
	return '';
}
