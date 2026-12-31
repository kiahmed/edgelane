// Path A2 listeners — the admin flow page (backend app/path_a/listen, spec §18).
// This page shows what was heard and how each item went through the steps. From Stage 2
// (2026-12-22) a would-trade books paper trades (simulated) — its "paper" step.
import { getJSON, postJSON } from './api';
import type { BtcBlock } from './btc';

export const STEP_ORDER = ['filter', 'judge', 'verdict', 'stock', 'options', 'decision', 'paper', 'test', 'trial', 'move_signal'] as const;
/** Steps that exist only on some items: no gap box when they are absent. */
const OPTIONAL_STEPS: readonly string[] = ['judge', 'paper', 'test', 'trial', 'move_signal'];
export type StepName = (typeof STEP_ORDER)[number];

export const LISTENER_ORDER = ['benzinga', 'x', 'edgar', 'wires', 'tape', 'options_flow'] as const;
export const LISTENER_LABEL: Record<string, string> = {
	// Benzinga-written headlines, read through Alpaca's free news stream (no paid
	// Benzinga subscription). The owner keeps the name "Benzinga" (2026-12-22).
	benzinga: 'Benzinga',
	x: 'X',
	edgar: 'SEC 8-K',
	wires: 'Wires',
	tape: 'Tape',
	options_flow: 'Options flow',
	llm: 'LLM'
};

export interface ListenerHealth {
	state: string; // off | starting | up | down | no_key | key_rejected | no_credit | fallback | capped | closed
	detail?: string;
	last_item_at?: string | null;
	items_today?: number;
	errors?: number;
}

/** Is a listed source actually read? live = a listener reads it · listed = on file,
 * no listener reads that kind of source · held = meant to be read but not right now
 * (over the X account limit, the listener is down…) · off = switched off by hand ·
 * rejected = switched off by the automatic X account check · na = does not apply to
 * this ticker · reference = kept on file, not meant to be read (the company's own
 * pages: its investor-relations page, a web page the source map listed). listed and held are FAULTS: switched on, and not read (owner,
 * 2026-12-24: that must show as an error with its reason). */
export interface SourceCoverage {
	state: 'live' | 'listed' | 'off' | 'held' | 'na' | 'rejected' | 'reference';
	text: string;
	transient?: boolean; // passes by itself, or the listener's pill shows it: not counted
	last_at?: string | null; // when it last delivered something for the ticker
}

/** A feed read for every watched ticker without a source row. */
export interface CoverageFeed extends SourceCoverage {
	key: string;
	name: string;
}

export interface TickerCoverage {
	live: number;
	listed: number;
	off: number;
	held: number;
	rejected?: number; // switched off by the automatic X account check
	reference?: number; // the company's own pages: kept for reference, not read
	not_read?: number; // listed + held: switched on, and not read
	last_known: boolean; // false: the deliveries could not be read
	lookback_days: number;
	feeds: CoverageFeed[];
}

export interface ListenSource {
	ticker: string;
	platform: string;
	handle: string;
	origin: 'auto' | 'manual';
	weight: number;
	enabled: boolean;
	label?: string | null;
	note?: string | null;
	coverage?: SourceCoverage | null;
}

export interface StoryLine {
	at?: string;
	platform?: string;
	gist?: string;
	direction?: 'up' | 'down' | 'none';
	materiality?: number;
	live?: boolean;
	/** heard earlier today and no longer tracked (a restart, the evening's reset): its reaction is not measured */
	carried?: boolean;
	/** what became of its headline, when its row is at hand (see ItemResult) */
	outcome?: string | null;
	stopped?: string | null;
}

/** What became of an item: its outcome and the first check it did not pass. */
export interface ItemResult {
	outcome?: string | null;
	stopped?: string | null;
}

/** How a direction is shown: an arrow only when the stock confirmed it, else in words. */
export interface DirectionMark {
	direction: 'up' | 'down';
	/** the stock and the options agreed with it — only then is it a green or red arrow */
	confirmed: boolean;
	/** ▲ / ▼ when confirmed, else '' */
	glyph: string;
	/** the words that stand in place of the arrow when it is not confirmed */
	text: string;
	/** what became of it, alone ("stock did not follow"); '' when confirmed or not known */
	why: string;
	help: string;
}

const NEWS_WHY: Record<string, [string, string]> = {
	pending: ['checking the stock', 'the stock and options check is still running'],
	weak: ['too weak to act on', 'the headline was rated too weak, so the stock was not checked'],
	repeat: ['already known', 'it repeats a story heard earlier today'],
	cut_off: ['too close to the close', 'heard too close to the close to act on'],
	session_ended: ['session ended first', 'the session ended before the check finished']
};
const NEWS_STOPPED: Record<string, [string, string]> = {
	stock: ['stock did not follow', 'the stock did not move that way on enough volume inside the check window'],
	options: ['options did not confirm', 'the stock moved, but the options did not agree']
};
const MOVE_STOPPED: Record<string, [string, string]> = {
	verdict: ['no news behind it that counts', 'no reason was found for the move, or the one found did not count as news'],
	options: ['options did not confirm', 'the options did not agree with the move']
};

/** The arrow of a direction: ▲ up, ▼ down. In a ticker's rows and story lines it is always
 *  shown, green for up and red for down (owner, 2026-12-31). Whether it became a signal is
 *  the row's own label; a story line has no label, so there it is in the arrow's hover.
 *  The ticker pill and the desk pills colour an arrow only for a call. */
export const arrowOf = (direction: 'up' | 'down'): string => (direction === 'up' ? '▲' : '▼');

/**
 * A direction is what a headline SAYS (or which way a move went). It is drawn as a green
 * or red arrow only when the stock and options confirmed it; otherwise it is written
 * out with what happened — "news up, stock did not follow" (owner, 2026-12-30: three
 * desk tickers showed a green up arrow while the stock was falling; it read as a call).
 * With no result at hand it says only what the headline says.
 */
export function directionMark(
	direction: string | null | undefined,
	result?: ItemResult | null,
	opts: { move?: boolean; carried?: boolean } = {}
): DirectionMark | null {
	if (direction !== 'up' && direction !== 'down') return null;
	const subject = opts.move ? 'move' : 'news';
	const says = `${subject} ${direction}`;
	const outcome = result?.outcome ?? null;
	if (outcome === 'would_trade')
		return {
			direction,
			confirmed: true,
			glyph: direction === 'up' ? '▲' : '▼',
			text: '',
			why: '',
			help: opts.move ? `${says}: confirmed — it would trade` : `${says}: the stock and options confirmed it — it would trade`
		};
	const not = (text: string, why: string, help: string): DirectionMark => ({ direction, confirmed: false, glyph: '', text, why, help });
	const head = opts.move ? `The stock moved ${direction}` : `The headline reads ${direction}`;
	if (!outcome) return not(says, '', `${head}. What the stock did after it is not known here — not a call.`);
	let why: [string, string] | undefined;
	if (outcome === 'pending' && opts.carried) why = ['check not finished', 'the check was cut short when the engine restarted'];
	else if (outcome === 'unconfirmed')
		why = (opts.move ? MOVE_STOPPED : NEWS_STOPPED)[result?.stopped ?? ''] ?? [
			opts.move ? 'no signal' : 'not confirmed',
			'it did not pass the checks'
		];
	else if (outcome === 'pending' && opts.move) why = ['checking', 'the check is still running'];
	else why = NEWS_WHY[outcome] ?? ['not checked', 'the stock was not checked for it'];
	return not(`${says}, ${why[0]}`, why[0], `${head}; ${why[1]}. No signal — not a call.`);
}

/** An item's own result, from its row (the outcome as the row's label splits it). */
export const itemResult = (it: {
	outcome?: string | null;
	steps?: { name: string; ok?: boolean | null; reason?: string | null; data?: unknown }[] | null;
}): ItemResult => ({
	outcome: it.outcome ? outcomeKey(it as Pick<FlowItem, 'outcome' | 'steps'>) : null,
	stopped: (it.steps ?? []).find((s) => s.ok === false)?.name ?? null
});

/**
 * A desk pill's mark. The desk reads the post; the ticker's own analyst reads it again
 * and sets its OWN direction, and the result (did the stock follow, would it trade)
 * belongs to that one. So with a result the mark is the ticker's direction; when the two
 * differ the pill says so — never the desk's "up" beside a put the engine called.
 */
export function deskMark(tk: Pick<DeskTicker, 'direction' | 'routed' | 'result'>): DirectionMark | null {
	const res = tk.routed ? tk.result : null;
	if (!res?.outcome) {
		const m = directionMark(tk.direction);
		return m && !tk.routed ? { ...m, text: `${m.text}, not handed on` } : m;
	}
	const desk = tk.direction === 'up' || tk.direction === 'down' ? tk.direction : null;
	const own = res.direction === 'up' || res.direction === 'down' ? res.direction : null;
	if (own && (own === desk || !desk)) return directionMark(own, res);
	// no direction at all (not "none"): the ticker's analyst has not read the post — it is
	// still waiting, or the item ended before its read (a repeat, dropped, an error). Only
	// the desk's read exists, so say that with what became of it; never "this ticker read…"
	if (!own && res.direction !== 'none')
		return directionMark(desk, res.outcome === 'would_trade' ? null : res);
	// the two reads differ: the desk's, then this ticker's, then what became of it
	const reads = `${desk ? `desk read ${desk}` : 'desk read no direction'}, this ticker read ${own ?? 'no clear direction'}`;
	const m = own ? directionMark(own, res) : desk ? directionMark(desk, { ...res, outcome: res.outcome === 'would_trade' ? 'unconfirmed' : res.outcome }) : null;
	if (!m) return null;
	if (m.confirmed) return { ...m, text: reads, help: `${reads}. ${m.help}` };
	return { ...m, direction: own ?? m.direction, text: m.why ? `${reads}, ${m.why}` : reads, help: `${reads}. No signal — not a call.` };
}

/** What follows a story line's source: whether its reaction is still measured. */
export const storyNote = (l: Pick<StoryLine, 'live' | 'carried'>): string =>
	l.carried ? ', from earlier today' : l.live === false ? ', reaction faded' : '';

/** A story line's mark: its direction with what became of the headline. */
export const lineMark = (l: StoryLine): DirectionMark | null =>
	directionMark(l.direction, l.outcome ? { outcome: l.outcome, stopped: l.stopped } : null, { carried: l.carried });

export interface FlowStep {
	name: string;
	ok: boolean | null;
	reason: string;
	at?: string | null;
	data?: Record<string, unknown>;
	cost_usd?: number;
	latency_s?: number | null;
}

