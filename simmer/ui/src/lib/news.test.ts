import { describe, expect, it } from 'vitest';
import {
	chartGeo,
	heardMeta,
	heardPill,
	LEGEND,
	listeningPill,
	nodeGlyph,
	nodeTitle,
	paperPill,
	sourcesPill,
	emptyLine,
	newsVerdict,
	fmtSeconds,
	hhmmET,
	materialityWord,
	moveAfter,
	paperLine,
	tierLabel,
	type NewsToday
} from './news';

const base: NewsToday = {
	symbol: 'NVDA',
	day: '2026-12-22',
	state: 'listening',
	opens_at: null,
	has_news: false,
	theme: [],
	latest: null,
	items: [],
	watch_result: null,
	grading: null
};

describe('news tab helpers', () => {
	it('labels tiers in plain words', () => {
		expect(tierLabel('strong')).toMatch(/stock and options agree/);
		expect(tierLabel('stock_only')).toMatch(/big volume move/);
		expect(tierLabel('flow_lead')).toMatch(/Options moved first/);
		expect(tierLabel(null)).toBe('');
		expect(tierLabel('other_kind')).toBe('other kind');
	});

	it('formats seconds, materiality and the move after', () => {
		expect(fmtSeconds(45)).toBe('45 s');
		expect(fmtSeconds(300)).toBe('5 min');
		expect(fmtSeconds(null)).toBe('');
		expect(materialityWord(0.8)).toBe('high');
		expect(materialityWord(0.6)).toBe('medium');
		expect(materialityWord(0.2)).toBe('low');
		expect(moveAfter(1.234, 0.1)).toBe('+1.2% with the call · 0.1% against');
		expect(moveAfter(null, null)).toBe('');
	});

	it('formats ET times', () => {
		expect(hhmmET('2026-12-23T12:00:00Z')).toBe('7:00 AM ET');
		expect(hhmmET('nope')).toBe('');
		expect(hhmmET(null)).toBe('');
	});

	it('picks the empty state', () => {
		expect(emptyLine({ ...base, state: 'excluded' })).toMatch(/Not listened to/);
		expect(emptyLine({ ...base, state: 'off' })).toMatch(/listening is off/);
		expect(emptyLine({ ...base, state: 'not_watched' })).toMatch(/Not on the news watch list/);
		expect(emptyLine({ ...base, state: 'closed', opens_at: '2026-12-23T12:00:00Z' })).toMatch(
			/closed until 7:00 AM ET/
		);
		expect(emptyLine(base)).toMatch(/Nothing material heard yet/);
		expect(emptyLine({ ...base, has_news: true })).toBeNull();
		expect(emptyLine({ ...base, state: 'closed', has_news: true })).toBeNull();
	});

	it('never shows internal path names', () => {
		const texts = [
			tierLabel('strong'),
			tierLabel('stock_only'),
			tierLabel('flow_lead'),
			emptyLine({ ...base, state: 'off' }),
			emptyLine({ ...base, state: 'excluded' }),
			emptyLine({ ...base, state: 'not_watched' }),
			emptyLine(base)
		].join(' ');
		expect(texts).not.toMatch(/Path A|A2|Path B/);
	});
});

describe('getNewsToday', () => {
	it('shares one in-flight read per symbol', async () => {
		const { vi } = await import('vitest');
		const api = await import('./api');
		let calls = 0;
		const fake = (() => {
			calls += 1;
			return new Promise<NewsToday>((r) => setTimeout(() => r({ ...base, symbol: 'NVDA' }), 10));
		}) as unknown as typeof api.getJSON;
		const spy = vi.spyOn(api, 'getJSON').mockImplementation(fake);
		const { getNewsToday } = await import('./news');
		const [a, b] = await Promise.all([getNewsToday('NVDA'), getNewsToday('nvda')]);
		expect(calls).toBe(1);
		expect(a).toBe(b);
		await getNewsToday('NVDA');
		expect(calls).toBe(2); // settled reads are not cached client-side
		spy.mockRestore();
	});
});

