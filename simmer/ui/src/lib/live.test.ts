import { describe, expect, it } from 'vitest';
import { grouped, trading, type LiveOption, type LiveState } from './live';

const opt = (key: string, group: LiveOption['group']): LiveOption => ({
	key,
	group,
	target: 'tradier',
	label: key,
	detail: '',
	can_trade: true
});

const state = (over: Partial<LiveState> = {}): LiveState => ({
	admin: false,
	live_orders_on: true,
	rq_only: true,
	snaptrade: { configured: true, linked: true },
	options: [],
	selected: {
		key: 'bc:1',
		target: 'tradier',
		label: 'Tradier',
		test_status: 'ok',
		test_detail: '',
		tested_at: null
	},
	orders: [],
	...over
});

describe('live accounts', () => {
	it('groups house first and drops empty groups', () => {
		const g = grouped([opt('st:1', 'linked'), opt('house', 'house')]);
		expect(g.map(([k, l]) => [k, l.map((o) => o.key)])).toEqual([
			['house', ['house']],
			['linked', ['st:1']]
		]);
	});

	it('trades only with a green test and the server switch on', () => {
		expect(trading(state())).toBe(true);
		expect(trading(state({ live_orders_on: false }))).toBe(false);
		expect(trading(state({ selected: null }))).toBe(false);
		expect(trading(state(), false)).toBe(false); // paper off: nothing to copy
		for (const s of ['untested', 'waiting', 'failed'] as const)
			expect(trading(state({ selected: { ...state().selected!, test_status: s } }))).toBe(false);
	});
});