export interface FlowItem {
	id: string;
	ticker: string;
	platform: string;
	author?: string | null;
	headline: string;
	url?: string | null;
	published_at?: string | null;
	heard_at: string;
	outcome: string;
	direction?: 'up' | 'down' | 'none' | null;
	steps: FlowStep[];
	verdict?: Record<string, unknown> | null;
	grading?: Record<string, unknown> | null;
	cost_usd?: number;
}

export interface TickerSummary {
	company: string;
	on_demand?: boolean; // started by the market desk for today, not on a watchlist
	rq?: boolean; // imported from the overnight (RQ) board
	not_read?: number; // sources switched on but not read (a fault)
	sources: ListenSource[];
	story: StoryLine[];
	counts: Record<string, number>;
}

/** The listening window (owner, 2026-12-22): ET, trading days only. */
export interface ListenWindow {
	open: boolean;
	start: string; // "07:00"
	end: string; // "16:00" (a half day ends at its early close)
	today?: [string, string] | null;
	next_start?: string | null;
	closeout_at?: string | null;
	closed_out?: string | null;
	label: string; // "open" | "closed until Wed Dec 23 07:00 ET"
}

export interface ListenOverview {
	enabled: boolean;
	active?: boolean;
	lease_held?: boolean;
	settings_source?: string;
	warnings?: string[];
	unread_platforms?: string[]; // source kinds no listener reads
	window?: ListenWindow;
	excluded?: string[]; // settings.exclude — never listened to
	excluded_watched?: string[]; // …of them, the ones on a watchlist / RQ
	last_closeout?: Record<string, unknown> | null;
	listeners: Record<string, ListenerHealth>;
	llm?: ListenerHealth | null;
	tickers: Record<string, TickerSummary>;
	dropped_unrouted?: number;
	dropped_tickers?: string[];
	dropped_handles?: string[];
	x_checks?: {
		checked?: number;
		rejected?: number;
		pending?: number;
		last_error?: string | null;
		posts_today?: number;
		lookups_today?: number;
		units_today?: number;
		daily_cap_units?: number | null;
	};
	desk?: DeskBlock | null;
	btc?: BtcBlock | null; // Bitcoin's own entry (always shown, last)
	/** the repo watch (null = not built) */
	repos?: RepoWatch | null;
	/** pending stories (null = not built): state, today's counts, tickers due today / tomorrow */
	pending?: { state?: string; due_soon?: string[]; lookups_today?: number; note_checks_today?: number; last_error?: string | null } | null;
	/** Stage 2 paper trades (null = not built) */
	paper?: {
		state: 'on' | 'off';
		open?: number | null;
		booked?: number;
		refused?: number;
		closed?: number;
		errors?: number;
		last_reason?: string | null;
		last_error?: string | null;
		window?: string;
		exits?: string;
	} | null;
	/** Where the "confirmed move" test rule stands against its bar (null = not built) */
	promotion?: PromotionState | null;
	/** The confirmed-move book: users' paper trades of a rule that passed its bar (null = not built) */
	move_paper?: {
		open?: number | null;
		booked?: number | null;
		totals?: { trades: number; open: number; closed: number; wins: number; net_usd: number; avg_pct: number | null } | null;
	} | null;
	/** The test ledger: confirmed volume moves with no news found (null = not built) */
	test_paper?: {
		state: 'on' | 'off';
		open?: number | null;
		totals?: {
			trades: number;
			open: number;
			closed: number;
			wins: number;
			net_usd: number;
			avg_pct: number | null;
			unsaved?: number | null;
		} | null;
	} | null;
	/** Trial rules: looser rules tried on the test ledger only (null = not built) */
	trial?: {
		state: 'on' | 'off';
		search_daily?: number;
		labels: Record<string, TrialLabel>;
		/** the trial trades' dashboard alerts (admin only): on / off / a fault */
		alerts?: { state: string; sent?: number; failed?: number; last_error?: string | null } | null;
	} | null;
	errors?: Record<string, number>;
}

export interface TrialLabel {
	state: 'on' | 'off';
	rule?: string;
	open?: number | null;
	totals?: { trades: number; open: number; closed: number; wins: number; net_usd: number; avg_pct: number | null; unsaved?: number | null } | null;
}

/** The trial rules, in the order shown, with what each one tries. */
export const TRIAL_ORDER = ['window', 'own_story', 'options', 'weak_reason'] as const;
export const TRIAL_LABEL: Record<string, string> = {
	window: 'longer window',
	own_story: 'own earlier headline',
	options: 'options not required',
	weak_reason: 'weak reason'
};
export const TRIAL_HELP: Record<string, string> = {
	window: 'a headline that passed the read but the stock did not confirm in the live window is watched on for longer; everything else is the live rule',
	own_story: 'a volume move that qualifies takes our own earlier headline of the day, in the same direction, as its reason — also when it is older than the reason search looks back, and when the move was set aside as "already explained"',
	options: 'the stock confirmed and the options do not contradict: the options do not have to back the move. What the options did is recorded on the item. A trial starts only after the 5-minute check, so its entry is late: the first pass (and a pass that faded) is recorded too',
	weak_reason: 'a volume move the stock and the options both confirmed, where news was found behind it but rated too minor to count. Until this rule such a move left no record at all. A move the options did not back is recorded, not traded'
};

/** One trial rule's part of the rules line: "longer window 30 min (live 5): 3 booked, 2 closed, 1 won, net +$12.00". */
export function trialPart(name: string, l: TrialLabel | undefined): string {
	const label = TRIAL_LABEL[name] ?? name;
	if (!l || l.state !== 'on') return `${label} off`;
	const rule = l.rule && l.rule !== 'on' ? ` ${l.rule}` : '';
	const t = l.totals;
	if (!t || !t.trades) return `${label}${rule}: none yet`;
	const net = `${t.net_usd < 0 ? '−' : '+'}$${Math.abs(t.net_usd).toFixed(2)}`;
	return `${label}${rule}: ${t.trades} booked, ${t.closed} closed, ${t.wins} won, net ${net}${unsavedNote(t)}`;
}

/** The header line about the trial rules ('' = not built). */
export function trialLine(p: ListenOverview['trial']): string {
	if (!p) return '';
	if (p.state !== 'on') return 'Trial rules off.';
	return 'Trial rules (test ledger only): ' + TRIAL_ORDER.map((n) => trialPart(n, p.labels?.[n])).join(' · ') + '.';
}

/** A fault with the trial trades' dashboard alerts ('' = working, or switched off on purpose). */
export function trialAlertFault(p: ListenOverview['trial']): string {
	const a = p?.alerts;
	if (!p || p.state !== 'on' || !a || a.state === 'on' || a.state === 'off') return '';
	if (a.state === 'no admin user set') return 'Trial alerts are not sent: no admin user is set.';
	return `Trial alerts are failing: ${a.last_error || 'unknown error'}.`;
}

/** A trial trade's alert on the dashboard (the alert feed's "trial" rows). */
export interface TrialAlertLike {
	state: string;
	symbol: string;
	payload?: Record<string, unknown> | null;
}
export const isTrialAlert = (a: Pick<TrialAlertLike, 'state'>): boolean => a.state === 'trial';

/** The row's text: "longer window · long call 101 @ $2.50". */
export function trialAlertText(a: TrialAlertLike): string {
	const d = (a.payload ?? {}) as Record<string, unknown>;
	const label = TRIAL_LABEL[typeof d.label === 'string' ? d.label : ''] ?? 'trial rule';
	const side = d.side === 'put' || d.direction === 'down' ? 'put' : 'call';
	const strike = typeof d.strike === 'number' ? ` ${d.strike}` : '';
	const entry = typeof d.entry === 'number' ? ` @ $${d.entry.toFixed(2)}` : '';
	return `${label} · long ${side}${strike}${entry}`;
}

/** Where a click on the alert goes: that ticker's panel on the Listeners page. */
export const trialAlertHref = (a: Pick<TrialAlertLike, 'symbol'>, listen: string): string =>
	`${listen}?ticker=${encodeURIComponent(a.symbol.toUpperCase())}`;

/** Where the Listeners page keeps the ticker last opened (this browser only). */
export const LAST_TICKER_KEY = 'simmer_listen_ticker';

/** Which ticker panel to open first: the one a link names, else the one opened last
 *  time if it is still listened to, else the first (owner, 2026-12-29: coming back
 *  from another tab always jumped to the first ticker). */
export function firstTicker(search: string, saved: string | null | undefined, tickers: readonly string[]): string | null {
	const s = (saved ?? '').trim().toUpperCase();
	return tickerFromUrl(search, tickers) ?? (s && tickers.includes(s) ? s : null) ?? tickers[0] ?? null;
}

/** The ticker a link asked for (`?ticker=`), if it is one of the listed ones. */
export function tickerFromUrl(search: string, tickers: readonly string[]): string | null {
	const want = (new URLSearchParams(search).get('ticker') ?? '').trim().toUpperCase();
	return want && tickers.includes(want) ? want : null;
}

/**
 * An item's trial (its "trial" step): which rule looked at it, and booked @ $x or why not.
 * Only a trade that was taken is called a trial (owner, 2026-12-29: a spike that passed
 * for a moment and fell back is not a play, and must not read like one).
 */
export function itemTrial(item: Pick<FlowItem, 'steps'>): { booked: boolean; label: string; text: string; help: string } | null {
	const st = item.steps.find((s) => s.name === 'trial');
	if (!st) return null;
	const d = (st.data ?? {}) as Record<string, unknown>;
	const name = typeof d.label === 'string' ? d.label : '';
	const label = TRIAL_LABEL[name] ?? 'trial';
	const booked = typeof d.booked === 'number' && d.booked > 0;
	const entry = typeof d.entry === 'number' ? d.entry : null;
	const age = typeof d.headline_age_min === 'number' ? ` · headline ${Math.round(d.headline_age_min)} min earlier` : '';
	const late = typeof d.pass_s === 'number' && name === 'window' ? ` · ${Math.round(d.pass_s / 60)} min after heard` : '';
	return {
		booked,
		label,
		text: booked
			? `trial (${label})${entry !== null ? ` @ $${entry.toFixed(2)}` : ''}${age}${late}`
			: typeof d.fault === 'string' && d.fault
				? 'test check failed'
				: d.faded === true
					? 'faded · no trade'
					: 'no trade',
		help: `${plainStep('trial', st)} Looser rule tried: ${label}. A test only, not a signal.`
	};
}

