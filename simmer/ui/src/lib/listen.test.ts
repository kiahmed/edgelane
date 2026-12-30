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
	stepTone,
	pendingLine,
	pendingLookupLine,
	shortDate,
	dueSoon,
	NOTE_GOES_TO,
	type PendingStory,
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
		// a key the provider refuses is a fault in red with its own words — never "no key"
		expect(stateTone('key_rejected')).toBe('bad');
		expect(stateTone('no_key')).toBe('warn');
		const rej = pillHelp('benzinga', { state: 'key_rejected', detail: 'Alpaca rejected the key (402 auth failed)' });
		expect(rej).toContain('the provider refused the API key or the app — see the reason');
		expect(rej).toContain('402 auth failed');
		expect(rej).not.toContain('no API key configured');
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
		// a closed trade whose result after fees was not saved is said, never quietly left out
		expect(
			testLine({
				state: 'on',
				totals: { trades: 4, open: 1, closed: 3, wins: 1, net_usd: -44.5, avg_pct: -7.5, unsaved: 1 }
			})
		).toContain('average -7.5% (1 closed without a saved result, not in the totals); 1 open now.');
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
		expect(booked?.help).toBe('Trial trade taken — a test, not a signal. Looser rule tried: own earlier headline. A test only, not a signal.');
		const late = itemTrial({ steps: [{ name: 'trial', ok: true, reason: '', data: { label: 'window', booked: 1, entry: 1.2, pass_s: 840 } }] });
		expect(late?.text).toBe('trial (longer window) @ $1.20 · 14 min after heard');
		const none = itemTrial({
			steps: [{ name: 'trial', ok: null, reason: 'no trial trade: the stock did not confirm in 30 min either', data: { label: 'window', booked: 0 } }]
		});
		expect(none?.booked).toBe(false);
		expect(none?.text).toBe('no trade');
		// a spike that passed for a moment and fell back is not a trial (owner, 2026-12-29)
		const faded = itemTrial({
			steps: [{ name: 'trial', ok: null, reason: 'no trial trade: the stock passed at 1 s, then the stock faded before the live check ended', data: { label: 'options', booked: 0, faded: true } }]
		});
		expect(faded?.text).toBe('faded · no trade');
		expect(faded?.text).not.toMatch(/trial/);
		const broke = itemTrial({ steps: [{ name: 'trial', ok: null, reason: 'KeyError: the trial check failed', data: { label: 'window', booked: 0, fault: 'KeyError' } }] });
		expect(broke?.text).toBe('test check failed');
		expect(none?.help).toBe('Still no price follow-through after 30 minutes. Looser rule tried: longer window. A test only, not a signal.');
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
		expect(trialPart('window', { state: 'on', rule: '30 min (live 5)', totals: { ...totals, unsaved: 2 } })).toBe(
			'longer window 30 min (live 5): 3 booked, 2 closed, 1 won, net −$12.50 (2 closed without a saved result, not in the totals)'
		);
		expect(trialPart('options', { state: 'off' })).toBe('options not required off');
		const line = trialLine({
			state: 'on',
			labels: { window: { state: 'on', rule: '30 min (live 5)', totals: null }, own_story: { state: 'on', rule: 'on', totals }, options: { state: 'off' } }
		});
		expect(line).toBe(
			'Trial rules (test ledger only): longer window 30 min (live 5): none yet · own earlier headline: 3 booked, 2 closed, 1 won, net −$12.50 · options not required off · weak reason off.'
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
	it('the first panel: a link wins, then the ticker opened last time, then the first', async () => {
		const { firstTicker } = await import('./listen');
		const list = ['ANT', 'MRNA', 'SPCX'];
		expect(firstTicker('', 'MRNA', list)).toBe('MRNA');
		expect(firstTicker('', ' mrna ', list)).toBe('MRNA');
		expect(firstTicker('?ticker=SPCX', 'MRNA', list)).toBe('SPCX'); // a dashboard alert's link
		expect(firstTicker('', 'COGT', list)).toBe('ANT'); // not listened to any more
		expect(firstTicker('', null, list)).toBe('ANT');
		expect(firstTicker('?ticker=ZZZZ', null, list)).toBe('ANT');
		expect(firstTicker('', 'MRNA', [])).toBeNull();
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
		expect(itemLine(faded)).toBe('Price fell 0.31%; needed 0.4% within 5 minutes. Before the open: nothing can be traded.');
		const held = item([st('filter', true), st('stock', true, 'volume 7.2×, move +0.61%'), st('decision', false, 'not confirmed: stock confirm too small without options backing')], { direction: 'up' });
		expect(itemLine(held)).toBe('No signal: a small move, and options did not back it. Before the open: nothing can be traded.');
	});
	it('gives the looser rule\'s answer when one looked at it', async () => {
		const { itemLine } = await import('./listen');
		const steps = [st('filter', true), st('verdict', true), st('stock', false, 'no move'), st('decision', false, 'not confirmed: stock did not confirm')];
		const at = { heard_at: '2026-12-28T15:15:00+00:00' }; // 10:15 New York
		expect(itemLine(item([...steps, st('trial', null, 'no trial trade: the stock did not confirm in 30 min either', { label: 'window', booked: 0 })], at))).toBe(
			'No move. Looser rule: still no price follow-through after 30 minutes.'
		);
		// the owner's DDOG row: "the stock passed at 60 s, then the stock faded before the live check ended"
		expect(itemLine(item([...steps, st('trial', null, 'no trial trade: the stock passed at 60 s, then the stock faded before the live check ended', { label: 'options', booked: 0 })], at))).toBe(
			'No move. Looser rule: price followed after 1 minute, then faded before the check ended.'
		);
		expect(itemLine(item([...steps, st('trial', true, 'trial trade', { label: 'window', booked: 1, entry: 2.5 })], at))).toBe('No move. Looser rule: trial trade taken — a test, not a signal.');
		expect(itemLine(item(steps, at))).toBe('No move. No looser rule applied.');
		expect(itemLine(item(steps, { heard_at: '2026-12-28T21:05:00+00:00' }))).toMatch(/After the close/);
		// heard at 09:28, its check ended at 09:33: the market was open by then
		const late = steps.map((s) => (s.name === 'decision' ? { ...s, at: '2026-12-28T14:33:00+00:00' } : s));
		expect(itemLine(item(late, { heard_at: '2026-12-28T14:28:00+00:00' }))).toBe('No move. No looser rule applied.');
		expect(itemLine(item(steps, { heard_at: '2026-12-28T14:28:00+00:00' }))).toMatch(/Before the open/);
	});
	it('has no trade clause for an item with no direction, and no line for a signal or one still checking', async () => {
		const { itemLine } = await import('./listen');
		const weak = item([st('filter', true), st('verdict', false, 'no clear direction.')], { outcome: 'weak', direction: 'none' });
		expect(itemLine(weak)).toBe('Not clearly good or bad news.');
		expect(itemLine(item([st('filter', true), st('stock', false, 'x')], { outcome: 'pending' }))).toBe('');
		expect(itemLine(item([st('filter', true), st('decision', true)], { outcome: 'would_trade' }))).toBe('');
		expect(itemLine(item([st('filter', true)], { outcome: 'routed' }))).toBe('');
	});
});

