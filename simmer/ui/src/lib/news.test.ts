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
	sentimentPill,
	sourcesPill,
	dirArrow,
	emptyLine,
	fmtSentiment,
	signalLabel,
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

	it('formats arrows, seconds, materiality and the move after', () => {
		expect(dirArrow('up')).toBe('▲');
		expect(dirArrow('down')).toBe('▼');
		expect(dirArrow(null)).toBe('•');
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

describe('readiness day signal', () => {
	it('labels each state in plain words', () => {
		const base = { sentiment: 0, materiality: 0, confirmed: false, tier: null, items_n: 0 };
		expect(signalLabel(null)).toBe('No news read');
		expect(signalLabel({ ...base, state: 'none' })).toMatch(/Quiet/);
		expect(signalLabel({ ...base, state: 'material_down', confirmed: true })).toBe('Bearish news, stock confirmed');
		expect(signalLabel({ ...base, state: 'material_up' })).toBe('Bullish news');
		expect(signalLabel({ ...base, state: 'unconfirmed' })).toMatch(/did not follow/);
		expect(signalLabel({ ...base, state: 'unknown' })).toMatch(/unavailable/);
		expect(signalLabel({ ...base, state: 'not_listening', sentiment: null })).toBe('Not listening yet today');
	});
	it('formats signed sentiment', () => {
		expect(fmtSentiment(0.42)).toBe('+0.42');
		expect(fmtSentiment(-0.52)).toBe('−0.52');
		expect(fmtSentiment(null)).toBe('—');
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
	it('shows the net sentiment with an arrow, none before listening', () => {
		const sig = { state: 'material_down' as const, sentiment: -0.6, materiality: 0.6, confirmed: false, tier: null, items_n: 1 };
		expect(sentimentPill(sig)).toEqual({ text: 'Sentiment −0.6 ▼', tone: 'down' });
		expect(sentimentPill({ ...sig, sentiment: 0.42 })?.text).toBe('Sentiment +0.4 ▲');
		expect(sentimentPill({ ...sig, state: 'not_listening' })).toBeNull();
		expect(sentimentPill(null)).toBeNull();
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