// ---- the bar the "confirmed move" test rule is judged by (a record: nothing is booked from it)
export interface PromotionVerdict {
	block_no: number;
	day: string;
	/** passed | failed | promoted | pulled_back */
	event: string;
	cut?: boolean;
	n: number;
	avg_pct?: number | null;
	win_share?: number | null;
	days?: number;
	tickers?: number;
	reason?: string;
}
export interface PromotionState {
	/** what the record says: test | live (= has passed its bar) | unknown */
	state: string;
	/** what it may act on: live only with no fault, auto on and hold off */
	effective?: string;
	/** "paper": each new confirmed move is also a paper trade for every watching user; "off": none */
	signals?: string;
	required?: number;
	streak?: number;
	block_no?: number;
	/** counted moves waiting for a block, and the trading days and tickers they come from */
	block_fill?: number;
	block_days?: number;
	block_tickers?: number;
	/** a block is complete with at least this many moves, trading days and tickers */
	block_size?: number;
	min_days?: number;
	min_tickers?: number;
	/** moves closed with no saved result: in no count */
	unsaved?: number;
	promoted_day?: string | null;
	since?: { n: number; avg_pct: number | null } | null;
	auto?: boolean;
	hold?: boolean;
	started?: boolean;
	faults?: string[];
	last?: PromotionVerdict[];
}

const PROMO_EVENT: Record<string, string> = {
	passed: 'passed',
	failed: 'failed',
	promoted: 'passed — the rule passed its bar',
	pulled_back: 'pulled back to test-only'
};

/**
 * The header line about the test rule's bar. A fault is said first, in red, with its
 * reason — a rule that cannot be judged is not "test-only, all fine".
 */
export function promotionLine(p: PromotionState | null | undefined): { text: string; tone: 'bad' | 'plain'; title: string } | null {
	if (!p) return null;
	const title =
		'The test rule "a move the stock and the options both confirmed, with no strong news" is judged in blocks of moves (each counted once, after fees). ' +
		'A block is complete with at least 30 moves from at least 10 trading days and 8 tickers — it holds more than 30 when moves come fast. ' +
		'A complete block passes with a positive average and at least half winners. ' +
		'Enough passing blocks in a row and it has passed its bar; every failed block or pull-back asks for one more, up to four. ' +
		'While it has passed (and is not held, and nothing is in a fault state), each new such move is also booked as a paper trade for every user who watches the ticker, at the default stop and take profit. ' +
		'Paper only: nothing is ever sent to a broker. While it is test-only nothing is booked for anyone; open paper trades run to their exits either way.';
	const faults = p.faults ?? [];
	if (p.state === 'unknown' || faults.length)
		return { text: `Test rule's bar — not working: ${faults.join('; ') || 'its state could not be read'}.`, tone: 'bad', title };
	if (p.started === false) return { text: "Test rule's bar: not counted yet.", tone: 'plain', title };
	const need = (n: number | undefined, k: number, word: string) => ((n ?? 0) >= k ? `${n} ${word}` : `${n ?? 0} of ${k} ${word}`);
	const u = p.unsaved ?? 0;
	const block =
		`block ${p.block_no ?? 1}: ${need(p.block_fill, p.block_size ?? 30, 'moves')}, ` +
		`${need(p.block_days, p.min_days ?? 10, 'trading days')}, ${need(p.block_tickers, p.min_tickers ?? 8, 'tickers')}` +
		(u > 0 ? ` (${u} more closed without a saved result, not counted)` : '');
	const l = p.last?.[0];
	const last = l ? ` Last: block ${l.block_no} ${PROMO_EVENT[l.event] ?? l.event} (${shortDate(l.day)}${typeof l.avg_pct === 'number' ? `, average ${l.avg_pct > 0 ? '+' : ''}${l.avg_pct}%` : ''}).` : '';
	if (p.state === 'live') {
		const s = p.since;
		const since = s && s.n ? `; since then ${s.n} move${s.n === 1 ? '' : 's'}${typeof s.avg_pct === 'number' ? `, average ${s.avg_pct > 0 ? '+' : ''}${s.avg_pct}%` : ''}` : '';
		// what follows from the state, said with its reason when nothing is booked
		const acts =
			p.signals === 'paper'
				? 'each new confirmed move is a paper trade for every watching user (paper only)'
				: p.hold
					? 'held by the hold switch, no new paper trade is booked'
					: p.auto === false
						? 'automatic promotion is switched off, no new paper trade is booked'
						: 'no new paper trade is booked';
		return {
			text: `Test rule's bar: passed on ${shortDate(p.promoted_day)} — ${acts}. Now ${block}${since}.${last}`,
			tone: 'plain',
			title
		};
	}
	return {
		text: `Test rule's bar: ${block}; ${p.streak ?? 0} of ${p.required ?? 2} passing blocks in a row.${last}`,
		tone: 'plain',
		title
	};
}

/** The confirmed-move book's results — said only once it holds a trade (none before the rule passes). */
export function moveLine(p: ListenOverview['move_paper']): string {
	const t = p?.totals;
	if (!t || !t.trades) return '';
	const avg = typeof t.avg_pct === 'number' ? `, average ${t.avg_pct > 0 ? '+' : ''}${t.avg_pct}%` : '';
	const net = `${t.net_usd < 0 ? '−' : '+'}$${Math.abs(t.net_usd).toFixed(2)}`;
	return `Confirmed-move paper trades: ${t.trades} booked, ${t.closed} closed, ${t.wins} won, net ${net}${avg}; ${t.open} open now.`;
}

/** The header line about the test ledger (confirmed volume moves with no news found). */
export function testLine(p: ListenOverview['test_paper']): string {
	if (!p) return '';
	if (p.state !== 'on') return 'Test trades off.';
	const t = p.totals;
	if (!t) return 'Test trades (volume moves with no news): no results read yet.';
	const avg = typeof t.avg_pct === 'number' ? `, average ${t.avg_pct > 0 ? '+' : ''}${t.avg_pct}%` : '';
	const net = `${t.net_usd < 0 ? '−' : '+'}$${Math.abs(t.net_usd).toFixed(2)}`;
	return (
		`Test trades (volume moves with no news): ${t.trades} booked, ${t.closed} closed, ` +
		`${t.wins} won, net ${net}${avg}${unsavedNote(t)}; ${t.open} open now.`
	);
}

/** Closed test trades whose result after fees was not saved: in "closed", in no total. */
function unsavedNote(t: { unsaved?: number | null }): string {
	const n = typeof t.unsaved === 'number' ? t.unsaved : 0;
	return n > 0 ? ` (${n} closed without a saved result, not in the totals)` : '';
}

/** An item's test trade (its "test" step): booked @ $x, or why not. */
export function itemTest(item: Pick<FlowItem, 'steps'>): { booked: boolean; text: string } | null {
	const st = item.steps.find((s) => s.name === 'test');
	if (!st) return null;
	const d = (st.data ?? {}) as Record<string, unknown>;
	const booked = typeof d.booked === 'number' && d.booked > 0;
	const entry = typeof d.entry === 'number' ? d.entry : null;
	return {
		booked,
		text: booked
			? `test trade${entry !== null ? ` @ $${entry.toFixed(2)}` : ''}`
			: `no test trade: ${typeof d.reason === 'string' && d.reason ? d.reason : 'not booked'}`
	};
}

/** An item's confirmed-move paper trade (its "move_signal" step): booked @ $x, or why not. */
export function itemMove(item: Pick<FlowItem, 'steps'>): { booked: boolean; text: string } | null {
	const st = item.steps.find((s) => s.name === 'move_signal');
	if (!st) return null;
	const d = (st.data ?? {}) as Record<string, unknown>;
	const n = typeof d.booked === 'number' ? d.booked : 0;
	const entry = typeof d.entry === 'number' ? d.entry : null;
	return {
		booked: n > 0,
		text:
			n > 0
				? `confirmed move: paper ×${n}${entry !== null ? ` @ $${entry.toFixed(2)}` : ''}`
				: d.same_move_of
					? 'confirmed move: this move already has its paper trade'
					: `confirmed move: no paper trade — ${typeof d.reason === 'string' && d.reason ? d.reason : 'not booked'}`
	};
}

/** The header line about paper trading. */
export function paperLine(p: ListenOverview['paper']): string {
	if (!p) return 'Paper trading not running.';
	if (p.state !== 'on') return 'Paper trading off — would-trades are listen only.';
	return (
		`Would-trades book paper trades (${p.window ?? ''}; ${p.exits ?? ''})` +
		` · since the engine started: ${p.booked ?? 0} booked, ${p.refused ?? 0} not booked, ${p.closed ?? 0} closed; ${p.open ?? 0} open now.`
	);
}

/** One ticker the market desk named for a post (decision step data). */
export interface DeskTicker {
	ticker: string;
	direction?: 'up' | 'down' | 'none';
	confidence?: number;
	why?: string;
	on_demand?: boolean;
	routed?: boolean;
	reason?: string;
	/** what became of the post at this ticker's own analyst, and the direction THAT
	 *  analyst read — it can differ from the desk's (absent when not known) */
	result?: ItemResult & { direction?: string | null };
}

/** The market desk (spec §18.11): global accounts → tickers, on demand. */
export interface DeskBlock {
	enabled: boolean;
	items_today: number;
	triage_calls_today: number;
	on_demand_tickers: string[];
	on_demand_cap?: number;
	global_handles?: string[];
	counts?: Record<string, number>;
	publish?: { state?: string; topic?: string; sent?: number; errors?: number } | null;
	items?: FlowItem[];
}

export interface TickerDetail extends TickerSummary {
	ticker: string;
	watched: boolean;
	items: FlowItem[];
	coverage?: TickerCoverage | null;
	/** what the repo watch recorded that names this ticker (record only) */
	repo_notes?: FlowItem[];
	/** what is pending for it: the admin's notes and the engine's lookup (null = not built) */
	pending?: PendingView | null;
}

// ---- what is pending for a ticker: the note box and the morning lookup ----------
export interface PendingSource {
	url: string;
	publisher?: string | null;
	published?: string | null;
	/** the link the admin gave with the note */
	yours?: boolean;
	/** "read" or "could not be read: <reason>" (the admin's link only) */
	read?: string;
}
export interface PendingProposed {
	platform: string;
	handle: string;
	label?: string | null;
}
export interface PendingStory {
	id: string;
	origin: 'note' | 'lookup';
	/** unchecked | confirmed | not found | failed */
	status: string;
	text: string;
	summary: string;
	owner_date?: string | null;
	found_date?: string | null;
	found_time?: string | null;
	kind?: string;
	/** the date it lives by: the admin's when given, else the found one */
	date?: string | null;
	days_away?: number | null;
	fail_reason?: string | null;
	sources?: PendingSource[];
	proposed?: PendingProposed[];
	url?: string | null;
	checked_at?: string | null;
}
export interface PendingView {
	stories: PendingStory[];
	lookup: { status: string; checked_at?: string | null; fail_reason?: string | null } | null;
	/** as far ahead as the lookup looks: the Sunday of this week (YYYY-MM-DD) */
	through?: string | null;
	enabled: boolean;
	loaded: boolean;
	/** the table could not be read: why (a fault, never "nothing pending") */
	fault?: string | null;
	/** set while the listening hours are closed: when the next check runs */
	checks_from?: string | null;
}
export const NOTE_MAX = 500;
/** Told under the box: the note's words leave the building to one place only. */
export const NOTE_GOES_TO = "Your note, and the text of a page you link, are sent to Google's Gemini to be checked.";