describe('one short plain sentence per step', () => {
	const st = (name: string, ok: boolean | null, reason = '', data: Record<string, unknown> = {}) => ({ name, ok, reason, data });
	it('turns every reason the engine has given into a few plain words', async () => {
		const { plainStep } = await import('./listen');
		const cases: [string, boolean | null, string, string][] = [
			['filter', true, 'fresh: 3.2 min old', 'Heard in time, 3 minutes after it came out.'],
			['filter', false, 'too short (3 chars)', 'Too short to mean anything.'],
			['filter', false, 'repeat of an earlier item today', 'Same story as an earlier one today.'],
			['filter', false, "move already explained by today's story: Oil jumps", "Today's news already explains this move."],
			['filter', false, 'stale: 22.0 min old > 15', 'Old news — it reached us too late.'],
			['filter', false, 'reply to a non-global account (@x)', 'A reply to someone else — not news.'],
			['verdict', true, 'down, sentiment -0.80, materiality 0.70', 'Read as bad news that matters.'],
			['verdict', true, 'up, sentiment +0.80, materiality 0.70', 'Read as good news that matters.'],
			['verdict', false, 'not relevant; not new; no clear direction; sentiment +0.00 weaker than ±0.6', 'Not about this company.'],
			['verdict', false, 'not new; sentiment +0.20 weaker than ±0.6', 'Already known — not new.'],
			['verdict', false, 'no clear direction; sentiment +0.00 weaker than ±0.6; materiality 0.30 < 0.6', 'Not clearly good or bad news.'],
			['verdict', false, 'materiality 0.30 < 0.6', 'Too minor to move the stock.'],
			['verdict', false, 'no reason found (searched 30 min back)', 'No news found behind the move.'],
			['verdict', null, 'not searched: the move did not qualify', 'Not searched: the price move was too small.'],
			['verdict', false, 'not searched: after the last time a trade can open today', 'Too late in the day to trade — not searched.'],
			['judge', false, 'free tier error: timeout', 'The AI read failed.'],
			['stock', true, 'volume 7.2×, move +0.61%', 'Price rose 0.61% on 7.2× the usual volume.'],
			['stock', true, 'volume 3.0×, move -0.80%', 'Price fell 0.8% on 3× the usual volume.'],
			['stock', false, 'move -0.31% not ≥ 0.4% down (window 300 s)', 'Price fell 0.31%; needed 0.4% within 5 minutes.'],
			['stock', false, 'move +0.24% not ≥ 0.4% up (window 300 s)', 'Price rose 0.24%; needed 0.4% within 5 minutes.'],
			// it went the other way: that must not read as if it should have passed
			['stock', false, 'move +0.92% not ≥ 0.4% down (window 300 s)', 'Price rose 0.92%; it needed to fall 0.4%.'],
			['stock', false, 'move -0.50% not ≥ 0.4% up', 'Price fell 0.5%; it needed to rise 0.4%.'],
			['stock', false, 'move +0.00% not ≥ 0.4% up (window 300 s)', 'Price did not move; it needed to rise 0.4%.'],
			// no data and broken checks are faults, never a market result
			['stock', false, 'no bars since the item', 'No price data to check.'],
			['stock', false, 'not enough bars before the item', 'No price data to check.'],
			['stock', false, 'prices could not be re-read', 'No price data to check.'],
			['stock', false, 'ReadTimeout: x', 'This check failed: ReadTimeout.'],
			['stock', true, 'move +0.92% (volume not judged: no regular baseline)', 'Price rose 0.92%; volume could not be judged.'],
			['options', false, 'ReadTimeout: x', 'This check failed: ReadTimeout.'],
			['options', false, 'options contradict: puts mid +12%', 'Options traders bet against the move.'],
			['options', null, 'neutral: no matching calls strikes in both snapshots', 'No options data to compare.'],
			['options', null, 'neutral: expiration changed (2026-12-28 → 2026-12-29)', 'No options data to compare.'],
			['options', null, 'no option baseline before the item — taken now (neutral)', 'No earlier options reading to compare with.'],
			['paper', false, 'booking failed (ReadTimeout)', 'This check failed: the trade could not be booked.'],
			['test', false, 'booking failed (ReadTimeout)', 'This check failed: the trade could not be booked.'],
			['judge', false, 'bad llm output', 'The AI read failed.'],
			['verdict', false, 'HTTPStatusError: 503', 'This check failed: HTTPStatusError.'],
			// a headline that says "error" or "timeout" is not a failed read
			['verdict', true, 'reason: Export control error forces recall', 'News was found behind the move.'],
			['judge', null, 'm=0.30 Fed official speaks on timeout', 'M=0.30 Fed official speaks on timeout.'],
			['judge', false, 'm=0.30 Fed official speaks on timeout', 'Too minor to move the market.'],
			['judge', true, 'm=0.80 market-wide Fed cuts rates by 50 bp, error in earlier report', 'Read as market news that matters.'],
			['judge', false, 'not market-moving: a chart of the day', 'Not market-moving news.'],
			['judge', false, 'repeat of an earlier post today: Fed cuts rates', 'Same story as an earlier one today.'],
			['judge', false, 'free tier busy', 'Not read: the free AI was busy.'],
			['verdict', false, 'no llm', 'Not read: no AI is set up.'],
			['verdict', false, 'cost cap', "Not read: today's AI budget is used up."],
			['filter', true, 'fresh: 0.0 min old (no publish time — heard time used)', 'Heard in time; its publish time is unknown.'],
			['decision', true, 'same move as an earlier would-trade (Nvidia export curbs) — not counted again', 'Same move as an earlier signal; not counted again.'],
			['stock', false, 'volume 1.2× < 2×; move -0.31% not ≥ 0.4% down (window 300 s)', 'Not enough trading volume behind the move.'],
			['options', null, 'options market closed — options open 09:33 ET', 'The options market was closed.'],
			['options', null, 'not read yet (stock not confirmed)', 'Not checked: the stock did not follow.'],
			['options', null, 'neutral: calls mid +2% < 5%', 'Options traders did not pick a side.'],
			['options', true, 'calls mid +12%, volume 900 vs 300', 'Options traders backed the move.'],
			['decision', false, 'not confirmed: stock did not confirm', 'No signal: the price did not follow through.'],
			['decision', false, 'not confirmed: stock confirm too small without options backing', 'No signal: a small move, and options did not back it.'],
			['decision', false, 'not confirmed: no public reason found for the move', 'No signal: no news behind the move.'],
			['decision', false, 'session ended — not confirmed inside the listening window', 'No signal: the trading day ended first.'],
			
			['trial', null, 'no trial trade: the stock passed at 60 s, then the stock faded before the live check ended', 'Price followed after 1 minute, then faded before the check ended.'],
			['trial', null, 'no trial trade: the stock passed at 1 s, then the stock faded before the live check ended', 'Price followed after 1 second, then faded before the check ended.'],
			['trial', null, 'no trial trade: the stock did not confirm in 30 min either', 'Still no price follow-through after 30 minutes.'],
			['trial', null, 'no trial trade: no reason found', 'No news found behind the move.'],
			['trial', null, "no trial trade: the stock confirmed late, too small without the options' backing", 'Followed late, but too small without options support.'],
			['trial', false, 'no trial trade: market closed', 'The market was closed.']
		];
		for (const [name, ok, reason, want] of cases) {
			const got = plainStep(name, st(name, ok, reason));
			if (reason.startsWith('m=') && ok === null) {
				expect(got, reason).toBe(want); // shown as it is: no sentence of ours
				continue;
			}
			expect(got, reason).toBe(want);
			expect(got.split(/\s+/).length, got).toBeLessThanOrEqual(11);
		}
	});
	it('shows a reason it does not know as it is, and says when a step was not reached', async () => {
		const { plainStep, stepTitle } = await import('./listen');
		expect(plainStep('decision', st('decision', false, 'some new reason'))).toBe('Some new reason.');
		expect(plainStep('trial', st('trial', null, 'no trial trade: something else'))).toBe('Something else.');
		// the weak-reason rule (a confirmed move whose news was rated too minor)
		expect(plainStep('trial', st('trial', null, 'no trial trade: the move faded during the search (the options now contradict the move)'))).toBe('The move faded while the news was looked up.');
		expect(plainStep('trial', st('trial', null, 'no trial trade: the reason found came without a rating'))).toBe('The news found came without a rating.');
		expect(plainStep('trial', st('trial', null, 'no trial trade: recorded only — the options did not back this move (this rule books stock and options confirmed)'))).toBe('Recorded only: options did not back the move.');
		expect(plainStep('trial', st('trial', null, 'no trial trade: no trade can open now'))).toBe('Too late in the day to trade.');
		// a trial that broke is a fault with its type, never a market result
		expect(plainStep('trial', st('trial', null, 'RuntimeError: the trial check failed'))).toBe('This check failed: RuntimeError.');
		expect(plainStep('options', undefined)).toBe('Not reached.');
		expect(stepTitle('stock', st('stock', false, 'move -0.31% not ≥ 0.4% down (window 300 s)'), 'fail')).toBe('Stock: Price fell 0.31%; needed 0.4% within 5 minutes.');
		// with no matching reason there is no sentence of ours: a pass or a failure is never invented
		expect(plainStep('stock', st('stock', false, 'something new'))).toBe('Something new.');
		expect(plainStep('options', st('options', false, 'something new'))).toBe('Something new.');
		expect(plainStep('options', st('options', true, ''))).toBe('Passed.');
		expect(plainStep('paper', st('paper', false, 'no users watching'))).toBe('No users watching.');
		expect(plainStep('decision', st('decision', true, 'would trade: strong', { tier: 'strong' }))).toBe('Signal: the market confirmed the news.');
		expect(stepTitle('options', undefined, 'skip')).toBe('Options: not reached.');
		expect(stepTitle('verdict', undefined, 'wait')).toBe('Verdict: checking now.');
	});
});

