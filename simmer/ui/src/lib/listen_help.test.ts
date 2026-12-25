import { describe, expect, it } from 'vitest';
import {
	OUTCOME_HELP,
	OUTCOME_LABEL,
	STEP_HELP,
	STEP_LEGEND,
	STEP_ORDER,
	TIER_HELP,
	orderedSteps,
	outcomeKey,
	pillHelp,
	sourceHelp,
	stepTitle,
	tickerChipHelp,
	type FlowStep
} from './listen';

const step = (name: string, ok: boolean | null, reason = ''): FlowStep => ({ name, ok, reason });

describe('step legend + tooltips', () => {
	it('has one legend entry per colour, the same for every step', () => {
		expect(STEP_LEGEND.map((l) => l.tone)).toEqual(['pass', 'fail', 'neutral', 'wait', 'skip']);
		for (const name of STEP_ORDER) expect(STEP_HELP[name]).toBeTruthy();
	});

	it('maps ok → colour identically for every step', () => {
		for (const name of STEP_ORDER) {
			const tones = orderedSteps({ steps: [step(name, true)] }).find((s) => s.name === name)?.tone;
			expect(tones).toBe('pass');
			expect(orderedSteps({ steps: [step(name, false)] }).find((s) => s.name === name)?.tone).toBe('fail');
			expect(orderedSteps({ steps: [step(name, null)] }).find((s) => s.name === name)?.tone).toBe('neutral');
		}
	});

	it('marks the first missing step of a pending item as checking, the rest not reached', () => {
		const out = orderedSteps({
			outcome: 'pending',
			steps: [step('filter', true), step('judge', true), step('verdict', true)]
		});
		expect(out.map((s) => s.tone)).toEqual(['pass', 'pass', 'pass', 'wait', 'skip', 'skip']);
		// one read per item: no judge box unless the item has a judge step
		const done = orderedSteps({ outcome: 'dropped', steps: [step('filter', false)] });
		expect(done.map((s) => s.name)).toEqual(['filter', 'verdict', 'stock', 'options', 'decision']);
		expect(done.map((s) => s.tone)).toEqual(['fail', 'skip', 'skip', 'skip', 'skip']);
		const reading = orderedSteps({ outcome: 'pending', steps: [step('filter', true)] });
		expect(reading.map((s) => s.tone)).toEqual(['pass', 'wait', 'skip', 'skip', 'skip']);
	});

	it('builds "<Step>: <what> — <state> — <reason>", grey boxes included', () => {
		const t = stepTitle('stock', step('stock', false, 'move +0.31% not ≥ 0.4% down'), 'fail');
		expect(t.startsWith('Stock: ')).toBe(true);
		expect(t).toContain('failed — stopped here');
		expect(t).toContain('move +0.31%');
		expect(stepTitle('options', undefined, 'skip')).toMatch(/^Options: .+ — not reached$/);
	});
});

describe('outcome, tier, chip and source tooltips', () => {
	it('splits unconfirmed into cut off by the close / session ended', () => {
		const cut = { outcome: 'unconfirmed', steps: [{ ...step('decision', false), data: { cut_by_close: true } }] };
		expect(outcomeKey(cut)).toBe('cut_off');
		const ended = { outcome: 'unconfirmed', steps: [step('stock', null, 'session ended — not confirmed inside')] };
		expect(outcomeKey(ended)).toBe('session_ended');
		expect(outcomeKey({ outcome: 'unconfirmed', steps: [step('stock', false, 'too small')] })).toBe('unconfirmed');
		expect(outcomeKey({ outcome: 'weak', steps: [] })).toBe('weak');
		for (const k of ['dropped', 'weak', 'repeat', 'unconfirmed', 'would_trade', 'cut_off', 'session_ended'])
			expect(OUTCOME_HELP[k] && OUTCOME_LABEL[k]).toBeTruthy();
	});

	it('explains tiers, chips and sources in plain words', () => {
		expect(TIER_HELP.stock_only).toContain('stock only');
		expect(tickerChipHelp('XOM', { on_demand: true, counts: {} })).toContain('market desk for today');
		expect(tickerChipHelp('KLAC', { rq: true, counts: { would_trade: 1 } })).toContain('overnight (RQ)');
		expect(tickerChipHelp('NVDA', { company: 'NVIDIA', counts: {} })).toBe('NVDA — NVIDIA · on a watchlist');
		expect(sourceHelp({ platform: 'x', origin: 'manual', enabled: true })).toContain('added by hand');
		expect(sourceHelp({ platform: 'x', origin: 'auto', enabled: false })).toContain('off — not listened to');
	});

	it('says what each listener hears', () => {
		expect(pillHelp('options_flow', { state: 'up' })).toContain('unusual options buying');
		expect(pillHelp('tape', { state: 'closed' })).toContain('closed — outside the listening window');
	});
});