export const addPendingNote = (row: { ticker: string; text: string; date?: string; url?: string }) =>
	postJSON<{ ok: boolean; pending: PendingView }>('/simmer/path-a/listen/pending/note', row);
export const removePendingStory = (row: { ticker: string; id: string }) =>
	postJSON<{ ok: boolean; pending: PendingView }>('/simmer/path-a/listen/pending/remove', row);

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
/** "2026-12-30" → "Dec 30" (a calendar date as written: no time zone is applied). */
export function shortDate(iso?: string | null): string {
	const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso ?? '');
	if (!m) return '';
	const mon = MONTHS[Number(m[2]) - 1];
	return mon ? `${mon} ${Number(m[3])}` : '';
}

/**
 * One pending story as the panel shows it: what is expected and when, then where it
 * came from and how the check ended. A check that did not happen is a fault ('bad'),
 * never a finding; a note the search could not support is kept and said so ('warn').
 */
export function pendingLine(
	s: PendingStory,
	checksFrom?: string | null
): { what: string; when: string; note: string; tone: 'ok' | 'warn' | 'bad' | 'plain'; title: string } {
	const mine = s.origin === 'note';
	// the search's own wording is the headline only when it confirmed the note; a note
	// it could not support, or has not checked, is shown in the owner's words
	const found = !mine || s.status === 'confirmed';
	const what = ((found ? s.summary : '') || s.text || s.summary || '').trim();
	let when = s.date ? `due ${shortDate(s.date)}` : 'no date';
	if (s.found_time && s.date && s.date === s.found_date) when += `, ${s.found_time} ET`;
	if (mine && s.owner_date && s.found_date && s.owner_date !== s.found_date)
		when += ` (the search found ${shortDate(s.found_date)})`;
	const n = (s.sources ?? []).length;
	const src = n ? `, ${n} source${n === 1 ? '' : 's'}` : '';
	let note: string;
	let tone: 'ok' | 'warn' | 'bad' | 'plain' = 'plain';
	if (s.status === 'confirmed') {
		note = `${mine ? 'your note, confirmed' : 'found by the lookup'}${src}`;
		tone = 'ok';
	} else if (s.status === 'not found') {
		note = 'your note — the search found nothing to support it';
		tone = 'warn';
	} else if (s.status === 'failed') {
		note = `your note — not checked: ${s.fail_reason || 'the check failed'}`;
		tone = 'bad';
	} else {
		note = `your note — not checked yet${checksFrom ? ` (checks at ${checksFrom})` : ''}`;
	}
	const title = !mine
		? "Found by the engine's own lookup."
		: found && s.summary && s.summary !== s.text
			? `Your note: ${s.text}`
			: !found && s.summary
				? `Your note, as typed. The search said: ${s.summary}`
				: 'Your note, as typed.';
	return { what, when, note, tone, title };
}

/** The lookup's own line under the stories: when it last ran and what it found. */
export function pendingLookupLine(v: PendingView | null | undefined): { text: string; tone: 'bad' | 'plain' } | null {
	if (!v) return null;
	if (!v.enabled) return { text: 'Pending stories are switched off.', tone: 'plain' };
	if (v.fault) return { text: `Not working: ${v.fault}. Nothing is shown or checked until it is read.`, tone: 'bad' };
	if (!v.loaded) return { text: 'Reading…', tone: 'plain' };
	const l = v.lookup;
	if (!l) return { text: v.checks_from ? `Not looked up yet — the lookup runs from ${v.checks_from}.` : 'Not looked up yet.', tone: 'plain' };
	const day = shortDate((l.checked_at ?? '').slice(0, 10));
	if (l.status === 'failed') return { text: `Lookup failed${day ? ` ${day}` : ''}: ${l.fail_reason || 'the check failed'}.`, tone: 'bad' };
	// the lookup asks about this week only (today to Sunday); your own notes stay whatever their date
	if (l.status === 'nothing') return { text: `Checked${day ? ` ${day}` : ''}: nothing scheduled this week.`, tone: 'plain' };
	return { text: `Looked up${day ? ` ${day}` : ''}, this week only.`, tone: 'plain' };
}

/** Is something due today or tomorrow for this ticker? (the hollow clock on its chip) */
export const dueSoon = (o: Pick<ListenOverview, 'pending'> | null | undefined, ticker: string): boolean =>
	!!o?.pending?.due_soon?.includes(ticker);

export type ListenReport = { ok: boolean; days: number; error?: string } & Record<string, unknown>;

export const getListenAccess = () => getJSON<{ admin: boolean }>('/simmer/path-a/listen/access');
export const getListenOverview = () => getJSON<ListenOverview>('/simmer/path-a/listen/overview');
export const getListenTicker = (symbol: string) =>
	getJSON<TickerDetail>(`/simmer/path-a/listen/ticker/${encodeURIComponent(symbol)}`);
export const getListenReport = (days = 5) =>
	getJSON<ListenReport>(`/simmer/path-a/listen/report?days=${days}`);
export const addListenSource = (row: {
	ticker: string;
	platform: string;
	handle: string;
	label?: string;
	note?: string;
}) => postJSON<{ ok: boolean; not_read?: string | null }>('/simmer/path-a/listen/sources', row);
export const setListenSourceEnabled = (row: {
	ticker: string;
	platform: string;
	handle: string;
	enabled: boolean;
}) => postJSON<{ ok: boolean }>('/simmer/path-a/listen/sources/enable', row);
/** Remove a source for good: it is kept hidden (not deleted), so the automatic list
 * cannot add it back. */
export const removeListenSource = (row: { ticker: string; platform: string; handle: string }) =>
	postJSON<{ ok: boolean }>('/simmer/path-a/listen/sources/remove', row);

export const setListenExcluded = (row: { ticker: string; excluded: boolean }) =>
	postJSON<{ ok: boolean; exclude: string[] }>('/simmer/path-a/listen/exclude', row);

/** The banner shown while the listening window is closed (null while open). */
export function windowBanner(w: ListenWindow | undefined | null, btc = false): string | null {
	if (!w || w.open) return null;
	return `Listening ${w.label} (window ${w.start}–${w.end} ET, trading days). Nothing is heard, polled or sent to an LLM until then, except by the repo watch${btc ? ' and the Bitcoin listener, which run' : ', which runs'} round the clock.`;
}

/** One saved LLM call of a flow item: the prompt and the raw response, as plain text. */
export interface LlmCall {
	ts?: string;
	stage?: string;
	backend?: string;
	model?: string;
	prompt_version?: string;
	cost_usd?: number;
	latency_s?: number;
	error?: string | null;
	prompt?: string | null;
	response?: string | null;
}

export const getListenLlmCalls = (itemId: string) =>
	getJSON<{ item_id: string; calls: LlmCall[] }>(
		`/simmer/path-a/listen/llm/${encodeURIComponent(itemId)}`
	);

/** The steps whose LLM calls can be shown, and the ledger stages that belong to each. */
export const LLM_STEPS: Record<string, string[]> = {
	judge: ['listen_judge', 'listen_judge_escalated'],
	verdict: ['listen_verdict', 'listen_why'],
	decision: ['listen_desk']
};

/** The calls of ``calls`` made for ``step`` (all of them when none match the step). */
export function callsForStep(calls: LlmCall[], step: string): LlmCall[] {
	const stages = LLM_STEPS[step];
	if (!stages) return [];
	const mine = calls.filter((c) => stages.includes(c.stage ?? ''));
	return mine.length ? mine : calls;
}

/** What each listener hears (pill tooltips). */
export const LISTENER_HELP: Record<string, string> = {
	benzinga: 'Benzinga news headlines for watched tickers',
	x: 'posts from the X accounts followed (per-ticker sources + the market-wide desk accounts)',
	edgar: 'SEC 8-K / 6-K filings',
	wires: 'company press releases (PR Newswire, Business Wire)',
	tape: '1-min price + volume: a sudden spike with no headline yet',
	options_flow: 'unusual options buying while the stock is still flat (09:33–16:00)',
	llm: 'the language models that read and judge each item'
};

/** What a pill means, for its tooltip (owner review 2026-12-22). */
export function pillHelp(name: string, h: ListenerHealth | undefined): string {
	const state = h?.state ?? 'unknown';
	const meaning: Record<string, string> = {
		up: 'connected and working',
		starting: 'connecting',
		down: 'not working right now',
		off: 'switched off',
		no_key: 'no API key configured',
		key_rejected: 'the provider refused the API key or the app — see the reason',
		no_credit: 'the account has no credit',
		cap: "today's spend cap reached",
		fallback: 'answering through the backup model (billed)',
		capped: "today's LLM spend cap reached — free models only",
		closed: 'closed — outside the listening window'
	};
	const what =
		name === 'llm'
			? `the number is LLM calls today`
			: `the number is items heard today for watched tickers`;
	const via = name === 'benzinga' ? "via Alpaca's free stream" : '';
	const head = `${LISTENER_LABEL[name] ?? name}: ${meaning[state] ?? state}`;
	return [head, LISTENER_HELP[name] ?? '', via, what, h?.detail ?? '']
		.filter(Boolean)
		.join(' · ');
}

/** Colour class for a listener state chip. */
export function stateTone(state: string | undefined): 'good' | 'warn' | 'bad' | 'idle' {
	switch (state) {
		case 'up':
			return 'good';
		case 'starting':
		case 'no_credit':
		case 'no_key':
		case 'fallback':
		case 'capped':
			return 'warn';
		case 'down':
		case 'key_rejected':
			return 'bad';
		case 'closed':
		default:
			return 'idle';
	}
}

/** A step box's colour — the SAME meaning for every step (filter … paper):
 *  pass = passed · fail = failed, the item stopped here · neutral = ran but counted
 *  neither for nor against (e.g. options neutral or closed) · wait = being checked
 *  right now (the item is still pending) · skip = not reached. */
export type StepTone = 'pass' | 'fail' | 'neutral' | 'wait' | 'skip';