describe("what is pending for a ticker (the note box and the lookup)", () => {
	const story = (o: Partial<PendingStory>): PendingStory => ({ id: 'a', origin: 'note', status: 'unchecked', text: 'FDA decision due tomorrow', summary: '', ...o });

	it('writes a calendar date as written, with no time zone applied', () => {
		expect(shortDate('2026-12-30')).toBe('Dec 30');
		expect(shortDate('2027-01-01T00:30:00+00:00')).toBe('Jan 1');
		expect(shortDate(null)).toBe('');
		expect(shortDate('soon')).toBe('');
	});

	it('a note not checked yet says so, and when it will be', () => {
		const l = pendingLine(story({ date: '2026-12-30', owner_date: '2026-12-30' }), '7:00 AM ET');
		expect(l.when).toBe('due Dec 30');
		expect(l.what).toBe('FDA decision due tomorrow');
		expect(l.note).toBe('your note — not checked yet (checks at 7:00 AM ET)');
		expect(l.tone).toBe('plain');
		expect(pendingLine(story({}), null).when).toBe('no date');
	});

	it('a confirmed note shows what the search found, the time, and its sources', () => {
		const l = pendingLine(
			story({ status: 'confirmed', summary: 'FDA decision on the drug expected', date: '2026-12-30', owner_date: '2026-12-30', found_date: '2026-12-30', found_time: '16:30', sources: [{ url: 'https://a' }, { url: 'https://b' }] })
		);
		expect(l.when).toBe('due Dec 30, 16:30 ET');
		expect(l.what).toBe('FDA decision on the drug expected');
		expect(l.note).toBe('your note, confirmed, 2 sources');
		expect(l.tone).toBe('ok');
		expect(l.title).toBe('Your note: FDA decision due tomorrow');
	});

	it("the owner's date stays, with the search's date beside it", () => {
		const l = pendingLine(story({ status: 'confirmed', summary: 'x', date: '2026-12-30', owner_date: '2026-12-30', found_date: '2027-01-15', found_time: '09:00' }));
		expect(l.when).toBe('due Dec 30 (the search found Jan 15)');
	});

	it('a note the search could not support is kept and said so; a check that failed is a fault', () => {
		expect(pendingLine(story({ status: 'not found' })).note).toBe('your note — the search found nothing to support it');
		// the owner's words stay the headline; what the search said is on hover
		const nf = pendingLine(story({ status: 'not found', summary: 'no public record of this' }));
		expect(nf.what).toBe('FDA decision due tomorrow');
		expect(nf.title).toBe('Your note, as typed. The search said: no public record of this');
		expect(pendingLine(story({ status: 'not found' })).tone).toBe('warn');
		const f = pendingLine(story({ status: 'failed', fail_reason: "today's AI budget is used up" }));
		expect(f.note).toBe("your note — not checked: today's AI budget is used up");
		expect(f.tone).toBe('bad');
	});

	it('a story the lookup found is named as that', () => {
		const l = pendingLine(story({ origin: 'lookup', status: 'confirmed', text: '', summary: 'Q4 results after the close', date: '2027-01-14', found_date: '2027-01-14', sources: [{ url: 'https://a' }] }));
		expect(l.note).toBe('found by the lookup, 1 source');
		expect(l.title).toBe("Found by the engine's own lookup.");
	});

	it("the lookup's own line: ran and found nothing, failed, not yet, switched off", () => {
		const v = { stories: [], enabled: true, loaded: true };
		expect(pendingLookupLine(null)).toBeNull();
		expect(pendingLookupLine({ ...v, lookup: { status: 'nothing', checked_at: '2026-12-29T15:01:00+00:00' } })).toEqual({ text: 'Checked Dec 29: nothing scheduled this week.', tone: 'plain' });
		expect(pendingLookupLine({ ...v, through: '2027-01-03', lookup: { status: 'confirmed', checked_at: '2026-12-29T15:01:00+00:00' } })?.text).toBe('Looked up Dec 29, this week only.');
		expect(pendingLookupLine({ ...v, lookup: { status: 'failed', checked_at: '2026-12-29T15:01:00+00:00', fail_reason: 'the AI search failed (timeout)' } })).toEqual({
			text: 'Lookup failed Dec 29: the AI search failed (timeout).',
			tone: 'bad'
		});
		expect(pendingLookupLine({ ...v, lookup: null, checks_from: '7:00 AM ET' })?.text).toBe('Not looked up yet — the lookup runs from 7:00 AM ET.');
		expect(pendingLookupLine({ ...v, enabled: false, lookup: null })?.text).toBe('Pending stories are switched off.');
		// a table that cannot be read is a fault with its reason, never "not looked up yet"
		expect(pendingLookupLine({ ...v, loaded: false, lookup: null, fault: 'the pending stories could not be read from the database' })).toEqual({
			text: 'Not working: the pending stories could not be read from the database. Nothing is shown or checked until it is read.',
			tone: 'bad'
		});
		expect(pendingLookupLine({ ...v, loaded: false, lookup: null })?.text).toBe('Reading…');
	});

	it('the clock mark and the line under the box', () => {
		expect(dueSoon({ pending: { due_soon: ['COGT'] } }, 'COGT')).toBe(true);
		expect(dueSoon({ pending: { due_soon: ['COGT'] } }, 'MSTR')).toBe(false);
		expect(dueSoon({ pending: null }, 'COGT')).toBe(false);
		expect(dueSoon(null, 'COGT')).toBe(false);
		expect(NOTE_GOES_TO).toBe("Your note, and the text of a page you link, are sent to Google's Gemini to be checked.");
	});
});

