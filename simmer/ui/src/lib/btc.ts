// Bitcoin's own entry on the Listeners page (backend app/path_a/listen/btc.py, spec FL-3):
// always there, last in the row. News with a direction, then Bitcoin's own price and
// volume → BUY or SELL. Not a stock: no options, no open or close, no paper trade.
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
	side: 'buy' | 'sell';
	at: string;
	price?: number | null;
	why?: string | null;
}
export interface BtcBlock {
	ticker: string;
	round_the_clock: boolean | null; // null = the switch could not be read
	window_open: boolean;
	listening: boolean;
	fault?: string | null;
	price?: BtcPrice;
	places?: { key: string; name: string; fault?: string | null; ok_at?: string | null }[];
	fed_by?: { key: string; name: string; state: string }[];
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
		if (b.waiting) out.push(`A thread is waiting to be read: ${b.waiting}.`);
	}
	if (b.last_error) out.push(b.last_error);
	return out;
}

export const usd = (v: number | null | undefined): string =>
	typeof v === 'number' ? `$${v.toLocaleString('en-US', { maximumFractionDigits: 0 })}` : '—';

/** The side of an item that became a signal, else null. A direction the price did not
 *  follow is never shown as a call. */
export function btcSide(it: Pick<FlowItem, 'steps' | 'outcome'>): 'buy' | 'sell' | null {
	if (it.outcome !== 'would_trade') return null;
	const s = it.steps?.find((x) => x.name === 'decision')?.data?.signal;
	return s === 'buy' || s === 'sell' ? s : null;
}

const OUTCOME: Record<string, [string, string]> = {
	pending: ['checking the price', "the news has a direction; Bitcoin's price and volume are being watched"],
	weak: ['not strong', 'no clear direction for Bitcoin, not new, or not important enough'],
	repeat: ['same signal already given', 'price and volume followed, but this side was already given a short while ago'],
	noted: ['old news', 'published too long before it was heard: shown with its reading, never a signal'],
	unconfirmed: ['price did not follow', 'the price did not move that way on enough volume in time, or listening was stopped first'],
	error: ['not checked', 'something failed: open the last step for the reason']
};

export function btcOutcome(it: Pick<FlowItem, 'steps' | 'outcome'>): { label: string; help: string } {
	const side = btcSide(it);
	if (side) return { label: side.toUpperCase(), help: 'the news had a direction, and price and volume followed it. A signal only: no order and no paper trade' };
	if (it.outcome === 'unconfirmed' && it.steps?.some((s) => s.reason?.startsWith('session ended')))
		return { label: 'listening stopped first', help: OUTCOME.unconfirmed[1] };
	const o = OUTCOME[it.outcome];
	return o ? { label: o[0], help: o[1] } : { label: it.outcome, help: '' };
}

const STEPS: [string, string, string][] = [
	['filter', 'picked', 'where it was heard and why it was picked'],
	['verdict', 'verdict', 'up or down for Bitcoin, and how much it matters'],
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

const PLACE: Record<string, string> = { delving: 'Delving Bitcoin', bitcoindev: 'bitcoin-dev list', github: 'GitHub', x: 'X' };
export const btcPlace = (p: string): string => PLACE[p] ?? p;
