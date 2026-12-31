import { describe, expect, it } from 'vitest';
import { btcFaults, btcOutcome, btcSide, btcState, btcSteps, btcSwitch, type BtcBlock } from './btc';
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
		expect(s.map((x) => [x.label, x.tone])).toEqual([['picked', 'pass'], ['verdict', 'pass'], ['price & volume', 'wait'], ['decision', 'skip']]);
	});
	it('names what is not working, and only while it should be', () => {
		const bad = block({ price: { state: 'down', detail: 'No live price.', price: null }, places: [{ key: 'delving', name: 'Delving Bitcoin', fault: 'It answered HTTP 503.' }] });
		expect(btcFaults(bad)).toEqual(['No live price.', 'Delving Bitcoin: It answered HTTP 503.']);
		expect(btcFaults({ ...bad, listening: false })).toEqual([]);
		expect(btcFaults(block())).toEqual([]);
		expect(btcFaults(block({ price: { state: 'up', detail: '', price: 1, problem: 'No normal volume.' } }))).toEqual(['No normal volume.']);
	});
	it('the closed banner does not claim Bitcoin sleeps', () => {
		const w = { open: false, start: '07:00', end: '16:00', label: 'closed until Mon' };
		expect(windowBanner(w, true)).toContain('Bitcoin');
		expect(windowBanner(w, false)).not.toContain('Bitcoin');
	});
});
