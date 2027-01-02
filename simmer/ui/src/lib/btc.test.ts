import { describe, expect, it } from 'vitest';
import { btcCase, btcEvidence, btcFaults, btcOutcome, btcSide, btcState, btcSteps, btcSwitch, btcTally, type BtcBlock, btcAlert } from './btc';
import { windowBanner } from './listen';

const block = (o: Partial<BtcBlock> = {}): BtcBlock => ({
	ticker: 'BTC-USD', round_the_clock: true, window_open: false, listening: true,
	price: { state: 'up', detail: '', price: 95000 }, places: [], ...o
});
const step = (name: string, ok: boolean | null, reason = '', data = {}) => ({ name, ok, reason, data });

describe('Bitcoin on the Listeners page', () => {
	it('stop is about the night only; market hours never stop', () => {
		expect(btcSwitch(block())).toMatchObject({ label: 'stop listening', next: false });
		expect(btcSwitch(block({ round_the_clock: false }))).toMatchObject({ label: 'listen 24/7', next: true });
		expect(btcSwitch(block()).title).toContain('During market hours it is always listened to');
		expect(btcState(block({ round_the_clock: false }))).toBe('Listening during market hours only.');
		expect(btcState(block({ round_the_clock: false, listening: false }))).toBe('Not listening until market hours.');
	});
	it('says BUY or SELL only for a signal', () => {
		const buy = { outcome: 'would_trade', steps: [step('decision', true, '', { signal: 'buy' })] };
		expect(btcSide(buy)).toBe('buy');
		expect(btcOutcome(buy).label).toBe('BUY');
		expect(btcSide({ ...buy, outcome: 'repeat' })).toBeNull();
		expect(btcOutcome({ outcome: 'unconfirmed', steps: [step('stock', false)] }).label).toBe('price did not follow');
		expect(btcOutcome({ outcome: 'unconfirmed', steps: [step('decision', false, 'session ended — x')] }).label).toBe('listening stopped first');
	});
	it('shows its own steps, with no options step', () => {
		const s = btcSteps({ outcome: 'pending', steps: [step('filter', true), step('verdict', true)] });
		expect(s.map((x) => [x.label, x.tone])).toEqual([['picked', 'pass'], ['verdict', 'pass'], ['case', 'wait'], ['price & volume', 'skip'], ['decision', 'skip']]);
	});
	it('names what is not working, and only while it should be', () => {
		const bad = block({ price: { state: 'down', detail: 'No live price.', price: null }, places: [{ key: 'delving', name: 'Delving Bitcoin', fault: 'It answered HTTP 503.' }] });
		expect(btcFaults(bad)).toEqual(['No live price.', 'Delving Bitcoin: It answered HTTP 503.']);
		expect(btcFaults({ ...bad, listening: false })).toEqual([]);
		expect(btcFaults(block())).toEqual([]);
		expect(btcFaults(block({ price: { state: 'up', detail: '', price: 1, problem: 'No normal volume.' } }))).toEqual(['No normal volume.']);
	});
	it('says why a noted item gave no signal', () => {
		const noted = (...steps: ReturnType<typeof step>[]) => btcOutcome({ outcome: 'noted', steps }).label;
		expect(noted(step('decision', false, 'no signal: old news, published 2 h before'))).toBe('old news');
		expect(noted(step('case', false), step('decision', false, 'no signal: the case is not strong enough'))).toBe('case too weak');
		expect(noted(step('decision', false, 'kept as a clue: a case was built'))).toBe('a clue');
	});
	it('a case and the test trades never claim more than they know', () => {
		const c = { direction: 'down' as const, conviction: 0.72, thesis: '', voices: [], against: [], limits: [], evidence: [], at: '', passed: true };
		expect(btcCase(c, 0.7)).toBe('down · 72% sure (70% needed)');
		expect(btcCase({ ...c, direction: 'none' })).toBe('no clear direction');
		const k = { read: true, n: 2, wins: 1, enough: 30, avg_pct: 0.5, open: null };
		expect(btcTally(k)).toBe('2 closed, 1 won, +0.50% on average after costs · fewer than 30: too few to judge');
		expect(btcTally({ ...k, n: 0 })).toBe('none closed yet');
		expect(btcTally({ ...k, n: 0, read: false })).toBe('not read yet');
		const e = { what: 'funds buy', url: 'u', publisher: 'P', direction: 'up', verified: true };
		expect(btcEvidence(e, c)).toBe('against: funds buy (P)');
		expect(btcEvidence({ ...e, direction: 'down', verified: false }, c)).toBe('funds buy (P, date not checked: not counted)');
	});
	it('names a broken X stream, a waiting case and unsaved trades', () => {
		const q = { waiting: 1, left: 0, daily: 12 };
		expect(btcFaults(block({
			fed_by: [{ key: 'x', name: 'X accounts', state: 'no_credit', fault: 'add credits' }],
			posts: { ...q, why: '' }, cases: { ...q, why: 'used up' },
			book: { read: true, n: 0, wins: 0, enough: 30, avg_pct: null, open: null, fault: 'Not saved.' }
		}))).toEqual(['X accounts: add credits', 'A case is waiting to be built: used up.', 'Not saved.']);
	});
	it('the closed banner does not claim Bitcoin sleeps', () => {
		const w = { open: false, start: '07:00', end: '16:00', label: 'closed until Mon' };
		expect(windowBanner(w, true)).toContain('Bitcoin');
		expect(windowBanner(w, false)).not.toContain('Bitcoin');
	});
});

describe('a Bitcoin alert in the feed', () => {
	it('says buy, sell or warning, in its own words', () => {
		expect(btcAlert({ payload: { kind: 'signal', side: 'sell', title: 'Bitcoin SELL at $46,000' } })).toEqual({ pill: 'sell', tone: 'badge-broken', text: 'Bitcoin SELL at $46,000' });
		expect(btcAlert({ payload: { kind: 'signal', side: 'buy' } }).pill).toBe('buy');
		expect(btcAlert({ payload: { kind: 'warning', title: 'moved' } }).pill).toBe('warning');
		expect(btcAlert({ payload: null }).text).toBe('Bitcoin');
	});
});
