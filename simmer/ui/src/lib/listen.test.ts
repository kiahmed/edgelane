import { describe, expect, it } from 'vitest';
import {
	deskRead,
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
});