export function stepTone(step: FlowStep | undefined): Exclude<StepTone, 'wait'> {
	if (!step) return 'skip';
	if (step.ok === null || step.ok === undefined) return 'neutral';
	return step.ok ? 'pass' : 'fail';
}

/** The legend under the step boxes (one meaning per colour, for every step). */
export const STEP_LEGEND: { tone: StepTone; label: string; help: string }[] = [
	{ tone: 'pass', label: 'passed', help: 'this step passed; the item went on to the next one' },
	{ tone: 'fail', label: 'failed', help: 'this step failed; the item stopped here' },
	{ tone: 'neutral', label: 'neutral', help: 'ran, but counted neither for nor against (e.g. options neutral or closed)' },
	{ tone: 'wait', label: 'checking', help: 'being checked right now (e.g. the stock is watched for up to 5 min)' },
	{ tone: 'skip', label: 'not reached', help: 'the item stopped before this step, or the step does not apply' }
];

/** What each step checks, in one line (step tooltips). */
export const STEP_HELP: Record<StepName, string> = {
	filter: 'fresh (published ≤ 15 min before we heard it), not empty, not already explained by today\'s story',
	judge: 'the first of two LLM reads (items heard before 2026-12-28, when the single read went live, and the market desk\'s triage): is it about this company, new, and pointing up or down?',
	verdict: 'the LLM read (one per item): about this company, new, direction, sentiment and how material it is — must clear the thresholds',
	stock: 'does the stock follow? a price move on extra volume, checked every 30 s for up to 5 min',
	options: 'do the options agree? the matching side\'s premium and volume up vs before the news (optional)',
	decision: 'would trade (and which tier) or not, from the steps before',
	paper: 'was a paper trade (simulated) booked for the users watching this ticker?',
	test: 'a volume move the stock and the options confirmed, with no news found: a test trade in the test ledger (no user account, not a signal)',
	trial: 'a looser rule tried on this item after its own result was final: a trial trade in the test ledger, or why not (no user account, not a signal, never changes the result)',
	move_signal:
		'only while the confirmed-move rule has passed its bar: a paper trade booked for every user who watches the ticker, beside the item (its result does not change). Paper only — never sent to a broker'
};

const TONE_WORDS: Record<StepTone, string> = {
	pass: 'passed',
	fail: 'failed — stopped here',
	neutral: 'neutral — did not count either way',
	wait: 'checking now',
	skip: 'not reached'
};

/** "60 s" → "1 minute", "45 s" → "45 seconds", "300 s" → "5 minutes". */
function span(seconds: number): string {
	const n = Math.max(0, Math.round(seconds));
	if (n < 60) return `${n} second${n === 1 ? '' : 's'}`;
	const m = Math.round(n / 60);
	return `${m} minute${m === 1 ? '' : 's'}`;
}

const num = (re: RegExp, text: string): number | null => {
	const m = re.exec(text);
	return m ? Math.abs(Number(m[1])) : null;
};

/**
 * What happened at a step, in one short plain sentence (owner, 2026-12-28: "so a dummy can
 * understand, not more than 8 to 10 words"). The engine's own reason, with its numbers,
 * stays one click away (click the step). A reason this does not know is shown as it is.
 */
export function plainStep(name: string, step: FlowStep | undefined): string {
	if (!step) return 'Not reached.';
	const r = (step.reason ?? '').trim();
	const low = r.toLowerCase();
	const d = (step.data ?? {}) as Record<string, unknown>;
	const raw = (): string => {
		const t = r.replace(/^no trial trade: /, '').replace(/^not confirmed: /, '');
		return t ? `${t[0].toUpperCase()}${t.slice(1)}${/[.!?]$/.test(t) ? '' : '.'}` : step.ok ? 'Passed.' : step.ok === false ? 'Stopped here.' : 'Did not count either way.';
	};
	// A check that broke is a fault, never a market result (owner: what is not working
	// shows as a fault). By its shape, at the START of the reason only: a headline may
	// say "error" or "timeout" too.
	const broke = /^(\w*(?:Error|Timeout|Exception))\b/.exec(r);
	if (broke) return `This check failed: ${broke[1]}.`;
	if (/^booking failed/.test(low)) return 'This check failed: the trade could not be booked.';
	const read = (): string => {
		// the AI read (judge / verdict)
		if (low.startsWith('reason:')) return 'News was found behind the move.';
		// the market desk's read: "m=0.80 market-wide <gist>" / "not market-moving: <gist>"
		if (low.startsWith('m=')) return step.ok === true ? 'Read as market news that matters.' : step.ok === false ? 'Too minor to move the market.' : '';
		if (low.startsWith('not market-moving')) return 'Not market-moving news.';
		if (low.startsWith('repeat of')) return 'Same story as an earlier one today.';
		// the read did not happen: a fault, never a verdict on the news
		if (low === 'free tier busy') return 'Not read: the free AI was busy.';
		if (low === 'no llm') return 'Not read: no AI is set up.';
		if (low === 'cost cap') return "Not read: today's AI budget is used up.";
		if (/^(?:\w+ ){0,3}error\b|^bad llm output|^unreadable|^no answer/.test(low)) return 'The AI read failed.';
		if (low.startsWith('no reason found')) return 'No news found behind the move.';
		if (low.includes('after the last time a trade can open')) return 'Too late in the day to trade — not searched.';
		if (low.includes('did not qualify')) return 'Not searched: the price move was too small.';
		if (low.includes('checked first')) return 'The price move is checked first.';
		if (step.ok === true) return low.startsWith('down,') ? 'Read as bad news that matters.' : low.startsWith('up,') ? 'Read as good news that matters.' : '';
		if (low.includes('not relevant')) return 'Not about this company.';
		if (low.includes('not new')) return 'Already known — not new.';
		if (low.includes('no clear direction') || low.includes('sentiment')) return 'Not clearly good or bad news.';
		if (low.includes('materiality')) return 'Too minor to move the stock.';
		return '';
	};
	let out = '';
	if (name === 'filter') {
		const age = num(/^fresh: ([\d.]+) min/, low);
		if (step.ok && age !== null && low.includes('no publish time')) out = 'Heard in time; its publish time is unknown.';
		else if (step.ok && age !== null) out = `Heard in time, ${span(age * 60)} after it came out.`;
		else if (low.startsWith('too short')) out = 'Too short to mean anything.';
		else if (low.startsWith('move already explained')) out = "Today's news already explains this move.";
		else if (low.startsWith('repeat')) out = 'Same story as an earlier one today.';
		else if (low.startsWith('reply to')) out = 'A reply to someone else — not news.';
		else if (low.startsWith('stale')) out = 'Old news — it reached us too late.';
		else if (low.startsWith('empty')) out = 'Nothing to read.';
	} else if (name === 'judge' || name === 'verdict') {
		out = read();
	} else if (name === 'stock') {
		const mv = /move ([-+]?[\d.]+)%/.exec(low);
		const move = mv ? Number(mv[1]) : null;
		const need = /not ≥ ([\d.]+)% (up|down)/.exec(low);
		const win = num(/window (\d+) s/, low);
		const vol = num(/volume ([\d.]+)×/, low);
		const went = (x: number) => (x > 0 ? `rose ${x}%` : x < 0 ? `fell ${-x}%` : 'did not move');
		if (/no bars since|not enough bars|could not be re-read/.test(low)) out = 'No price data to check.';
		else if (step.ok === true && move !== null && low.includes('volume not judged')) out = `Price ${went(move)}; volume could not be judged.`;
		else if (step.ok === true && move !== null && vol !== null) out = `Price ${went(move)} on ${vol}× the usual volume.`;
		else if (step.ok === false && /volume [\d.]+× </.test(low)) out = 'Not enough trading volume behind the move.';
		else if (step.ok === false && move !== null && need) {
			const want = need[2] === 'up' ? 1 : -1;
			if (move * want > 0) out = `Price ${went(move)}; needed ${need[1]}%${win ? ` within ${span(win)}` : ''}.`;
			else out = `Price ${went(move)}; it needed to ${want > 0 ? 'rise' : 'fall'} ${need[1]}%.`;
		}
	} else if (name === 'options') {
		if (low.startsWith('options market closed')) out = 'The options market was closed.';
		else if (low.startsWith('not read yet')) out = 'Not checked: the stock did not follow.';
		else if (/no matching|expiration changed|no option snapshot/.test(low)) out = 'No options data to compare.';
		else if (low.startsWith('no option baseline')) out = 'No earlier options reading to compare with.';
		else if (low.startsWith('options contradict')) out = 'Options traders bet against the move.';
		else if (low.startsWith('neutral')) out = 'Options traders did not pick a side.';
		else if (step.ok === true && /^(calls|puts) mid/.test(low)) out = 'Options traders backed the move.';
	} else if (name === 'decision') {
		if (low.startsWith('same move as an earlier')) out = 'Same move as an earlier signal; not counted again.';
		else if (low.includes('too small without options')) out = 'No signal: a small move, and options did not back it.';
		else if (low.includes('stock did not confirm')) out = 'No signal: the price did not follow through.';
		else if (low.includes('no public reason')) out = 'No signal: no news behind the move.';
		else if (low.startsWith('session ended')) out = 'No signal: the trading day ended first.';
		else if (low.includes('options contradict')) out = 'No signal: options traders bet against it.';
		else if (step.ok === true && d.tier) out = 'Signal: the market confirmed the news.';
	} else if (name === 'paper') {
		if (Number(d.booked) > 0) out = 'A paper trade was opened.';
	} else if (name === 'test') {
		if (step.ok === true && low.startsWith('test trade booked')) out = 'Test trade taken — not a real signal.';
	} else if (name === 'move_signal') {
		if (Number(d.booked) > 0) out = 'Confirmed-move paper trade opened — paper only.';
		else if (low.includes('already has one')) out = 'This move already has its paper trade.';
	} else if (name === 'trial') {
		const at = num(/passed at (\d+) s/, low);
		const mins = num(/in (\d+) min either/, low);
		if (Number(d.booked) > 0) out = 'Trial trade taken — a test, not a signal.';
		else if (low.includes('faded during the search')) out = 'The move faded while the news was looked up.';
		else if (low.includes('without a rating')) out = 'The news found came without a rating.';
		else if (low.includes('recorded only')) out = 'Recorded only: options did not back the move.';
		else if (low.includes('no trade can open now')) out = 'Too late in the day to trade.';
		else if (at !== null && low.includes('options turned')) out = `Price followed after ${span(at)}, then options turned against it.`;
		else if (at !== null && low.includes('faded')) out = `Price followed after ${span(at)}, then faded before the check ended.`;
		else if (mins !== null) out = `Still no price follow-through after ${mins} minutes.`;
		else if (low.includes('confirmed late')) out = 'Followed late, but too small without options support.';
		else if (low.includes('no reason found')) out = 'No news found behind the move.';
		else if (low.includes('did not qualify')) out = 'The price move was too small.';
		else if (low.includes('too small without')) out = 'Move too small without options support.';
		else if (low.includes('market closed')) out = 'The market was closed.';
		else if (low.includes('searches are used')) out = "Today's trial news searches are used up.";
		else if (low.includes('already made a signal')) out = 'The headline already made its own signal.';
		else if (low.includes('options contradict')) out = 'Options traders bet against the move.';
		else if (low.includes('points another way')) out = 'The news found points the other way.';
	}
	return out || raw();
}

