import { describe, expect, it } from 'vitest';
import {
	callsForStep,
	deskRead,
	LISTENER_LABEL,
	pillHelp,
	windowBanner,
	deskTickers,
	fmtLag,
	itemTier,
	leadSeconds,
	orderedSteps,
	platformLabel,
	stateTone,
	stepTone
} from './listen';

describe('listen helpers', () => {
	it('orders steps and leaves gaps for steps not reached', () => {
		const out = orderedSteps({
			steps: [
				{ name: 'judge', ok: false, reason: 'weak' },
				{ name: 'filter', ok: true, reason: 'fresh' }
			]
		});
		expect(out.map((s) => s.name)).toEqual([
			'filter',
			'judge',
			'verdict',
			'stock',
			'options',
			'decision'
		]);
		expect(stepTone(out[0].step)).toBe('pass');
		expect(stepTone(out[1].step)).toBe('fail');
		expect(stepTone(out[2].step)).toBe('skip');
		// one read per item: an item with no judge step shows no judge box
		const one = orderedSteps({
			steps: [
				{ name: 'filter', ok: true, reason: 'fresh' },
				{ name: 'verdict', ok: false, reason: 'weak' }
			]
		});
		expect(one.map((s) => s.name)).toEqual(['filter', 'verdict', 'stock', 'options', 'decision']);
	});

	it('computes heard-after-published lag', () => {
		expect(
			leadSeconds({ heard_at: '2026-12-22T15:01:30Z', published_at: '2026-12-22T15:00:00Z' })
		).toBe(90);
		expect(leadSeconds({ heard_at: '2026-12-22T15:01:30Z', published_at: null })).toBeNull();
		expect(fmtLag(42)).toBe('42s');
		expect(fmtLag(185)).toBe('3m 05s');
		expect(fmtLag(3720)).toBe('1h 02m');
		expect(fmtLag(-5)).toBe('−5s');
		expect(fmtLag(null)).toBe('—');
	});

	it('maps listener states to tones', () => {
		expect(stateTone('up')).toBe('good');
		expect(stateTone('no_credit')).toBe('warn');
		expect(stateTone('down')).toBe('bad');
		expect(stateTone('off')).toBe('idle');
		expect(stateTone(undefined)).toBe('idle');
	});
});

describe('market desk helpers', () => {
	const judge = {
		name: 'judge',
		ok: true,
		reason: '',
		data: {
			gist: 'Tariff on chips',
			materiality: 0.85,
			market_wide: false,
			sectors: [{ name: 'semiconductors', direction: 'down' }],
			tickers: [{ ticker: 'NVDA', direction: 'down', confidence: 0.8 }]
		}
	};
	it('reads routed tickers from the decision step, else the judge', () => {
		const dec = {
			name: 'decision',
			ok: true,
			reason: '',
			data: { tickers: [{ ticker: 'NVDA', routed: true, on_demand: true }], publish: { sent: true } }
		};
		expect(deskTickers({ steps: [judge, dec] })).toEqual([{ ticker: 'NVDA', routed: true, on_demand: true }]);
		expect(deskTickers({ steps: [judge] })[0].ticker).toBe('NVDA');
		expect(deskTickers({ steps: [] })).toEqual([]);
		expect(deskRead({ steps: [judge, dec] })).toEqual({
			gist: 'Tariff on chips',
			materiality: 0.85,
			marketWide: false,
			sectors: ['semiconductors'],
			published: true
		});
	});
	it('copes with a missing judge', () => {
		expect(deskRead({ steps: [] })).toEqual({ gist: '', materiality: null, marketWide: false, sectors: [], published: false });
	});
});