describe("the one verdict: a direction only when the system made a call", () => {
	const day = {
		symbol: 'ANT',
		day: '2026-12-30',
		state: 'listening' as const,
		opens_at: null,
		has_news: true,
		theme: [],
		latest: null,
		items: [],
		earlier: [],
		watch_result: null,
		grading: null,
		signal: null
	} as unknown as Parameters<typeof newsVerdict>[0] & object;

	const NOW = Date.parse('2026-12-30T19:30:00Z'); // 2:30 PM ET

	it('a headline that only reads "down" is not a call: no signal, no direction', () => {
		// owner, 2026-12-30: "Anthropic revokes Claude access…" carried a red arrow down
		// though the stock had not followed
		const latest = { heard_at: '2026-12-30T19:03:00Z', source: 'Benzinga', gist: 'Access revoked', direction: 'down', summary: { tone: 'stopped', at: 'stock', text: 'the stock did not follow' } };
		const v = newsVerdict({ ...day, latest } as typeof day, NOW);
		expect(v).toEqual({ tone: 'none', title: 'No signal today', lines: ['News was heard, but it was not confirmed.'] });
	});

	it('the "no signal" line is true whichever check stopped it', () => {
		// review 2026-12-30: "the stock did not confirm it" stood above rows that said the
		// options bet the other way, the close cut it off, the market was shut, the check failed
		for (const text of [
			'The options bet the other way, so no trade.',
			'Heard too close to the close to finish checking, so no trade.',
			'The market was shut, so it was not checked.',
			'The check failed — no call, so no trade.'
		]) {
			const latest = { heard_at: '2026-12-30T19:03:00Z', source: 'X', gist: 'g', direction: 'up', outcome: 'unconfirmed', summary: { tone: 'stopped', at: 'options', text } };
			const v = newsVerdict({ ...day, latest } as unknown as typeof day, NOW);
			expect(v?.lines, text).toEqual(['News was heard, but it was not confirmed.']);
			expect(v?.lines.join(' ')).not.toMatch(/stock/);
		}
	});

	it('a confirmed headline is the call, with its time in the title', () => {
		const w = { count: 1, direction: 'down', tier: 'strong', confirm_s: 45, gist: 'Guidance cut', source: 'Benzinga', at: '2026-12-30T15:05:00Z', listening_only: true, paper: { booked: true, contract: '134P Dec 31', entry: 3.4 } };
		const v = newsVerdict({ ...day, watch_result: w, grading: { fav_pct_10: null, adv_pct_10: null, fav_pct_20: 1.2, adv_pct_20: -0.3 } } as unknown as typeof day, NOW);
		expect(v?.tone).toBe('down');
		// a call confirmed in the morning must not read as a call for now
		expect(v?.title).toBe('Signal at 10:05 AM ET: bearish (puts)');
		expect(v?.lines[0]).toBe('Guidance cut');
		expect(v?.lines[1]).toMatch(/stock and options agree.* · confirmed in 45 s$/);
		expect(v?.lines[2]).toBe('Paper trade: 134P Dec 31 @ $3.40');
		expect(v?.lines[3]).toMatch(/^\+20 min: /);
		expect(v?.lines).toHaveLength(4);
		expect(newsVerdict({ ...day, watch_result: { ...w, direction: 'up' } } as unknown as typeof day, NOW)?.title).toBe('Signal at 10:05 AM ET: bullish (calls)');
	});

	it('two signals the same way are counted; an opposite one earlier is named, not counted', () => {
		const fire = (direction: string, heard_at: string) => ({ heard_at, source: 'X', gist: 'g', direction, outcome: 'would_trade' });
		const w = { count: 2, direction: 'up', tier: 'strong', confirm_s: 30, gist: 'Deal', source: 'X', at: '2026-12-30T16:06:00Z', listening_only: true, paper: null };
		// review 2026-12-30: put at 10:06, call at 11:06 read "bullish … 2 today"
		const mixed = newsVerdict({ ...day, watch_result: w, items: [fire('up', '2026-12-30T16:06:00Z'), fire('down', '2026-12-30T15:06:00Z')] } as unknown as typeof day, NOW);
		expect(mixed?.title).toBe('Signal at 11:06 AM ET: bullish (calls)');
		expect(mixed?.lines.at(-1)).toBe('Earlier today (10:06 AM ET): a bearish (puts) signal.');
		expect(mixed?.lines.join(' ')).not.toMatch(/2 /);
		const twice = newsVerdict({ ...day, watch_result: w, items: [fire('up', '2026-12-30T16:06:00Z'), fire('up', '2026-12-30T15:06:00Z')] } as unknown as typeof day, NOW);
		expect(twice?.lines.at(-1)).toBe('2 bullish signals today.');
	});

	it('"checking" is a check in progress, not a row a restart left behind', () => {
		const item = (heard_at: string) => ({ heard_at, source: 'X', gist: 'g', direction: 'up', summary: { tone: 'checking', at: 'stock', text: '…' } });
		expect(newsVerdict({ ...day, earlier: [item('2026-12-30T19:22:00Z')] } as unknown as typeof day, NOW)).toEqual({
			tone: 'checking',
			title: 'Checking a headline now',
			lines: ['No signal yet.']
		});
		// review 2026-12-30: a row from 10:30 AM, left "pending" by a restart, still said
		// "Checking a headline now" at 2:30 PM
		expect(newsVerdict({ ...day, earlier: [item('2026-12-30T15:30:00Z')] } as unknown as typeof day, NOW)?.title).toBe('No signal today');
		expect(newsVerdict({ ...day, latest: item('not a time') } as unknown as typeof day, NOW)?.title).toBe('No signal today');
	});

	it('says when nothing was heard, and when listening is closed', () => {
		expect(newsVerdict({ ...day, has_news: false } as typeof day, NOW)?.lines).toEqual(['Nothing that matters was heard.']);
		expect(newsVerdict({ ...day, has_news: false, state: 'closed', opens_at: '2026-12-31T12:00:00Z' } as unknown as typeof day, NOW)?.lines).toEqual([
			'Nothing that matters was heard. Listening is closed until 7:00 AM ET.'
		]);
	});

	it('a confirmed move that booked a paper trade is not "nothing happened"', () => {
		const v = newsVerdict({ ...day, has_news: false, pills: { sources: [], heard_n: 3, material_n: 0, paper_booked_n: 1 } } as unknown as typeof day, NOW);
		expect(v).toEqual({ tone: 'none', title: 'No news signal today', lines: ['A confirmed move booked a paper trade — see below.'] });
	});

	it('gives no verdict where the ticker is not listened to at all', () => {
		for (const state of ['excluded', 'off', 'not_watched'])
			expect(newsVerdict({ ...day, has_news: false, state } as unknown as typeof day, NOW)).toBeNull();
		expect(newsVerdict(null)).toBeNull();
		// news heard on a day listening was later switched off still gets its verdict
		expect(newsVerdict({ ...day, state: 'off' } as unknown as typeof day, NOW)?.title).toBe('No signal today');
	});
});