import { itemMove, moveLine, promotionLine, itemLine, plainStep, STEP_ORDER, type PromotionState } from './listen';

describe("the test rule's bar (a record: nothing is booked from it)", () => {
	const base: PromotionState = { state: 'test', effective: 'test', signals: 'off', required: 2, streak: 0, block_no: 1, block_fill: 5, block_days: 2, block_tickers: 4, block_size: 30, min_days: 10, min_tickers: 8, started: true, faults: [], last: [] };

	it('not built, and not counted yet', () => {
		expect(promotionLine(null)).toBeNull();
		expect(promotionLine({ ...base, started: false })?.text).toBe("Test rule's bar: not counted yet.");
	});

	it('says how full the block is and how many passing blocks in a row are needed', () => {
		const l = promotionLine(base);
		expect(l?.text).toBe("Test rule's bar: block 1: 5 of 30 moves, 2 of 10 trading days, 4 of 8 tickers; 0 of 2 passing blocks in a row.");
		// a busy rule: the block goes on filling past 30 until it has the days too
		expect(promotionLine({ ...base, block_fill: 34, block_days: 7, block_tickers: 9, unsaved: 1 })?.text).toBe(
			"Test rule's bar: block 1: 34 moves, 7 of 10 trading days, 9 tickers (1 more closed without a saved result, not counted); 0 of 2 passing blocks in a row."
		);
		expect(l?.title).toContain('it holds more than 30 when moves come fast');
		expect(l?.tone).toBe('plain');
		expect(l?.title).toContain('nothing is ever sent to a broker');
		const after = promotionLine({ ...base, required: 3, block_no: 3, block_fill: 0, block_days: 0, block_tickers: 0, last: [{ block_no: 2, day: '2027-01-23', event: 'failed', n: 30, avg_pct: -4.2 }] });
		expect(after?.text).toBe("Test rule's bar: block 3: 0 of 30 moves, 0 of 10 trading days, 0 of 8 tickers; 0 of 3 passing blocks in a row. Last: block 2 failed (Jan 23, average -4.2%).");
	});

	it('a rule that passed its bar says what follows from it', () => {
		const l = promotionLine({ ...base, state: 'live', effective: 'live', signals: 'paper', streak: 2, block_no: 3, block_fill: 4, promoted_day: '2027-01-23', since: { n: 4, avg_pct: 6.5 }, last: [{ block_no: 2, day: '2027-01-23', event: 'promoted', n: 30, avg_pct: 10 }] });
		expect(l?.text).toBe(
			"Test rule's bar: passed on Jan 23 — each new confirmed move is a paper trade for every watching user (paper only). Now block 3: 4 of 30 moves, 2 of 10 trading days, 4 of 8 tickers; since then 4 moves, average +6.5%. Last: block 2 passed — the rule passed its bar (Jan 23, average +10%)."
		);
		expect(l?.title).toContain('Paper only: nothing is ever sent to a broker.');
		expect(l?.title).not.toContain('not built');
		expect(promotionLine({ ...base, state: 'live', promoted_day: '2027-01-23', hold: true })?.text).toContain('— held by the hold switch, no new paper trade is booked.');
		expect(promotionLine({ ...base, state: 'live', promoted_day: '2027-01-23', auto: false })?.text).toContain('— automatic promotion is switched off, no new paper trade is booked.');
		expect(promotionLine({ ...base, state: 'live', promoted_day: '2027-01-23' })?.text).toContain('— no new paper trade is booked.');
	});

	it("an item's confirmed-move paper trade is shown beside it, and is never where the item stopped", () => {
		expect(STEP_ORDER[STEP_ORDER.length - 1]).toBe('move_signal');
		expect(itemMove({ steps: [] })).toBeNull();
		const booked = { name: 'move_signal', ok: true, reason: 'confirmed-move paper trade booked for 3 users @ $2.50', data: { booked: 3, entry: 2.5 } };
		expect(itemMove({ steps: [booked] })).toEqual({ booked: true, text: 'confirmed move: paper ×3 @ $2.50' });
		expect(plainStep('move_signal', booked)).toBe('Confirmed-move paper trade opened — paper only.');
		const refused = { name: 'move_signal', ok: false, reason: 'no confirmed-move trade: limit reached', data: { booked: 0, reason: 'limit reached: 3 news trades open' } };
		expect(itemMove({ steps: [refused] })).toEqual({ booked: false, text: 'confirmed move: no paper trade — limit reached: 3 news trades open' });
		const same = { name: 'move_signal', ok: null, reason: 'no signal: this move already has one', data: { booked: 0, same_move_of: 'x' } };
		expect(itemMove({ steps: [same] })?.text).toBe('confirmed move: this move already has its paper trade');
		expect(plainStep('move_signal', same)).toBe('This move already has its paper trade.');
		// a refused confirmed-move trade is not the item's own stop
		const stop = { name: 'decision', ok: false, reason: 'not confirmed: no public reason found' };
		const withStep = itemLine({ steps: [stop, refused], outcome: 'unconfirmed', heard_at: '2026-12-22T15:30:00Z', direction: 'up' });
		const without = itemLine({ steps: [stop], outcome: 'unconfirmed', heard_at: '2026-12-22T15:30:00Z', direction: 'up' });
		expect(withStep).toBe(without);
	});

	it("the confirmed-move book's results are said only once it holds a trade", () => {
		expect(moveLine(null)).toBe('');
		expect(moveLine({ open: 0, totals: null })).toBe('');
		expect(moveLine({ open: 0, totals: { trades: 0, open: 0, closed: 0, wins: 0, net_usd: 0, avg_pct: null } })).toBe('');
		expect(moveLine({ open: 1, totals: { trades: 4, open: 1, closed: 3, wins: 2, net_usd: -12.4, avg_pct: -3.1 } })).toBe(
			'Confirmed-move paper trades: 4 booked, 3 closed, 2 won, net −$12.40, average -3.1%; 1 open now.'
		);
	});

	it('what is not working is said first, in red, with its reason', () => {
		const l = promotionLine({ ...base, state: 'live', faults: ['the test ledger is switched off: no move is counted', 'not counted since 2027-01-22'] });
		expect(l?.tone).toBe('bad');
		expect(l?.text).toBe("Test rule's bar — not working: the test ledger is switched off: no move is counted; not counted since 2027-01-22.");
		expect(promotionLine({ state: 'unknown', faults: [] })?.text).toBe("Test rule's bar — not working: its state could not be read.");
	});
});