describe('confirm tiers and the options ear', () => {
	it('reads the decision tier and confirm time', () => {
		const steps = [
			{ name: 'options', ok: null, reason: 'options market closed', at: '' },
			{ name: 'decision', ok: true, reason: 'would trade', at: '', data: { tier: 'stock_only', confirm_s: 42.4 } }
		];
		expect(itemTier({ steps } as never)).toEqual({ tier: 'stock_only', label: 'stock only', confirmS: 42.4 });
		expect(itemTier({ steps: [] } as never)).toBeNull();
		expect(stepTone(steps[0] as never)).toBe('neutral');
		expect(platformLabel('options')).toBe('options flow');
		expect(platformLabel('x')).toBe('x');
	});

	it('keeps the Benzinga name and explains each pill', () => {
		expect(LISTENER_LABEL.benzinga).toBe('Benzinga');
		const t = pillHelp('benzinga', { state: 'up', items_today: 2 });
		expect(t).toContain("via Alpaca's free stream");
		expect(t).toContain('connected and working');
		expect(t).toContain('items heard today');
		const l = pillHelp('llm', { state: 'fallback', detail: '$1.92 / $5.00 today' });
		expect(l).toContain('backup');
		expect(l).toContain('LLM calls today');
		expect(l).toContain('$1.92 / $5.00');
		expect(stateTone('fallback')).toBe('warn');
		expect(stateTone('capped')).toBe('warn');
	});

	it('shows a banner only while the listening window is closed', () => {
		expect(windowBanner(undefined)).toBeNull();
		expect(windowBanner({ open: true, start: '07:00', end: '16:00', label: 'open' })).toBeNull();
		const b = windowBanner({
			open: false,
			start: '07:00',
			end: '16:00',
			label: 'closed until Wed Dec 23 07:00 ET'
		});
		expect(b).toContain('closed until Wed Dec 23 07:00 ET');
		expect(b).toContain('07:00–16:00 ET');
		expect(stateTone('closed')).toBe('idle');
		expect(pillHelp('x', { state: 'closed', detail: 'closed until Wed Dec 23 07:00 ET' })).toContain(
			'outside the listening window'
		);
	});

	it('picks the LLM calls that belong to a step', () => {
		const calls = [
			{ stage: 'listen_judge_escalated', prompt: 'p1', response: 'r1' },
			{ stage: 'listen_verdict', prompt: 'p2', response: 'r2' }
		];
		expect(callsForStep(calls, 'judge').map((c) => c.prompt)).toEqual(['p1']);
		expect(callsForStep(calls, 'verdict').map((c) => c.prompt)).toEqual(['p2']);
		expect(callsForStep(calls, 'stock')).toEqual([]);
		expect(callsForStep([{ stage: 'listen_desk' }], 'verdict')).toHaveLength(1);
	});
});

import { itemTest, testLine } from './listen';

describe('the test ledger (volume moves with no news)', () => {
	it('shows the test step only on an item that has one', () => {
		const plain = orderedSteps({ steps: [{ name: 'filter', ok: true, reason: 'fresh' }] });
		expect(plain.map((s) => s.name)).not.toContain('test');
		const withTest = orderedSteps({
			steps: [
				{ name: 'decision', ok: false, reason: 'not confirmed: no public reason found for the move' },
				{ name: 'test', ok: true, reason: 'test trade booked @ $2.50', data: { booked: 1, entry: 2.5 } }
			]
		});
		expect(withTest.map((s) => s.name).slice(-2)).toEqual(['decision', 'test']);
		expect(withTest.map((s) => s.name)).not.toContain('paper');
	});

	it('words an item test trade', () => {
		expect(itemTest({ steps: [] })).toBeNull();
		expect(
			itemTest({ steps: [{ name: 'test', ok: true, reason: '', data: { booked: 1, entry: 2.5 } }] })
		).toEqual({ booked: true, text: 'test trade @ $2.50' });
		expect(
			itemTest({ steps: [{ name: 'test', ok: false, reason: '', data: { booked: 0, reason: 'spread 22% > 15%' } }] })
		).toEqual({ booked: false, text: 'no test trade: spread 22% > 15%' });
	});

	it('words the header line', () => {
		expect(testLine(null)).toBe('');
		expect(testLine({ state: 'off' })).toBe('Test trades off.');
		expect(testLine({ state: 'on', totals: null })).toContain('no results read yet');
		expect(
			testLine({
				state: 'on',
				totals: { trades: 4, open: 1, closed: 3, wins: 1, net_usd: -44.5, avg_pct: -7.5 }
			})
		).toBe(
			'Test trades (volume moves with no news): 4 booked, 3 closed, 1 won, net −$44.50, average -7.5%; 1 open now.'
		);
	});
});
