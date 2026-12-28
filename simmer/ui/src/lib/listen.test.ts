import { describe, expect, it } from 'vitest';
import {
	callsForStep,
	deskRead,
	LISTENER_LABEL,
	pillHelp,
	windowBanner,
	OUTCOME_LABEL,
	REPO_ADDED,
	handlePlaceholder as hp,
	removeConfirm as rc,
	repoDocs,
	repoFault,
	repoNoteFor,
	repoScanNote,
	repoStatus,
	signed,
	sourceName as sn,
	type FlowItem as FI,
	type RepoWatch,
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


import { itemTrial, trialLine, trialPart, orderedSteps as orderedForTrial } from './listen';

describe('trial rules (test ledger only)', () => {
	it('shows which rule looked at an item, and the trade or why not', () => {
		expect(itemTrial({ steps: [] })).toBeNull();
		const booked = itemTrial({
			steps: [{ name: 'trial', ok: true, reason: 'trial trade booked @ $2.50 (test ledger only, not a signal)', data: { label: 'own_story', booked: 1, entry: 2.5, headline_age_min: 93.2 } }]
		});
		expect(booked?.booked).toBe(true);
		expect(booked?.text).toBe('trial (own earlier headline) @ $2.50 · headline 93 min earlier');
		expect(booked?.help).toContain('not a signal');
		const late = itemTrial({ steps: [{ name: 'trial', ok: true, reason: '', data: { label: 'window', booked: 1, entry: 1.2, pass_s: 840 } }] });
		expect(late?.text).toBe('trial (longer window) @ $1.20 · 14 min after heard');
		const none = itemTrial({
			steps: [{ name: 'trial', ok: null, reason: 'no trial trade: the stock did not confirm in 30 min either', data: { label: 'window', booked: 0 } }]
		});
		expect(none?.booked).toBe(false);
		expect(none?.text).toBe('trial (longer window): no trade — the stock did not confirm in 30 min either');
	});

	it('a trial box appears only on an item a trial looked at, and is never a failure', () => {
		const plain = orderedForTrial({ steps: [{ name: 'filter', ok: true, reason: '' }], outcome: 'weak' });
		expect(plain.some((x) => x.name === 'trial')).toBe(false);
		const tried = orderedForTrial({
			steps: [
				{ name: 'filter', ok: false, reason: 'move already explained' },
				{ name: 'trial', ok: null, reason: 'no trial trade: the move did not qualify' }
			],
			outcome: 'repeat'
		});
		expect(tried.find((x) => x.name === 'trial')?.tone).toBe('neutral');
	});

	it('the rules line names each rule, its setting and its own totals', () => {
		expect(trialLine(null)).toBe('');
		expect(trialLine({ state: 'off', labels: {} })).toBe('Trial rules off.');
		const totals = { trades: 3, open: 1, closed: 2, wins: 1, net_usd: -12.5, avg_pct: -4.1 };
		expect(trialPart('window', { state: 'on', rule: '30 min (live 5)', totals })).toBe(
			'longer window 30 min (live 5): 3 booked, 2 closed, 1 won, net −$12.50'
		);
		expect(trialPart('options', { state: 'off' })).toBe('options not required off');
		const line = trialLine({
			state: 'on',
			labels: { window: { state: 'on', rule: '30 min (live 5)', totals: null }, own_story: { state: 'on', rule: 'on', totals }, options: { state: 'off' } }
		});
		expect(line).toBe(
			'Trial rules (test ledger only): longer window 30 min (live 5): none yet · own earlier headline: 3 booked, 2 closed, 1 won, net −$12.50 · options not required off.'
		);
	});
});

describe('trial alerts on the dashboard', () => {
	it('names the rule and the contract, never a score', async () => {
		const { isTrialAlert, trialAlertText, trialAlertHref } = await import('./listen');
		const a = { state: 'trial', symbol: 'nvda', payload: { label: 'window', direction: 'up', side: 'call', strike: 135, entry: 2.5 } };
		expect(isTrialAlert(a)).toBe(true);
		expect(isTrialAlert({ state: 'ready' })).toBe(false);
		expect(trialAlertText(a)).toBe('longer window · long call 135 @ $2.50');
		expect(trialAlertText({ state: 'trial', symbol: 'X', payload: { label: 'options', direction: 'down' } })).toBe('options not required · long put');
		expect(trialAlertText({ state: 'trial', symbol: 'X', payload: null })).toBe('trial rule · long call');
		expect(trialAlertHref(a, '/listen')).toBe('/listen?ticker=NVDA');
	});
	it('opens the linked ticker only when it is listed', async () => {
		const { tickerFromUrl } = await import('./listen');
		expect(tickerFromUrl('?ticker=nvda', ['TSLA', 'NVDA'])).toBe('NVDA');
		expect(tickerFromUrl('?ticker=ZZZZ', ['TSLA', 'NVDA'])).toBeNull();
		expect(tickerFromUrl('', ['TSLA'])).toBeNull();
	});
	it('says so when the alerts are not working, and nothing when they are off on purpose', async () => {
		const { trialAlertFault } = await import('./listen');
		const base = { state: 'on' as const, labels: {} };
		expect(trialAlertFault({ ...base, alerts: { state: 'on' } })).toBe('');
		expect(trialAlertFault({ ...base, alerts: { state: 'off' } })).toBe('');
		expect(trialAlertFault({ ...base, alerts: { state: 'no admin user set' } })).toBe('Trial alerts are not sent: no admin user is set.');
		expect(trialAlertFault({ ...base, alerts: { state: 'failing', last_error: 'the alert could not be written' } })).toBe('Trial alerts are failing: the alert could not be written.');
		expect(trialAlertFault({ state: 'off', labels: {}, alerts: { state: 'failing' } })).toBe('');
		expect(trialAlertFault(null)).toBe('');
	});
});


describe('repo watch (record only)', () => {
	const step = (name: string, ok: boolean | null, reason: string, data: Record<string, unknown> = {}) =>
		({ name, ok, reason, at: '2026-12-27T20:00:00+00:00', data }) as FI['steps'][number];
	const verdict = (over: Record<string, unknown> = {}, ok: boolean | null = true) =>
		step('verdict', ok, 'It shows a sound path to a quantum-safe Bitcoin.', {
			document: 'notes/000011-bitcoin-upgrade/README.md',
			url: 'https://github.com/anthropics/crypto-notes/blob/main/notes/000011-bitcoin-upgrade/README.md',
			what: 'A review of a Bitcoin upgrade',
			asset: 'bitcoin',
			stance: 'bullish',
			sentiment: 0.45,
			materiality: 0.25,
			confidence: 0.75,
			is_new: true,
			horizon: 'weeks',
			evidence: 'forging is nearly as hard as brute force',
			evidence_found: true,
			flips_if: 'a flaw is found',
			tickers: [
				{ ticker: 'IBIT', direction: 'up', confidence: 0.75, why: 'direct exposure' },
				{ ticker: 'MSTR', direction: 'up', confidence: 0.7, why: 'a large holder' },
				{ ticker: 'JUNK', direction: 'sideways' },
				'junk'
			],
			...over
		});
	const item = (steps: FI['steps'], outcome = 'noted') =>
		({ id: 'i1', ticker: '*', platform: 'github', headline: 'h', heard_at: '2026-12-27T20:00:00+00:00', outcome, steps }) as FI;

	it('reads each document verdict from the saved steps', () => {
		const it = item([step('filter', true, 'names bitcoin'), verdict(), step('decision', null, 'Recorded only')]);
		const [d] = repoDocs(it);
		expect(d.passed).toBe(true);
		expect([d.stance, d.asset, d.sentiment, d.materiality, d.horizon]).toEqual(['bullish', 'bitcoin', 0.45, 0.25, 'weeks']);
		expect(d.tickers.map((t) => t.ticker)).toEqual(['IBIT', 'MSTR']); // junk rows dropped
		expect(d.evidenceFound).toBe(true);
		expect(repoScanNote(it)).toBe('');
		expect(repoDocs(item([]))).toEqual([]);
		// a made-up stance word is not shown as one
		expect(repoDocs(item([verdict({ stance: 'moon', tickers: 'x' })]))[0]).toMatchObject({ stance: '', tickers: [] });
	});

	it('says why an item has no verdict', () => {
		expect(repoScanNote(item([step('filter', false, 'a code sample')], 'dropped'))).toBe('a code sample');
		expect(repoScanNote(item([step('filter', true, 'names bitcoin'), step('verdict', null, 'free tier busy', {})], 'error'))).toBe('free tier busy');
	});

	it('finds what a recorded item says about one ticker, from a passing verdict only', () => {
		const it = item([verdict({ tickers: [{ ticker: 'COIN', direction: 'down' }] }, false), verdict()]);
		expect(repoNoteFor(it, 'MSTR')?.hit).toMatchObject({ direction: 'up', why: 'a large holder' });
		expect(repoNoteFor(it, 'COIN')).toBeNull(); // named only by a verdict that did not pass
		expect(repoNoteFor(it, 'NVDA')).toBeNull();
	});

	it('signs a sentiment', () => {
		expect([signed(0.45), signed(-0.3), signed(0), signed(null)]).toEqual(['+0.45', '−0.30', '0.00', '—']);
	});

	const base: RepoWatch = {
		state: 'on',
		check_s: 1800,
		checked_at: '2026-12-27T19:50:00+00:00',
		next_at: '2026-12-27T20:20:00+00:00',
		new_today: 2,
		read_today: 2,
		noted_today: 1,
		waiting: 0,
		calls_left: 36,
		calls_daily: 40,
		faults: []
	};
	const now = new Date('2026-12-27T20:00:00+00:00');

	it('states what the watch is doing', () => {
		expect(repoStatus(base, now)).toBe(
			'Checked every 30 min, round the clock · last 10 min ago · next in 20 min · today: 2 new, 2 read, 1 recorded · AI reads left today 36/40.'
		);
		expect(repoStatus({ ...base, checked_at: null, next_at: null, waiting: 3 }, now)).toContain('first check not done yet');
		expect(repoStatus({ ...base, waiting: 3 }, now)).toContain('3 waiting to be read');
		expect(repoStatus({ state: 'off' }, now)).toContain('Switched off');
		expect(repoStatus({ state: 'no sources' }, now)).toContain('No organisation is switched on');
	});

	it('shows a watch that is on but not reading as a fault, with its reason', () => {
		expect(repoFault(base)).toBeNull();
		expect(repoFault({ state: 'off' })).toBeNull(); // off on purpose is not a fault
		expect(repoFault({ ...base, state: 'failing', memory_error: 'What was seen before could not be read.' })).toBe(
			'What was seen before could not be read.'
		);
		expect(repoFault({ ...base, state: 'failing', faults: [{ org: 'a', text: 'GitHub could not be reached.' }] })).toBe(
			'No organisation could be checked: GitHub could not be reached.'
		);
		expect(repoFault({ ...base, waiting: 2, waiting_why: "today's AI reads for the repo watch are used up" })).toBe(
			"2 waiting to be read: today's AI reads for the repo watch are used up."
		);
		expect(repoFault({ ...base, waiting: 2 })).toBeNull(); // waiting its turn: not a fault
		expect(repoFault({ ...base, waiting: 1, waiting_why: 'GitHub refused it.' })).toBe('1 waiting to be read: GitHub refused it.');
		expect(repoFault({ ...base, state: 'failing', stalled: 'No check has finished since Dec 27, 14:00 ET.' })).toBe(
			'No check has finished since Dec 27, 14:00 ET.'
		);
		expect(repoFault({ ...base, last_error: 'an item could not be saved' })).toBe('an item could not be saved');
		expect(repoFault({ state: 'unknown' })).toBe('Its state could not be read.');
	});

	it('names a GitHub organisation and its controls plainly', () => {
		const s = { platform: 'github', handle: 'anthropics', ticker: '*' };
		expect(sn(s)).toBe('github.com/anthropics');
		expect(rc(s)).toContain('from the repo watch');
		expect(rc(s)).not.toContain('*');
		expect(hp('github')).toContain('anthropics');
		expect(platformLabel('github')).toBe('GitHub');
		expect(OUTCOME_LABEL.noted).toBe('recorded');
		expect(REPO_ADDED).toContain('only remembers');
		expect(windowBanner({ open: false, start: '07:00', end: '16:00', label: 'closed' })).toContain('except by the repo watch');
	});
});

describe('the plain line beside an item\'s steps', () => {
	const st = (name: string, ok: boolean | null, reason = '', data: Record<string, unknown> = {}) => ({ name, ok, reason, data });
	type Line = Parameters<typeof import('./listen').itemLine>[0];
	const item = (steps: ReturnType<typeof st>[], over: Record<string, unknown> = {}) =>
		({
			steps,
			outcome: 'unconfirmed',
			heard_at: '2026-12-28T14:21:04+00:00', // 09:21 New York
			direction: 'down',
			...over
		}) as unknown as Line;
	it('says where a move stopped and that nothing trades before the open', async () => {
		const { itemLine } = await import('./listen');
		const faded = item([st('filter', true, 'fresh'), st('verdict', null, 'not searched'), st('stock', false, 'move -0.31% not ≥ 0.4% down (window 300 s)'), st('options', null, 'options market closed'), st('decision', false, 'not confirmed: stock did not confirm')]);
		expect(itemLine(faded)).toBe('Stopped at stock: move -0.31% not ≥ 0.4% down (window 300 s) · before the open: nothing can be traded, by any rule.');
		const held = item([st('filter', true), st('stock', true, 'volume 7.2×, move +0.61%'), st('decision', false, 'not confirmed: stock confirm too small without options backing')], { direction: 'up' });
		expect(itemLine(held)).toBe('Stopped at decision: stock confirm too small without options backing · before the open: nothing can be traded, by any rule.');
	});
	it('gives the looser rule\'s answer when one looked at it', async () => {
		const { itemLine } = await import('./listen');
		const steps = [st('filter', true), st('verdict', true), st('stock', false, 'no move'), st('decision', false, 'not confirmed: stock did not confirm')];
		const at = { heard_at: '2026-12-28T15:15:00+00:00' }; // 10:15 New York
		expect(itemLine(item([...steps, st('trial', null, 'no trial trade: the stock did not confirm in 30 min either', { label: 'window', booked: 0 })], at))).toBe(
			'Stopped at stock: no move · looser rule (longer window): no trade — the stock did not confirm in 30 min either.'
		);
		expect(itemLine(item([...steps, st('trial', true, 'trial trade', { label: 'window', booked: 1, entry: 2.5 })], at))).toBe('Stopped at stock: no move · trial trade taken (longer window).');
		expect(itemLine(item(steps, at))).toBe('Stopped at stock: no move · no looser rule applied to it.');
		expect(itemLine(item(steps, { heard_at: '2026-12-28T21:05:00+00:00' }))).toMatch(/after the close/);
		// heard at 09:28, its check ended at 09:33: the market was open by then
		const late = steps.map((s) => (s.name === 'decision' ? { ...s, at: '2026-12-28T14:33:00+00:00' } : s));
		expect(itemLine(item(late, { heard_at: '2026-12-28T14:28:00+00:00' }))).toBe('Stopped at stock: no move · no looser rule applied to it.');
		expect(itemLine(item(steps, { heard_at: '2026-12-28T14:28:00+00:00' }))).toMatch(/before the open/);
	});
	it('has no trade clause for an item with no direction, and no line for a signal or one still checking', async () => {
		const { itemLine } = await import('./listen');
		const weak = item([st('filter', true), st('verdict', false, 'no clear direction.')], { outcome: 'weak', direction: 'none' });
		expect(itemLine(weak)).toBe('Stopped at verdict: no clear direction.');
		expect(itemLine(item([st('filter', true), st('stock', false, 'x')], { outcome: 'pending' }))).toBe('');
		expect(itemLine(item([st('filter', true), st('decision', true)], { outcome: 'would_trade' }))).toBe('');
		expect(itemLine(item([st('filter', true)], { outcome: 'routed' }))).toBe('');
	});
});
