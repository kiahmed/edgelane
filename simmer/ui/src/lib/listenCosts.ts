// The Listeners page's "Sources & costs" view: what each listening source connects to,
// how often it is read, and what it has cost today and since the first record
// (GET /simmer/path-a/listen/costs — admin only). Pure helpers here; the table is
// ListenCosts.svelte.
import { getJSON, postJSON } from './api';

export interface Pace {
	label: string;
	seconds: number;
	/** the name sent to change it; null = cannot be changed */
	setting: string | null;
	/** the lowest and highest seconds it accepts */
	min?: number | null;
	max?: number | null;
	/** what it goes back to when the page's own value is removed */
	default?: number | null;
}

export interface CostSource {
	key: string;
	name: string;
	connects_to: string;
	how: 'stream' | 'poll' | 'on demand' | string;
	billing: string;
	/** charged per use */
	paid: boolean;
	/** true = set, false = missing, null = needs none */
	credential: boolean | null;
	state: string | null;
	detail: string;
	connected_at: string | null;
	last_item_at: string | null;
	pace: Pace[];
	/** null = could not be read (never shown as 0) */
	today_usd: number | null;
	since_usd: number | null;
	since_day: string | null;
	today: Record<string, number> | null;
}

export interface ListenCosts {
	day: string;
	sources: CostSource[];
	total: { today_usd: number | null; since_usd: number | null; since_day: string | null };
	x_prices: { post_usd: number; lookup_usd: number };
	call_history_days: number;
	/** finished days are kept for good (false: an AI total covers the last 90 days only) */
	kept_for_good?: boolean;
	/** the pace settings changed on this page */
	pace_set?: string[];
}

export const getListenCosts = () => getJSON<ListenCosts>('/simmer/path-a/listen/costs');

/** Change how often a polled source is read; `seconds` null = back to the default. */
export const setListenPace = (row: { setting: string; seconds: number | null }) =>
	postJSON<{ ok: boolean; pace: Record<string, number> }>('/simmer/path-a/listen/pace', row);

/** What was typed for a pace → the seconds to send, or why not. A bound input may hand
 *  over a number, or null when emptied — never only a string (review 2026-12-29). */
export function paceInput(
	text: string | number | null | undefined,
	p: Pick<Pace, 'min' | 'max'>
): { seconds: number } | { error: string } {
	const t = String(text ?? '').trim();
	const v = Number(t);
	if (!t || !Number.isFinite(v)) return { error: 'a number of seconds' };
	const lo = p.min ?? 1;
	const hi = p.max ?? 86_400;
	if (v < lo || v > hi) return { error: `between ${lo} and ${hi} seconds` };
	return { seconds: Math.round(v) };
}

/** Money as shown: an unread figure says so; cents get four decimals so a $0.0047 day
 *  does not read as free. */
export function usd(v: number | null | undefined): string {
	if (v == null || !Number.isFinite(v)) return 'not read';
	if (v === 0) return '$0.00';
	return v < 0.1 ? `$${v.toFixed(4)}` : `$${v.toFixed(2)}`;
}

export function every(seconds: number): string {
	if (!Number.isFinite(seconds) || seconds <= 0) return '';
	if (seconds < 120) return `every ${Math.round(seconds)} s`;
	if (seconds < 7200) return `every ${Math.round(seconds / 60)} min`;
	return `every ${Math.round(seconds / 3600)} h`;
}

/** "stream — pushed as it happens" / "every 60 s" / "when a headline needs it" */
export function howOften(s: Pick<CostSource, 'how' | 'pace'>): string[] {
	if (s.pace.length)
		return s.pace.map((p) => (s.pace.length > 1 ? `${p.label}: ${every(p.seconds)}` : every(p.seconds)));
	if (s.how === 'stream') return ['live stream: pushed as it happens'];
	if (s.how === 'on demand') return ['only when a headline or a move needs a read'];
	return [s.how];
}

export function paceHelp(p: Pace, changed: boolean): string {
	if (!p.setting) return 'fixed in the code';
	const range = p.min != null && p.max != null ? `${p.min}–${p.max} s` : '';
	const def = p.default != null ? `default ${every(p.default).replace('every ', '')}` : '';
	return [changed ? 'changed on this page' : '', def, range ? `allowed ${range}` : ''].filter(Boolean).join(' · ');
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** "2026-12-22" → "Dec 22" (with the year when it is not `today`'s). */
export function dayLabel(day: string | null | undefined, today?: string): string {
	const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day ?? '');
	if (!m) return '';
	const base = `${MONTHS[Number(m[2]) - 1] ?? m[2]} ${Number(m[3])}`;
	return today && today.slice(0, 4) !== m[1] ? `${base}, ${m[1]}` : base;
}

export function credentialText(c: boolean | null): string {
	return c == null ? 'none needed' : c ? 'set' : 'missing';
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** What today's figure is made of: "9 posts, 8 account checks" / "12 calls, 3 web searches". */
export function todayDetail(s: Pick<CostSource, 'key' | 'today'>): string {
	const t = s.today;
	if (!t) return '';
	if (s.key === 'x') return `${plural(t.posts ?? 0, 'post')}, ${plural(t.lookups ?? 0, 'account check')}`;
	const parts = [plural(t.calls ?? 0, 'call')];
	if (t.searches) parts.push(plural(t.searches, 'web search', 'web searches'));
	return parts.join(', ');
}

/** A source that is set up but not working is a fault, with its reason. */
export function sourceFault(s: Pick<CostSource, 'credential' | 'state' | 'detail'>): string | null {
	if (s.credential === false) return 'its key is missing';
	const st = s.state ?? '';
	if (['down', 'no_key', 'key_rejected', 'no_credit', 'cap', 'failing'].includes(st))
		return s.detail ? `${st.replace('_', ' ')}: ${s.detail}` : st.replace('_', ' ');
	return null;
}