/** A step box's tooltip: "<Step>: <one short sentence>" (click the step for the full reason). */
export function stepTitle(name: string, step: FlowStep | undefined, tone: StepTone): string {
	const head = `${name[0]?.toUpperCase() ?? ''}${name.slice(1)}`;
	if (tone === 'wait') return `${head}: checking now.`;
	return `${head}: ${tone === 'skip' ? 'not reached.' : plainStep(name, step)}`;
}

/** Steps in display order, with gaps for steps the item never reached. On a pending item
 *  the first missing step is the one being worked on ("wait"). */
export function orderedSteps(
	item: Pick<FlowItem, 'steps'> & { outcome?: string }
): { name: StepName; step?: FlowStep; tone: StepTone }[] {
	const by = new Map((item.steps ?? []).map((s) => [s.name, s]));
	// "judge" only exists on older items and desk posts (one read since 2026-12-24), "paper"
	// on a would-trade, "test" on a test trade: no gap box on the rest
	const names = STEP_ORDER.filter((name) => !OPTIONAL_STEPS.includes(name) || by.has(name));
	let waiting = item.outcome === 'pending';
	return names.map((name) => {
		const step = by.get(name);
		let tone: StepTone = stepTone(step);
		if (!step && waiting) {
			tone = 'wait';
			waiting = false;
		}
		return { name, step, tone };
	});
}

/** Heard minus published, in seconds (null when either time is unknown). */
export function leadSeconds(item: Pick<FlowItem, 'heard_at' | 'published_at'>): number | null {
	if (!item.published_at || !item.heard_at) return null;
	const h = Date.parse(item.heard_at);
	const p = Date.parse(item.published_at);
	if (Number.isNaN(h) || Number.isNaN(p)) return null;
	return Math.round((h - p) / 1000);
}

/** "42s", "3m 05s", "1h 02m" — the heard-after-published lag. */
export function fmtLag(sec: number | null): string {
	if (sec === null) return '—';
	const sign = sec < 0 ? '−' : '';
	let s = Math.abs(sec);
	if (s < 60) return `${sign}${s}s`;
	const h = Math.floor(s / 3600);
	s -= h * 3600;
	const m = Math.floor(s / 60);
	const r = s - m * 60;
	return h
		? `${sign}${h}h ${String(m).padStart(2, '0')}m`
		: `${sign}${m}m ${String(r).padStart(2, '0')}s`;
}

export const OUTCOME_LABEL: Record<string, string> = {
	pending: 'checking',
	dropped: 'dropped',
	repeat: 'repeat',
	weak: 'not strong',
	unconfirmed: 'not confirmed',
	cut_off: 'cut off by close',
	session_ended: 'session ended',
	would_trade: 'would trade',
	routed: 'routed',
	noted: 'recorded',
	error: 'error'
};

/** What each outcome means (outcome label tooltips). */
export const OUTCOME_HELP: Record<string, string> = {
	pending: 'still being checked',
	dropped: 'filtered out: stale, empty, not about this company, or already explained by today\'s story',
	repeat: 'the same story was already heard today',
	weak: 'not material or not directional enough to act on',
	unconfirmed: 'the news passed, but the stock did not follow (or options pointed the other way)',
	cut_off: 'heard too close to 16:00 to finish the 5-min stock check — not counted as a failed confirm',
	session_ended: 'the listening window closed before it could be confirmed',
	would_trade: 'news passed and the market confirmed it — books a paper trade (from 09:33 until 20 min before the close; the strongest calls until 10 min before)',
	routed: 'market desk: handed to the tickers it affects',
	noted: 'repo watch: the verdict takes a side and names what it affects. Recorded only: no trade and no alert',
	error: 'something failed while checking this item'
};

/** The outcome key to show: "unconfirmed" splits into cut off by the close / session ended. */
export function outcomeKey(item: Pick<FlowItem, 'steps' | 'outcome'>): string {
	if (item.outcome !== 'unconfirmed') return item.outcome;
	const dec = item.steps?.find((s) => s.name === 'decision');
	if (dec?.data && (dec.data as Record<string, unknown>).cut_by_close) return 'cut_off';
	const any = (item.steps ?? []).some((s) => (s.reason ?? '').startsWith('session ended'));
	return any ? 'session_ended' : 'unconfirmed';
}

/** A reason the engine found behind a volume move that did NOT count as news. */
export interface MoveReason {
	key: string;
	/** when the reason was published (else when the move was heard) */
	at: string;
	/** when the first move it was found behind was heard */
	moveAt: string;
	gist: string;
	direction: 'up' | 'down' | 'none';
	source: string;
	url: string | null;
	why: string;
	/** how many moves today it was found behind */
	moves: number;
	/** a test trade was booked on one of them */
	booked: boolean;
	note: string;
}

const REASON_FAIL: Record<string, string> = {
	weak: 'too minor to count as news',
	direction: 'points the other way',
	no_direction: 'points neither way'
};

/**
 * Today's reasons found behind a move that were not counted (owner, 2026-12-30: a
 * decision and a trial alert rested on a finding that "Today's story" did not show).
 * A reason that counted is a story line already; these are the rest — rated too minor,
 * or pointing against the move. One line per reason, however many moves it sat behind.
 */
export function moveReasons(items: Pick<FlowItem, 'heard_at' | 'steps'>[] | null | undefined): MoveReason[] {
	const by = new Map<string, MoveReason>();
	const rows = [...(items ?? [])].sort((a, b) => String(a.heard_at).localeCompare(String(b.heard_at)));
	for (const it of rows) {
		const st = (it.steps ?? []).find((s) => s.name === 'verdict');
		const d = (st?.data ?? {}) as Record<string, unknown>;
		const fail = typeof d.fail === 'string' ? d.fail : '';
		const gist = typeof d.gist === 'string' ? d.gist.trim() : '';
		if (!st || d.why !== true || !gist || !(fail in REASON_FAIL)) continue;
		const src = (Array.isArray(d.sources) ? d.sources[0] : null) as Record<string, unknown> | null;
		const publisher = typeof src?.publisher === 'string' ? src.publisher : '';
		const published = typeof src?.published_at === 'string' ? src.published_at : '';
		const key = publisher && published ? `${publisher}|${published}` : gist.toLowerCase();
		const trial = (it.steps ?? []).find((s) => s.name === 'trial');
		const booked = typeof trial?.data?.booked === 'number' && trial.data.booked > 0;
		const had = by.get(key);
		if (had) {
			had.moves += 1;
			had.booked = had.booked || booked;
			continue;
		}
		const rating = (d.rating ?? {}) as Record<string, unknown>;
		const sent = typeof rating.sentiment === 'number' ? rating.sentiment : 0;
		const detail = fail === 'weak' ? (/too weak \(([^)]+)\)/.exec(st.reason ?? '')?.[1] ?? '') : '';
		by.set(key, {
			key,
			at: published || it.heard_at,
			moveAt: it.heard_at,
			gist,
			direction: sent > 0 ? 'up' : sent < 0 ? 'down' : 'none',
			source: publisher,
			url: typeof src?.url === 'string' && /^https?:\/\//i.test(src.url) ? src.url : null,
			why: REASON_FAIL[fail] + (detail ? ` (${detail})` : ''),
			moves: 1,
			booked,
			note: ''
		});
	}
	const out = [...by.values()];
	for (const r of out) {
		const behind = r.moves > 1 ? `found behind ${r.moves} moves` : 'found behind a move';
		const says = r.direction === 'none' ? '' : `news ${r.direction}`;
		r.note = [says, r.source, behind, r.why, r.booked ? 'test trade taken' : ''].filter(Boolean).join(' · ');
	}
	return out.sort((a, b) => a.at.localeCompare(b.at));
}

/**
 * The mark before a ticker's name when it has a story today (owner, 2026-12-28: see
 * from the row of tickers which ones have a story, without opening each). The arrow is
 * the latest line's direction; `spent` = the market's reaction to every line has faded
 * (trading volume back to normal for a while) — a hollow mark, since nothing on the site
 * is shown faded. It is about the reaction, never about money (owner, 2026-12-30: "all
 * spent" read as a budget). null = no story today.
 */
export function storyMark(
	story: StoryLine[] | null | undefined
): { glyph: string; direction: 'up' | 'down' | 'none'; confirmed: boolean; lines: number; spent: boolean; help: string } | null {
	const lines = (story ?? []).filter((l) => l && (l.gist ?? '').trim());
	if (!lines.length) return null;
	const live = lines.filter((l) => l.live !== false);
	const last = (live.length ? live : lines)[(live.length ? live : lines).length - 1];
	const direction = last.direction === 'up' || last.direction === 'down' ? last.direction : 'none';
	const spent = !live.length;
	const glyph = spent
		? direction === 'up' ? '△' : direction === 'down' ? '▽' : '□'
		: direction === 'up' ? '▲' : direction === 'down' ? '▼' : '■';
	const n = `${lines.length} line${lines.length === 1 ? '' : 's'}`;
	const mark = lineMark(last);
	// green or red only when the stock confirmed the latest line; else it is said in words
	const way = !mark ? 'no direction' : mark.confirmed ? `news ${direction}, confirmed by the stock` : mark.text;
	return {
		glyph,
		direction,
		confirmed: !!mark?.confirmed,
		lines: lines.length,
		spent,
		help: `${glyph} story today: ${n}, latest ${way}${live.length ? '' : lines.every((l) => l.carried) ? ' — from earlier today, no longer measured' : ' — reaction faded'}`
	};
}

/** A ticker chip's tooltip: the company and what its marks mean. */
export function tickerChipHelp(
	t: string,
	s:
		| (Partial<Pick<TickerSummary, 'on_demand' | 'rq' | 'company' | 'not_read' | 'story'>> & { counts?: Record<string, number> })
		| undefined
): string {
	const parts = [s?.company && s.company !== t ? `${t} — ${s.company}` : t];
	const mark = storyMark(s?.story);
	if (mark) parts.push(mark.help);
	// (where the ticker came from is not said here: the chip's own marks already show it —
	// owner, 2026-12-30)
	if (s?.counts?.would_trade) parts.push(`● ${s.counts.would_trade} would-trade today`);
	if (s?.not_read)
		parts.push(`! ${s.not_read} source${s.not_read === 1 ? '' : 's'} switched on but not read — open it to see why`);
	return parts.join(' · ');
}