describe('watch result paper line', () => {
	it('shows the booked contract and entry', () => {
		expect(paperLine({ booked: true, contract: '134P Dec 24', entry: 1.1, reason: null })).toBe(
			'Paper trade: 134P Dec 24 @ $1.10'
		);
	});
	it('shows why no paper trade was booked', () => {
		expect(paperLine({ booked: false, contract: '134P Dec 24', entry: null, reason: 'spread 22.0% > 15%' })).toBe(
			'No paper trade: spread 22.0% > 15%'
		);
		expect(paperLine({ booked: false, contract: null, entry: null, reason: null })).toBe('No paper trade: not booked');
	});
	it('says nothing when the move has no paper step', () => {
		expect(paperLine(null)).toBeNull();
		expect(paperLine(undefined)).toBeNull();
	});
});

describe('news tab: pills, path and chart', () => {
	it('labels the status pills', () => {
		const p = { sources: ['Benzinga', 'X 2', 'SEC'], heard_n: 3, material_n: 1, paper_booked_n: 0 };
		expect(sourcesPill(p.sources)).toBe('Sources · Benzinga · X 2 · SEC');
		expect(sourcesPill([])).toBeNull();
		expect(heardPill(p)).toBe('Heard today · 1 material / 3');
		expect(paperPill(p)).toBe('Paper · none');
		expect(paperPill({ ...p, paper_booked_n: 2 })).toBe('Paper · 2 booked');
		expect(listeningPill({ state: 'listening', opens_at: null }).tone).toBe('on');
		expect(listeningPill({ state: 'closed', opens_at: '2026-12-23T12:00:00Z' }).text).toBe('Closed until 7:00 AM ET');
		expect(listeningPill({ state: 'off', opens_at: null }).text).toBe('Listening off');
	});
	it('builds the meta line and node tooltips', () => {
		const it0 = { heard_at: '2026-12-22T17:05:35Z', source: 'X · @deitaone', gist: 'g', direction: 'down' as const,
			materiality: 0.6, outcome: 'unconfirmed', tier: null, confirm_s: null, lead_s: 3.8 };
		expect(heardMeta(it0)).toBe('12:05 PM ET · X · @deitaone · heard in 4 s');
		const n = { key: 'stock' as const, label: 'Stock', state: 'stopped' as const, value: '+0.31%',
			why: 'The price rose 0.31% instead of falling.' };
		expect(nodeTitle(n)).toBe(
			'Stock: did the price follow on heavy volume within 5 minutes? The price rose 0.31% instead of falling.'
		);
		expect(nodeTitle({ ...n, state: 'not_reached', why: '' })).toMatch(/Not reached\.$/);
		expect(LEGEND.map((s) => nodeGlyph(s))).toEqual(['✓', '✕', '–', '…', '·']);
	});
	it('draws the chart geometry with the heard / move markers', () => {
		const c = { t0: '2026-12-22T17:05:00Z', source: 'bars' as const, move_min: -2, confirm_min: null,
			points: [[-10, 0.1], [-2, -0.5], [0, -0.4], [10, 0.3], [20, 0.2]] as [number, number][] };
		const g = chartGeo(c, 'NVDA', 660, 80)!;
		expect(g.heardX).toBe(220);
		expect(g.moveX).toBe(176);
		expect(g.confirmX).toBeNull();
		expect(g.line.split(' ')).toHaveLength(5);
		expect(g.heardLabel).toBe('heard 12:05');
		expect(g.moveLabel).toBe('move 12:03');
		expect(g.aria).toMatch(/^NVDA price from 11:55 to 12:25, up 0\.20%/);
		expect(chartGeo({ ...c, points: [[0, 0]] }, 'NVDA')).toBeNull();
		expect(chartGeo(null, 'NVDA')).toBeNull();
	});
});

describe('the volume spike line', () => {
	it('counts them in one line, before the open and since', async () => {
		const { spikesLine } = await import('./news');
		expect(spikesLine({ before_open: 4, since_open: 0 })).toBe('4 volume spikes before the open');
		expect(spikesLine({ before_open: 4, since_open: 2 })).toBe('4 volume spikes before the open · 2 since the open');
		expect(spikesLine({ before_open: 0, since_open: 1 })).toBe('1 volume spike since the open');
		expect(spikesLine(null)).toBe('');
		expect(spikesLine(undefined)).toBe('');
		expect(spikesLine({ before_open: 0, since_open: 0 })).toBe('');
	});
});
