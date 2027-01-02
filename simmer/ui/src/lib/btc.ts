// Bitcoin's own entry on the Listeners page (backend app/path_a/listen/btc.py, spec FL-3):
// always there, last in the row. Clues from many places → a case for or against → Bitcoin's
// own price and volume → BUY or SELL, an alert and a test trade. Not a stock: no options, no
// open or close, and no order.
import { postJSON } from './api';
import type { FlowItem, FlowStep, StepTone } from './listen';
import { stepTone } from './listen';

export const BTC = 'BTC-USD';

export interface BtcPrice {
	state: string; // up | starting | down | off
	detail: string;
	source?: string;
	price: number | null;
	at?: string | null;
	change_24h_pct?: number | null;
	volume_24h?: number | null;
	problem?: string | null; // live, but something about it is not working
}
export interface BtcSignal {
	/** most of the move may be over: a hint, the signal stands */
	late?: boolean;
	side: 'buy' | 'sell';
	at: string;
	price?: number | null;
	why?: string | null;
}
/** The newest case: everything heard in a day weighed together, and what would prove it wrong. */
export interface BtcCase {
	direction: 'up' | 'down' | 'none';
	conviction: number;
	thesis: string;
	wrong_if?: string;
	/** by how much such news should move Bitcoin in all, % */
	expected_pct?: number | null;
	priced_in?: boolean;
	voices: string[];
	against: string[];
	limits: string[];
	evidence: { what: string; url: string; publisher: string; direction?: string; verified?: boolean }[];
	at: string;
	about?: string;
	passed: boolean;
}
export interface BtcBook {
	read: boolean; // false = the trades have not been read
	n: number;
	wins: number;
	enough: number;
	avg_pct: number | null;
	fault?: string | null;
	open: { side: 'buy' | 'sell'; entry: number; at: string; now_pct: number | null } | null;
}
export interface BtcQueue {
	waiting: number;
	why: string;
	left: number | null | undefined;
	daily: number;
	heard?: number;
	read?: number;
}
export interface BtcBlock {
	ticker: string;
	round_the_clock: boolean | null; // null = the switch could not be read
	window_open: boolean;
	listening: boolean;
	fault?: string | null;
	price?: BtcPrice;
	places?: { key: string; name: string; fault?: string | null; ok_at?: string | null }[];
	fed_by?: { key: string; name: string; state: string; fault?: string | null }[];
	case?: BtcCase | null;
	case_min?: number;
	clues?: { up: number; down: number };
	crowd?: string;
	accounts?: string[];
	background?: { text: string; on: string; used: boolean } | null;
	alarm?: { at: string; move_pct: number; price: number } | null;
	posts?: BtcQueue;
	cases?: BtcQueue;
	book?: BtcBook | null;
	waiting?: string;
	reads_left?: number | null;
	reads_daily?: number;
	last_error?: string | null;
	history_read?: boolean; // false = the last 24 hours could not be read
	signal?: BtcSignal | null;
	rule?: { move_pct: number; volume_x: number; confirm_min: number; fresh_min: number };
}

/** On = market hours and after hours. Off = market hours only: those never stop. */
export const setBtcRoundTheClock = (on: boolean) =>
	postJSON<{ ok: boolean; round_the_clock: boolean }>('/simmer/path-a/listen/btc', { round_the_clock: on });

export function btcSwitch(b: BtcBlock | null | undefined): { label: string; next: boolean; title: string } {
	return b?.round_the_clock
		? { label: 'stop listening', next: false, title: 'stop listening to Bitcoin outside market hours. During market hours it is always listened to' }
		: { label: 'listen 24/7', next: true, title: 'listen to Bitcoin after market hours too: nights, weekends and holidays. During market hours it is always listened to' };
}

/** Whether it is listening now, in a few words. */
export function btcState(b: BtcBlock | null | undefined): string {
	if (!b) return '';
	if (!b.listening) return b.round_the_clock ? 'Not listening.' : 'Not listening until market hours.';
	return b.round_the_clock ? 'Listening 24/7.' : 'Listening during market hours only.';
}

/** Everything that is not working, each with its reason. */
export function btcFaults(b: BtcBlock | null | undefined): string[] {
	if (!b) return [];
	const out = b.fault ? [b.fault] : [];
	if (b.listening) {
		if (b.price?.state === 'down') out.push(b.price.detail);
		else if (b.price?.problem) out.push(b.price.problem);
		for (const p of b.places ?? []) if (p.fault) out.push(`${p.name}: ${p.fault}`);
		for (const p of b.fed_by ?? []) if (p.fault) out.push(`${p.name}: ${p.fault}`);
		if (b.posts?.why) out.push(`Posts are waiting to be read: ${b.posts.why}.`);
		if (b.cases?.why) out.push(`A case is waiting to be built: ${b.cases.why}.`);
		if (b.book?.fault) out.push(b.book.fault);
		if (b.waiting) out.push(`A thread is waiting to be read: ${b.waiting}.`);
	}
	if (b.last_error) out.push(b.last_error);
	return out;
}

export const usd = (v: number | null | undefined): string =>
	typeof v === 'number' ? `$${v.toLocaleString('en-US', { maximumFractionDigits: 0 })}` : '—';