/** What a tier means (tier label tooltips). */
export const TIER_HELP: Record<string, string> = {
	strong: 'strong — the stock moved and the options agreed',
	stock_only: 'stock only — a big, holding move on heavy volume; options were neutral, closed or missing',
	flow_lead: 'options led — unusual options buying came first and the stock then broke the same way'
};

/** A source row's tooltip. With a coverage label, that says whether it is read (a
 * source can be switched on and still have no listener behind it). */
export function sourceHelp(
	s: Pick<ListenSource, 'origin' | 'enabled' | 'note' | 'platform' | 'coverage'>
): string {
	const origin =
		s.origin === 'manual' ? 'added by hand (never changed by the automatic lists)' : 'found automatically by the source map';
	const state = s.coverage
		? `${coverageLabel(s.coverage)} — ${s.coverage.text}`
		: s.enabled
			? 'on — listened to'
			: 'off — not listened to';
	return [`${s.platform} · ${origin}`, state, s.note ?? ''].filter(Boolean).join(' · ');
}

const COVERAGE_LABELS: Record<SourceCoverage['state'], string> = {
	live: 'read live',
	listed: 'not read',
	held: 'not read',
	off: 'off',
	rejected: 'rejected',
	reference: 'reference',
	na: 'n/a'
};

/** Switched on, and not read: a fault. */
export function isNotRead(c?: Pick<SourceCoverage, 'state'> | null): boolean {
	return c?.state === 'listed' || c?.state === 'held';
}

/** "read live" / "not read" / "off" / "rejected" / "reference" / "n/a" ('' with no label). */
export function coverageLabel(c?: Pick<SourceCoverage, 'state'> | null): string {
	return c ? (COVERAGE_LABELS[c.state] ?? '') : '';
}

/** The label's colour: good = read · warn = a fault (switched on, not read), or an
 * account the automatic check switched off (worth a look: it may be the company's
 * own) · muted = switched off by hand, or does not apply. */
export function coverageTone(c?: Pick<SourceCoverage, 'state'> | null): 'good' | 'warn' | 'muted' {
	return c?.state === 'live' ? 'good' : isNotRead(c) || c?.state === 'rejected' ? 'warn' : 'muted';
}

/** The reason line under a row: for a fault and for a rejected account ('' else). */
export function coverageReason(c?: SourceCoverage | null): string {
	return c && (isNotRead(c) || c.state === 'rejected') ? c.text : '';
}

/** When a source last delivered something for the ticker: "last Dec 24, 11:05 AM ET",
 * "nothing in 30 days", "last delivery unknown" (the read failed), or '' for a source
 * nobody reads. */
export function lastDelivery(
	c: SourceCoverage | null | undefined,
	cov?: Pick<TickerCoverage, 'last_known' | 'lookback_days'> | null
): string {
	if (!c || ['listed', 'off', 'na', 'rejected', 'reference'].includes(c.state)) return '';
	if (c.last_at) {
		const d = new Date(c.last_at);
		if (!Number.isNaN(d.getTime())) {
			const at = d.toLocaleString('en-US', {
				month: 'short',
				day: 'numeric',
				hour: 'numeric',
				minute: '2-digit',
				timeZone: 'America/New_York'
			});
			return `last ${at} ET`;
		}
	}
	if (cov && cov.last_known === false) return 'last delivery unknown';
	return `nothing in ${cov?.lookback_days ?? 30} days`;
}

export type PaneKey = 'heard' | 'sources';

/** The two tabs of a ticker's right-hand pane (owner, 2026-12-30: the left column holds
 * only what is pending and today's story; the sources get the wide pane, behind a tab).
 * Each label carries its count, so the tab that is not open still says what is in it —
 * and a source that is switched on but not read, or a feed read for every ticker that is
 * not being read, marks the Sources tab as a fault, since the rows that say so are no
 * longer always on screen. */
export function paneTabs(
	d?: Pick<TickerDetail, 'items' | 'sources' | 'coverage'> | null
): { key: PaneKey; label: string; fault: boolean; title: string }[] {
	const heard = d?.items?.length ?? 0;
	const sources = d?.sources?.length ?? 0;
	const rows = (d?.coverage?.listed ?? 0) + (d?.coverage?.held ?? 0);
	// the feeds are not source rows: coverage counts them nowhere, so they are counted here
	const feeds = (d?.coverage?.feeds ?? []).filter((f) => isNotRead(f)).length;
	const faults: string[] = [];
	if (rows) faults.push(`${rows} source${rows === 1 ? '' : 's'} switched on but not read`);
	if (feeds) faults.push(`${feeds} feed${feeds === 1 ? '' : 's'} not being read`);
	return [
		{
			key: 'heard',
			label: heard ? `Heard today (${heard})` : 'Heard today',
			fault: false,
			title: 'every headline and volume move heard for this ticker today, and the steps each went through'
		},
		{
			key: 'sources',
			label: sources ? `Sources (${sources})` : 'Sources',
			fault: faults.length > 0,
			title: faults.length
				? `! ${faults.join(' · ')} — open to see why`
				: "where this ticker's news is first published: see each one's state, add one, switch one off or remove it"
		}
	];
}

/** "3 of 9 read live · 5 not read · 2 rejected by the account check · 1 off · 2 kept
 * for reference" ('' with no sources). The company's own pages are kept for reference
 * and are not counted among the sources to read. */
export function coverageSummary(c?: TickerCoverage | null): string {
	if (!c) return '';
	const rejected = c.rejected ?? 0;
	const reference = c.reference ?? 0;
	const total = c.live + c.listed + c.off + c.held + rejected;
	if (!total && !reference) return '';
	const parts = total ? [`${c.live} of ${total} read live`] : [];
	if (c.listed + c.held) parts.push(`${c.listed + c.held} not read`);
	if (rejected) parts.push(`${rejected} rejected by the account check`);
	if (c.off) parts.push(`${c.off} off`);
	if (reference) parts.push(`${reference} kept for reference`);
	return parts.join(' · ');
}

/** What stands before the add form's box: "@" where the platform's names start with
 * it ('' for a link, a wire name, a number). */
export function handlePrefix(platform: string): string {
	return platform === 'x' || platform === 'stocktwits' ? '@' : '';
}

/** The add form's hint, by the kind of source picked. */
export function handlePlaceholder(platform: string): string {
	if (platform === 'x' || platform === 'stocktwits') return 'handle';
	if (platform === 'edgar') return 'SEC company number (CIK)';
	if (platform === 'wire') return 'wire name, e.g. Business Wire';
	if (platform === 'benzinga') return 'name';
	if (platform === 'github') return 'organisation, e.g. anthropics';
	return 'https://…';
}

/** A source as the page names it: "@saylor", or the link / name as it is. */
export function sourceName(s: Pick<ListenSource, 'platform' | 'handle'>): string {
	if (s.platform === 'github') return `github.com/${s.handle}`;
	return `${s.platform === 'x' ? '@' : ''}${s.handle}`;
}

/** Kinds read for every watched ticker whether or not the ticker lists them: taking
 * the row away does not stop the feed. */
const ALWAYS_READ = ['wire', 'edgar', 'benzinga'];

/** The question asked before a source is removed. */
export function removeConfirm(s: Pick<ListenSource, 'platform' | 'handle' | 'ticker'>): string {
	if (s.platform === 'github')
		return `Remove ${sourceName(s)} from the repo watch? It will no longer be checked. What it already recorded stays. Add it again to undo.`;
	const what = ALWAYS_READ.includes(s.platform)
		? 'It will no longer be listed. The feed itself is still read: it is read for every watched ticker.'
		: 'It will no longer be listed or listened to.';
	return `Remove ${sourceName(s)} from ${s.ticker}? ${what} The automatic list will not bring it back; add it by hand to undo.`;
}

/** The line shown after a removal. */
export function removedMessage(s: Pick<ListenSource, 'platform' | 'handle'>): string {
	return `Removed ${sourceName(s)}.`;
}

/** The add form's message: a source nothing reads is said at once. */
export function addedMessage(notRead?: string | null): string {
	if (!notRead) return 'Added — listeners pick it up within a minute.';
	// the company's own pages are kept on purpose: a note, not a fault
	return notRead.startsWith('Kept as') ? `Added. ${notRead}` : `Added, but it is NOT read: ${notRead}`;
}

/** The tickers a desk item named, from its decision step (or the judge's guess). */
export function deskTickers(item: Pick<FlowItem, 'steps'>): DeskTicker[] {
	const dec = item.steps.find((s) => s.name === 'decision');
	const fromDec = dec?.data?.tickers;
	if (Array.isArray(fromDec)) return fromDec as DeskTicker[];
	const judge = item.steps.find((s) => s.name === 'judge');
	const fromJudge = judge?.data?.tickers;
	return Array.isArray(fromJudge) ? (fromJudge as DeskTicker[]) : [];
}

/** The desk's read of a post: gist, materiality, market-wide, sectors. */
export function deskRead(item: Pick<FlowItem, 'steps'>): {
	gist: string;
	materiality: number | null;
	marketWide: boolean;
	sectors: string[];
	published: boolean;
} {
	const j = item.steps.find((s) => s.name === 'judge')?.data ?? {};
	const dec = item.steps.find((s) => s.name === 'decision')?.data ?? {};
	const sectors = Array.isArray(j.sectors)
		? (j.sectors as { name?: string }[]).map((x) => String(x?.name ?? '')).filter(Boolean)
		: [];
	const m = typeof j.materiality === 'number' ? j.materiality : null;
	const pub = (dec.publish ?? {}) as { sent?: boolean };
	return {
		gist: typeof j.gist === 'string' ? j.gist : '',
		materiality: m,
		marketWide: j.market_wide === true,
		sectors,
		published: pub.sent === true
	};
}

/** Item platform as shown on the page ("options" = the options-first ear). */
export function platformLabel(platform: string): string {
	if (platform === 'github') return 'GitHub';
	return platform === 'options' ? 'options flow' : platform;
}

// ---- Repo watch: what a short list of GitHub organisations newly publish, read round
// the clock and recorded with a verdict. Record only — no trade, no alert.

export interface RepoSource extends ListenSource {
	known?: number | null; // repositories remembered so far (null = not checked yet)
	fault?: string | null; // why its last check failed
}

