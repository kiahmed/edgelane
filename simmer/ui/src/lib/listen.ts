// Path A2 listeners — the admin flow page (backend app/path_a/listen, spec §18).
// Stage 1 is listen only: this page shows what was heard and how each item went
// through the steps; nothing here trades.
import { getJSON, postJSON } from './api';

export const STEP_ORDER = ['filter', 'judge', 'verdict', 'stock', 'options', 'decision'] as const;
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
	state: string; // off | starting | up | down | no_key | no_credit | fallback | capped | closed
	detail?: string;
	last_item_at?: string | null;
	items_today?: number;
	errors?: number;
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
}

export interface StoryLine {
	at?: string;
	platform?: string;
	gist?: string;
	direction?: 'up' | 'down' | 'none';
	materiality?: number;
	live?: boolean;
}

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
	errors?: Record<string, number>;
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
}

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
}) => postJSON<{ ok: boolean }>('/simmer/path-a/listen/sources', row);
export const setListenSourceEnabled = (row: {
	ticker: string;
	platform: string;
	handle: string;
	enabled: boolean;
}) => postJSON<{ ok: boolean }>('/simmer/path-a/listen/sources/enable', row);

export const setListenExcluded = (row: { ticker: string; excluded: boolean }) =>
	postJSON<{ ok: boolean; exclude: string[] }>('/simmer/path-a/listen/exclude', row);

/** The banner shown while the listening window is closed (null while open). */
export function windowBanner(w: ListenWindow | undefined | null): string | null {
	if (!w || w.open) return null;
	return `Listening ${w.label} (window ${w.start}–${w.end} ET, trading days). Nothing is heard, polled or sent to an LLM until then.`;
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

/** What a pill means, for its tooltip (owner review 2026-12-22). */
export function pillHelp(name: string, h: ListenerHealth | undefined): string {
	const state = h?.state ?? 'unknown';
	const meaning: Record<string, string> = {
		up: 'connected and working',
		starting: 'connecting',
		down: 'not working right now',
		off: 'switched off',
		no_key: 'no API key configured',
		no_credit: 'the account has no credit',
		cap: "today's spend cap reached",
		fallback: 'answering through the backup (billed Gemini)',
		capped: "today's LLM spend cap reached — free models only",
		closed: 'closed — outside the listening window'
	};
	const what =
		name === 'llm'
			? `the number is LLM calls today`
			: `the number is items heard today for watched tickers`;
	const via = name === 'benzinga' ? "via Alpaca's free stream" : '';
	const head = `${LISTENER_LABEL[name] ?? name}: ${meaning[state] ?? state}`;
	return [head, via, what, h?.detail ?? '']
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
			return 'bad';
		case 'closed':
		default:
			return 'idle';
	}
}

/** A step box's colour: passed / stopped here / neutral (ran, neither way — e.g. options
 *  closed or not confirming) / not reached. */
export function stepTone(step: FlowStep | undefined): 'pass' | 'fail' | 'neutral' | 'skip' {
	if (!step) return 'skip';
	if (step.ok === null || step.ok === undefined) return 'neutral';
	return step.ok ? 'pass' : 'fail';
}

/** Steps in display order, with gaps for steps the item never reached. */
export function orderedSteps(item: Pick<FlowItem, 'steps'>): { name: StepName; step?: FlowStep }[] {
	const by = new Map((item.steps ?? []).map((s) => [s.name, s]));
	return STEP_ORDER.map((name) => ({ name, step: by.get(name) }));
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
	would_trade: 'would trade',
	routed: 'routed',
	error: 'error'
};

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
	return platform === 'options' ? 'options flow' : platform;
}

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