/** The case in one line, e.g. "down · 72% sure (65% needed)". */
export function btcCase(c: BtcCase, min?: number): string {
	if (c.direction === 'none') return 'no clear direction';
	return `${c.direction} · ${Math.round(c.conviction * 100)}% sure${min === undefined ? '' : ` (${Math.round(min * 100)}% needed)`}`;
}

/** One piece of a case's evidence, and what it is worth. */
export function btcEvidence(e: BtcCase['evidence'][number], c: BtcCase): string {
	const way = c.direction === 'none' || e.direction === c.direction ? '' : e.direction === 'up' || e.direction === 'down' ? 'against: ' : 'neither way: ';
	return `${way}${e.what} (${e.publisher}${e.verified ? '' : ', date not checked: not counted'})`;
}

/** What the test trades say so far, never more than they can. */
export function btcTally(k: BtcBook): string {
	if (!k.read) return 'not read yet';
	if (!k.n) return 'none closed yet';
	const avg = k.avg_pct === null ? '' : `, ${k.avg_pct > 0 ? '+' : ''}${k.avg_pct.toFixed(2)}% on average after costs`;
	return `${k.n} closed, ${k.wins} won${avg}${k.n < k.enough ? ` · fewer than ${k.enough}: too few to judge` : ''}`;
}

/** The side of an item that became a signal, else null. A direction the price did not
 *  follow is never shown as a call. */
export function btcSide(it: Pick<FlowItem, 'steps' | 'outcome'>): 'buy' | 'sell' | null {
	if (it.outcome !== 'would_trade') return null;
	const s = it.steps?.find((x) => x.name === 'decision')?.data?.signal;
	return s === 'buy' || s === 'sell' ? s : null;
}

const OUTCOME: Record<string, [string, string]> = {
	pending: ['being checked', "it has a direction: the case is being built, or Bitcoin's price and volume are being watched"],
	weak: ['not strong', 'no clear direction for Bitcoin, not new, or not important enough'],
	repeat: ['same signal already given', 'price and volume followed, but this side was already given a short while ago'],
	noted: ['a clue', 'not a signal by itself: it counts in the next case'],
	unconfirmed: ['price did not follow', 'the price did not move that way on enough volume in time, or listening was stopped first'],
	error: ['not checked', 'something failed: open the last step for the reason']
};

export function btcOutcome(it: Pick<FlowItem, 'steps' | 'outcome'>): { label: string; help: string } {
	const side = btcSide(it);
	if (side) return { label: side.toUpperCase(), help: 'the news had a direction, and price and volume followed it. An alert (emailed if your settings say so), and booked as a test trade unless one that way was open. No order' };
	if (it.outcome === 'noted' && it.steps?.some((s) => s.name === 'decision' && s.reason?.startsWith('no signal: old news')))
		return { label: 'old news', help: 'published too long before it was heard: shown with its reading, never a signal' };
	if (it.outcome === 'noted' && it.steps?.some((s) => s.name === 'case' && s.ok === false))
		return { label: 'case too weak', help: 'the case built from it was not strong enough: open "case" for the reason' };
	if (it.outcome === 'unconfirmed' && it.steps?.some((s) => s.reason?.startsWith('session ended')))
		return { label: 'listening stopped first', help: OUTCOME.unconfirmed[1] };
	const o = OUTCOME[it.outcome];
	return o ? { label: o[0], help: o[1] } : { label: it.outcome, help: '' };
}

const STEPS: [string, string, string][] = [
	['filter', 'picked', 'where it was heard and why it was picked'],
	['verdict', 'verdict', 'up or down for Bitcoin, and how much it matters'],
	['case', 'case', 'everything heard in a day and a search for other news, for and against: which way, and how sure?'],
	['stock', 'price & volume', 'did Bitcoin itself follow, on more volume than is normal for this hour?'],
	['decision', 'decision', 'BUY, SELL or no signal']
];

export function btcSteps(it: Pick<FlowItem, 'steps' | 'outcome'>): { name: string; label: string; tone: StepTone; title: string; step?: FlowStep }[] {
	let waiting = it.outcome === 'pending';
	return STEPS.map(([name, label, help]) => {
		const step = it.steps?.find((s) => s.name === name);
		let tone: StepTone = stepTone(step);
		if (!step && waiting) {
			tone = 'wait';
			waiting = false;
		}
		return { name, label, tone, step, title: `${help}${step?.reason ? ` — ${step.reason}` : ''}` };
	});
}

const PLACE: Record<string, string> = { delving: 'Delving Bitcoin', bitcoindev: 'bitcoin-dev list', github: 'GitHub', x: 'X', news: 'newsroom', price: 'its own price', benzinga: 'Benzinga' };
export const btcPlace = (p: string): string => PLACE[p] ?? p;

/** A Bitcoin row of the dashboard's alert feed: what its pill and its text say. */
export const isBtcAlert = (a: { state: string }): boolean => a.state === 'bitcoin';
export function btcAlert(a: { payload?: Record<string, unknown> | null }): { pill: string; tone: string; text: string } {
	const p = a.payload ?? {};
	const text = typeof p.title === 'string' ? p.title : 'Bitcoin';
	if (p.kind !== 'signal') return { pill: 'warning', tone: 'badge-thin', text };
	return p.side === 'sell' ? { pill: 'sell', tone: 'badge-broken', text } : { pill: 'buy', tone: 'badge-healthy', text };
}