export interface RepoWatch {
	state: 'off' | 'no sources' | 'failing' | 'starting' | 'on' | 'unknown';
	sources?: RepoSource[];
	items?: FlowItem[];
	checked_at?: string | null;
	next_at?: string | null;
	check_s?: number;
	token?: boolean;
	github_left?: number | null;
	calls_left?: number | null;
	calls_daily?: number;
	new_today?: number;
	read_today?: number;
	noted_today?: number;
	waiting?: number;
	waiting_why?: string; // why the waiting ones were not read
	stalled?: string | null; // no check is finishing: since when, or why
	faults?: { org: string; text: string }[];
	notes?: { org: string; text: string }[]; // standing limitations: read all the same
	memory_error?: string | null;
	last_error?: string | null;
}

export interface RepoTicker {
	ticker: string;
	direction: 'up' | 'down';
	confidence?: number;
	why?: string;
}

/** One document's verdict, as saved in a repo item's verdict step. */
export interface RepoDoc {
	passed: boolean | null; // true = takes a side, names a ticker, material enough; null = no answer
	reason: string;
	document: string;
	url: string;
	what: string;
	asset: string;
	stance: 'bullish' | 'bearish' | 'neutral' | '';
	sentiment: number | null;
	materiality: number | null;
	confidence: number | null;
	horizon: string;
	isNew: boolean | null;
	evidence: string;
	evidenceFound: boolean;
	flipsIf: string;
	tickers: RepoTicker[];
}

export const RECORD_ONLY = 'recorded only';
export const RECORD_ONLY_HELP =
	'The repo watch records what it reads. It places no trade (not even on the test ledger) and sends no alert.';

const _str = (v: unknown): string => (typeof v === 'string' ? v : '');
const _num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null);

/** The verdicts of a repo item, one per document read, in the order read. */
export function repoDocs(item: Pick<FlowItem, 'steps'>): RepoDoc[] {
	return (item.steps ?? [])
		.filter((s) => s.name === 'verdict')
		.map((s) => {
			const d = (s.data ?? {}) as Record<string, unknown>;
			const stance = _str(d.stance);
			const tickers = Array.isArray(d.tickers)
				? (d.tickers as Record<string, unknown>[])
						.filter((t) => t && typeof t.ticker === 'string' && (t.direction === 'up' || t.direction === 'down'))
						.map((t) => ({
							ticker: String(t.ticker),
							direction: t.direction as 'up' | 'down',
							confidence: _num(t.confidence) ?? undefined,
							why: _str(t.why) || undefined
						}))
				: [];
			return {
				passed: s.ok ?? null,
				reason: s.reason ?? '',
				document: _str(d.document),
				url: _str(d.url),
				what: _str(d.what),
				asset: _str(d.asset),
				stance: stance === 'bullish' || stance === 'bearish' || stance === 'neutral' ? stance : '',
				sentiment: _num(d.sentiment),
				materiality: _num(d.materiality),
				confidence: _num(d.confidence),
				horizon: _str(d.horizon),
				isNew: typeof d.is_new === 'boolean' ? d.is_new : null,
				evidence: _str(d.evidence),
				evidenceFound: d.evidence_found === true,
				flipsIf: _str(d.flips_if),
				tickers
			};
		});
}

/** Why a repo item has no verdict to show: the scan's reason (nothing here names
 * something traded), or what failed. '' when it has one. */
export function repoScanNote(item: Pick<FlowItem, 'steps' | 'outcome'>): string {
	if (repoDocs(item).some((d) => d.passed !== null)) return '';
	const failed = item.steps?.find((s) => s.name === 'verdict')?.reason;
	return failed || item.steps?.find((s) => s.name === 'filter')?.reason || '';
}

/** What a recorded item says about one ticker: the passing verdict that names it. */
export function repoNoteFor(
	item: Pick<FlowItem, 'steps'>,
	ticker: string
): { doc: RepoDoc; hit: RepoTicker } | null {
	for (const doc of repoDocs(item)) {
		if (doc.passed !== true) continue;
		const hit = doc.tickers.find((t) => t.ticker === ticker);
		if (hit) return { doc, hit };
	}
	return null;
}

/** "+0.45" / "−0.30": a sentiment with its sign. */
export function signed(v: number | null): string {
	if (v === null) return '—';
	return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(2)}`;
}

/** The repo watch's status line: what it is doing and how much it has left. */
export function repoStatus(r: RepoWatch, now: Date = new Date()): string {
	const mins = (iso?: string | null): number | null => {
		const t = iso ? new Date(iso).getTime() : NaN;
		return Number.isNaN(t) ? null : Math.round((t - now.getTime()) / 60000);
	};
	const parts: string[] = [];
	const every = r.check_s ? `every ${Math.round(r.check_s / 60)} min, round the clock` : 'round the clock';
	if (r.state === 'off') return 'Switched off in the settings.';
	if (r.state === 'no sources') return 'No organisation is switched on, so nothing is checked.';
	const last = mins(r.checked_at);
	const next = mins(r.next_at);
	parts.push(`Checked ${every}`);
	parts.push(last === null ? 'first check not done yet' : `last ${Math.max(0, -last)} min ago`);
	if (next !== null) parts.push(next <= 0 ? 'next now' : `next in ${next} min`);
	parts.push(`today: ${r.new_today ?? 0} new, ${r.read_today ?? 0} read, ${r.noted_today ?? 0} recorded`);
	if (r.waiting) parts.push(`${r.waiting} waiting to be read`);
	if (typeof r.calls_left === 'number' && r.calls_daily) parts.push(`AI reads left today ${r.calls_left}/${r.calls_daily}`);
	return parts.join(' · ') + '.';
}

/** What is wrong with the repo watch, in words, or null. A watch that is switched on
 * and not reading is a fault, shown with its reason. */
export function repoFault(r: RepoWatch): string | null {
	if (r.state === 'off' || r.state === 'no sources') return null;
	if (r.memory_error) return r.memory_error;
	if (r.stalled) return r.stalled;
	const faults = r.faults ?? [];
	if (r.state === 'failing' && faults.length) return `No organisation could be checked: ${faults[0].text}`;
	if (r.state === 'unknown') return 'Its state could not be read.';
	// switched on, new repositories seen, and not read: said with the reason
	if ((r.waiting ?? 0) > 0 && r.waiting_why) return `${r.waiting} waiting to be read: ${r.waiting_why.replace(/\.$/, '')}.`;
	return r.last_error || null;
}

/** The line shown after an organisation is added. */
export const REPO_ADDED =
	'Added. Its first check, within a minute, only remembers what it already has; from then on, each newly published repository is read.';

/** The confirm tier of a would-trade decision (strong | stock_only | flow_lead). */
export const TIER_LABEL: Record<string, string> = {
	strong: 'stock + options',
	stock_only: 'stock only',
	flow_lead: 'options led'
};

export function itemTier(item: Pick<FlowItem, 'steps'>): { tier: string; label: string; confirmS: number | null } | null {
	const dec = item.steps.find((s) => s.name === 'decision');
	const tier = dec?.data?.tier;
	if (typeof tier !== 'string' || !tier) return null;
	const c = dec?.data?.confirm_s;
	return { tier, label: TIER_LABEL[tier] ?? tier, confirmS: typeof c === 'number' ? c : null };
}

/** A would-trade's paper booking (its "paper" step): booked for N users @ $x, or why not. */
export function itemPaper(
	item: Pick<FlowItem, 'steps'>
): { booked: number; entry: number | null; contract: string | null; text: string } | null {
	const st = item.steps.find((s) => s.name === 'paper');
	if (!st) return null;
	const d = (st.data ?? {}) as Record<string, unknown>;
	const booked = typeof d.booked === 'number' ? d.booked : 0;
	const entry = typeof d.entry === 'number' ? d.entry : null;
	const c = (d.contract ?? null) as Record<string, unknown> | null;
	const contract =
		c && typeof c.strike === 'number' && typeof c.side === 'string'
			? `${c.strike}${c.side === 'call' ? 'C' : 'P'}${typeof c.expiration === 'string' ? ` ${c.expiration.slice(5)}` : ''}`
			: null;
	const text =
		booked > 0
			? `paper trade booked for ${booked} user${booked === 1 ? '' : 's'}${entry !== null ? ` @ $${entry.toFixed(2)}` : ''}`
			: `no paper trade: ${typeof d.reason === 'string' && d.reason ? d.reason : 'not booked'}`;
	return { booked, entry, contract, text };
}

/** New York hour and minute of a moment, as minutes since midnight (null when unreadable). */
function etMinutes(iso: string | null | undefined): number | null {
	const t = iso ? new Date(iso) : null;
	if (!t || Number.isNaN(t.getTime())) return null;
	const parts = new Intl.DateTimeFormat('en-US', {
		timeZone: 'America/New_York',
		hour: '2-digit',
		minute: '2-digit',
		hourCycle: 'h23'
	}).formatToParts(t);
	const get = (k: string) => Number(parts.find((p) => p.type === k)?.value);
	const m = get('hour') * 60 + get('minute');
	return Number.isFinite(m) ? m : null;
}

/**
 * One plain line for an item that stopped, shown beside its steps: where it stopped and
 * why, then what a looser (trial) rule made of it — or why none could trade it. '' for an
 * item still being checked and for a signal (its own labels say it).
 */
export function itemLine(it: Pick<FlowItem, 'steps' | 'outcome' | 'heard_at' | 'direction'>): string {
	if (it.outcome === 'pending' || it.outcome === 'would_trade') return '';
	const steps = it.steps ?? [];
	const stop = STEP_ORDER.filter((n) => n !== 'paper' && n !== 'test' && n !== 'trial' && n !== 'move_signal')
		.map((n) => steps.find((s) => s.name === n))
		.find((s) => s && s.ok === false);
	if (!stop) return '';
	const first = plainStep(stop.name, stop);
	if (it.direction !== 'up' && it.direction !== 'down') return first;
	const trial = itemTrial(it);
	// when its check ended, not when it was heard: one heard at 09:28 is checked past the open
	const ended = [...steps].reverse().find((s) => s.at)?.at ?? it.heard_at;
	const m = etMinutes(ended);
	let then: string;
	const ts = steps.find((s) => s.name === 'trial');
	if (trial && ts) then = `Looser rule: ${plainStep('trial', ts).replace(/^./, (c) => c.toLowerCase())}`;
	else if (m !== null && m < 9 * 60 + 30) then = 'Before the open: nothing can be traded.';
	else if (m !== null && m >= 16 * 60) then = 'After the close: nothing can be traded.';
	else then = 'No looser rule applied.';
	return `${first} ${then}`;
}
