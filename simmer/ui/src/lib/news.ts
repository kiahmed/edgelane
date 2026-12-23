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
	latest: NewsItem | null;
	items: NewsItem[];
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

export function dirArrow(d: Dir | undefined): string {
	return d === 'up' ? '▲' : d === 'down' ? '▼' : '•';
}

export function dirWord(d: Dir | undefined): string {
	return d === 'up' ? 'up' : d === 'down' ? 'down' : 'no clear direction';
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

/** Plain-words label for the readiness day signal. */
export function signalLabel(sig: DaySignal | null | undefined): string {
	if (!sig) return 'No news read';
	switch (sig.state) {
		case 'none':
			return 'Quiet — nothing material today';
		case 'material_up':
			return sig.confirmed ? 'Bullish news, stock confirmed' : 'Bullish news';
		case 'material_down':
			return sig.confirmed ? 'Bearish news, stock confirmed' : 'Bearish news';
		case 'mixed':
			return sig.confirmed ? 'Mixed news, a move confirmed' : 'Mixed news';
		case 'unconfirmed':
			return 'News, but the stock did not follow';
		case 'not_listening':
			return 'Not listening yet today';
		default:
			return 'News read unavailable';
	}
}

/** Signed sentiment, e.g. "+0.42" / "−0.52" / "—". */
export function fmtSentiment(s: number | null | undefined): string {
	if (s == null || !Number.isFinite(s)) return '—';
	return (s >= 0 ? '+' : '−') + Math.abs(s).toFixed(2);
}
