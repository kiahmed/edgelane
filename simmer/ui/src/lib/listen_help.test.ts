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
	addedMessage,
	handlePlaceholder,
	handlePrefix,
	removeConfirm,
	removedMessage,
	sourceName,
	coverageLabel,
	coverageReason,
	coverageSummary,
	coverageTone,
	isNotRead,
	lastDelivery,
	stepTitle,
	tickerChipHelp,
	type FlowStep,
	paneTabs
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

	it('builds "<Step>: <one short sentence>", grey boxes included', () => {
		const t = stepTitle('stock', step('stock', false, 'move +0.31% not ≥ 0.4% down'), 'fail');
		expect(t).toBe('Stock: Price rose 0.31%; it needed to fall 0.4%.');
		expect(stepTitle('options', undefined, 'skip')).toBe('Options: not reached.');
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
		// where a ticker came from is not repeated in the tooltip: the chip's marks show it
		expect(tickerChipHelp('XOM', { on_demand: true, counts: {} })).toBe('XOM');
		expect(tickerChipHelp('KLAC', { rq: true, counts: { would_trade: 1 } })).toBe('KLAC · ● 1 would-trade today');
		expect(tickerChipHelp('NVDA', { company: 'NVIDIA', counts: {} })).toBe('NVDA — NVIDIA');
		// a story today is named first, so the row of tickers can be read without opening each
		expect(
			tickerChipHelp('MU', { company: 'Micron', counts: {}, story: [{ gist: 'Export curbs', direction: 'down', live: true }] })
		).toBe('MU — Micron · ▼ story today: 1 line, latest news down');
		expect(sourceHelp({ platform: 'x', origin: 'manual', enabled: true })).toContain('added by hand');
		expect(sourceHelp({ platform: 'x', origin: 'auto', enabled: false })).toContain('off — not listened to');
	});

	it('says what each listener hears', () => {
		expect(pillHelp('options_flow', { state: 'up' })).toContain('unusual options buying');
		expect(pillHelp('tape', { state: 'closed' })).toContain('closed — outside the listening window');
	});
});

describe('coverage labels: is a listed source actually read?', () => {
	const live = { state: 'live' as const, text: 'Followed on the X stream: every post is read.', last_at: '2026-12-24T16:05:02+00:00' };
	const listed = { state: 'listed' as const, text: 'Custom RSS feeds are not read by any listener.' };
	const held = { state: 'held' as const, text: 'Over the limit of 200 X accounts, so it is not followed.' };
	const off = { state: 'off' as const, text: 'Switched off by hand.' };
	const na = { state: 'na' as const, text: 'No SEC company number is known for this ticker.' };
	const cov = { live: 3, listed: 3, off: 1, held: 2, not_read: 5, last_known: true, lookback_days: 30, feeds: [] };

	it('a source switched on but not read is a fault, whatever the reason', () => {
		expect([live, listed, held, off, na].map(coverageLabel)).toEqual(['read live', 'not read', 'not read', 'off', 'n/a']);
		expect([live, listed, held, off, na].map(coverageTone)).toEqual(['good', 'warn', 'warn', 'muted', 'muted']);
		expect([live, listed, held, off, na].map(isNotRead)).toEqual([false, true, true, false, false]);
		expect(coverageLabel(null)).toBe('');
		expect(coverageTone(undefined)).toBe('muted');
		expect(isNotRead(null)).toBe(false);
	});

	it('says when a source last delivered, in ET', () => {
		expect(lastDelivery(live, cov)).toBe('last Dec 24, 11:05 AM ET');
		expect(lastDelivery({ ...live, last_at: null }, cov)).toBe('nothing in 30 days');
		expect(lastDelivery({ ...live, last_at: null }, { ...cov, last_known: false })).toBe('last delivery unknown');
		expect(lastDelivery({ ...live, last_at: 'junk' }, cov)).toBe('nothing in 30 days');
		expect(lastDelivery(held, cov)).toBe('nothing in 30 days');
		// a source nobody reads has no delivery line at all
		expect(lastDelivery(listed, cov)).toBe('');
		expect(lastDelivery(off, cov)).toBe('');
		expect(lastDelivery(na, cov)).toBe('');
		expect(lastDelivery(null, cov)).toBe('');
	});

	it('sums a ticker up in one line', () => {
		expect(coverageSummary(cov)).toBe('3 of 9 read live · 5 not read · 1 off');
		expect(coverageSummary({ ...cov, listed: 0, off: 0, held: 0 })).toBe('3 of 3 read live');
		expect(coverageSummary({ ...cov, live: 0, listed: 0, off: 0, held: 0 })).toBe('');
		expect(coverageSummary(null)).toBe('');
	});

	it('shows the "@" before the box only where names start with it', () => {
		expect(['x', 'stocktwits', 'ir', 'web', 'rss', 'wire', 'edgar'].map(handlePrefix)).toEqual(['@', '@', '', '', '', '', '']);
		expect(handlePlaceholder('x')).toBe('handle');
		expect(handlePlaceholder('ir')).toBe('https://…');
		expect(handlePlaceholder('edgar')).toContain('CIK');
		expect(handlePlaceholder('wire')).toContain('Business Wire');
	});

	it('asks before a source is removed, and says how to undo it', () => {
		const auto = { ticker: 'MSTR', platform: 'x', handle: 'microstrategy', origin: 'auto' as const };
		expect(sourceName(auto)).toBe('@microstrategy');
		expect(sourceName({ platform: 'ir', handle: 'https://www.strategy.com/ir' })).toBe('https://www.strategy.com/ir');
		expect(removeConfirm(auto)).toBe('Remove @microstrategy from MSTR? It will no longer be listed or listened to. The automatic list will not bring it back; add it by hand to undo.');
		// a wire, SEC filings and the news feed are read for every watched ticker anyway
		for (const platform of ['wire', 'edgar', 'benzinga']) {
			const q = removeConfirm({ ticker: 'MSTR', platform, handle: 'Business Wire' });
			expect(q).toContain('The feed itself is still read');
			expect(q).not.toContain('listened to');
		}
		expect(removedMessage(auto)).toBe('Removed @microstrategy.');
	});

	it("keeps a company's own pages apart: reference, not a fault", () => {
		const ref = { state: 'reference' as const, text: "Kept as the company's own website: the X account check can use it to recognise the company's accounts. Not read for news — press releases usually reach us through the newswires and SEC filings." };
		expect(coverageLabel(ref)).toBe('reference');
		expect(coverageTone(ref)).toBe('muted');
		expect(isNotRead(ref)).toBe(false);
		expect(coverageReason(ref)).toBe(''); // the hover text says why; no amber line
		expect(lastDelivery(ref, cov)).toBe('');
		// left out of the "of N": they are not sources to read
		expect(coverageSummary({ ...cov, reference: 2 })).toBe('3 of 9 read live · 5 not read · 1 off · 2 kept for reference');
		expect(coverageSummary({ ...cov, live: 0, listed: 0, off: 0, held: 0, reference: 1 })).toBe('1 kept for reference');
		expect(sourceHelp({ platform: 'ir', origin: 'auto', enabled: true, coverage: ref })).toContain("reference — Kept as the company's own website");
		expect(addedMessage(ref.text)).toBe(`Added. ${ref.text}`);
	});

	it('puts the reason in the row tooltip: switched on is not the same as read', () => {
		const t = sourceHelp({ platform: 'rss', origin: 'auto', enabled: true, coverage: listed });
		expect(t).toContain('not read — Custom RSS feeds are not read');
		expect(t).not.toContain('listened to');
		expect(sourceHelp({ platform: 'x', origin: 'auto', enabled: true })).toContain('on — listened to');
	});

	it('shows an account the automatic check switched off, with its reason', () => {
		const rejected = { state: 'rejected' as const, text: 'Switched off by the automatic X account check: 2939 followers < 5000. Switch it on to follow it anyway.' };
		expect(coverageLabel(rejected)).toBe('rejected');
		expect(coverageTone(rejected)).toBe('warn');
		expect(isNotRead(rejected)).toBe(false); // not counted as a fault
		expect(coverageReason(rejected)).toContain('2939 followers');
		expect(coverageReason(listed)).toContain('Custom RSS feeds');
		expect(coverageReason(live)).toBe('');
		expect(coverageReason(off)).toBe('');
		expect(lastDelivery(rejected, cov)).toBe('');
		expect(coverageSummary({ ...cov, rejected: 2 })).toBe('3 of 11 read live · 5 not read · 2 rejected by the account check · 1 off');
	});

	it('flags the ticker chip and the add form', () => {
		expect(tickerChipHelp('MRNA', { company: 'Moderna', not_read: 5 })).toContain('! 5 sources switched on but not read');
		expect(tickerChipHelp('MRNA', { company: 'Moderna', not_read: 1 })).toContain('! 1 source switched on but not read');
		expect(tickerChipHelp('MRNA', { company: 'Moderna', not_read: 0 })).not.toContain('not read');
		expect(addedMessage('StockTwits is not read by any listener.')).toBe('Added, but it is NOT read: StockTwits is not read by any listener.');
		expect(addedMessage(null)).toBe('Added — listeners pick it up within a minute.');
		expect(addedMessage()).toBe('Added — listeners pick it up within a minute.');
	});
});

describe("a ticker's story mark", () => {
	it('is there only when the ticker has a story today', async () => {
		const { storyMark } = await import('./listen');
		expect(storyMark(undefined)).toBeNull();
		expect(storyMark([])).toBeNull();
		expect(storyMark([{ gist: '  ' }])).toBeNull();
	});
	it("shows the latest live line's direction and how many lines there are", async () => {
		const { storyMark } = await import('./listen');
		const m = storyMark([
			{ gist: 'Guidance raised', direction: 'up', live: true },
			{ gist: 'Export curbs', direction: 'down', live: true }
		]);
		expect(m).toMatchObject({ glyph: '▼', direction: 'down', lines: 2, spent: false });
		expect(m?.help).toBe('▼ story today: 2 lines, latest news down');
		expect(m?.confirmed).toBe(false);
		expect(storyMark([{ gist: 'Guidance raised', direction: 'up' }])).toMatchObject({ glyph: '▲', lines: 1 });
		expect(storyMark([{ gist: 'CEO interview', direction: 'none' }])?.help).toBe('■ story today: 1 line, latest no direction');
	});
	it('a spent line does not set the direction while a live one exists, and all-spent is a hollow mark', async () => {
		const { storyMark } = await import('./listen');
		const mixed = storyMark([
			{ gist: 'Guidance raised', direction: 'up', live: true },
			{ gist: 'Old rumour', direction: 'down', live: false }
		]);
		expect(mixed).toMatchObject({ glyph: '▲', spent: false, lines: 2 });
		const spent = storyMark([{ gist: 'Old rumour', direction: 'down', live: false }]);
		expect(spent).toMatchObject({ glyph: '▽', spent: true });
		expect(spent?.help).toBe('▽ story today: 1 line, latest news down — reaction faded');
		expect(spent?.help).not.toContain('spent'); // read as a budget (owner, 2026-12-30)
	});
});

describe("a ticker's right-hand pane", () => {
	const cov = { live: 2, listed: 0, off: 0, held: 0, last_known: true, lookback_days: 30, feeds: [] };

	it('has two tabs, heard first, each saying how much is in it', () => {
		const tabs = paneTabs({ items: [{}, {}, {}] as never, sources: [{}, {}] as never, coverage: cov });
		expect(tabs.map((t) => [t.key, t.label, t.fault])).toEqual([
			['heard', 'Heard today (3)', false],
			['sources', 'Sources (2)', false]
		]);
		// nothing loaded, or nothing there: the plain names, no "(0)"
		expect(paneTabs(null).map((t) => t.label)).toEqual(['Heard today', 'Sources']);
		expect(paneTabs({ items: [], sources: [], coverage: null }).map((t) => t.label)).toEqual(['Heard today', 'Sources']);
	});

	it('marks the Sources tab when a source is switched on but not read', () => {
		// the rows that say so are behind the tab now: the tab itself has to show the fault
		const one = paneTabs({ items: [], sources: [{}] as never, coverage: { ...cov, listed: 1 } })[1];
		expect(one.fault).toBe(true);
		expect(one.title).toBe('! 1 source switched on but not read — open to see why');
		const three = paneTabs({ items: [], sources: [{}] as never, coverage: { ...cov, listed: 1, held: 2 } })[1];
		expect(three.title).toContain('! 3 sources switched on but not read');
		// a feed read for every ticker is no source row, and coverage counts it nowhere:
		// when it is not being read, the tab says so too (reviewer, 2026-12-30)
		const feed = (state: string) => ({ key: 'wire', name: 'Newswires', state, text: '' }) as never;
		const down = paneTabs({ items: [], sources: [{}] as never, coverage: { ...cov, feeds: [feed('live'), feed('held')] } })[1];
		expect(down.fault).toBe(true);
		expect(down.title).toBe('! 1 feed not being read — open to see why');
		const both = paneTabs({ items: [], sources: [], coverage: { ...cov, held: 1, feeds: [feed('listed'), feed('held')] } })[1];
		expect(both.title).toBe('! 1 source switched on but not read · 2 feeds not being read — open to see why');
		expect(paneTabs({ items: [], sources: [], coverage: { ...cov, feeds: [feed('live'), feed('off')] } })[1].fault).toBe(false);
		// rejected, switched off and reference rows are not faults
		const quiet = paneTabs({ items: [], sources: [{}] as never, coverage: { ...cov, off: 2, rejected: 3, reference: 1 } });
		expect(quiet.map((t) => t.fault)).toEqual([false, false]);
		expect(quiet[0].fault).toBe(false);
	});
});

describe("today's story: what a decision on a move rested on, and lines from earlier today", () => {
	const verdict = (over: Record<string, unknown>, reason: string) => ({
		name: 'verdict',
		ok: false,
		reason,
		data: {
			why: true,
			searched: true,
			gist: "CrowdStrike CEO criticized Anthropic's safety reputation.",
			rating: { sentiment: -0.6, materiality: 0.5, min_materiality: 0.6 },
			sources: [{ url: 'https://247wallst.com/a', publisher: '24/7 Wall St.', published_at: '2026-12-30T15:18:16+00:00' }],
			fail: 'weak',
			...over
		}
	});
	const weak = 'the reason found is too weak (materiality 0.50 < 0.6): CrowdStrike CEO criticized…';

	it('a reason rated too minor is listed once, with what it was behind and that a test trade was taken', async () => {
		const { moveReasons } = await import('./listen');
		const items = [
			// newest first, as the panel holds them: the second move found the same article again
			{ heard_at: '2026-12-30T15:37:01+00:00', steps: [verdict({ gist: 'Reworded: CEO criticism.' }, weak), { name: 'trial', ok: null, reason: 'no trial trade: this move already has one', data: { booked: 0 } }] },
			{ heard_at: '2026-12-30T15:33:01+00:00', steps: [verdict({}, weak), { name: 'trial', ok: true, reason: 'trial trade booked @ $3.40', data: { booked: 1 } }] }
		];
		const got = moveReasons(items);
		expect(got).toHaveLength(1);
		expect(got[0]).toMatchObject({
			at: '2026-12-30T15:18:16+00:00',
			moveAt: '2026-12-30T15:33:01+00:00',
			gist: "CrowdStrike CEO criticized Anthropic's safety reputation.",
			direction: 'down',
			url: 'https://247wallst.com/a',
			moves: 2,
			booked: true,
			note: 'news down · 24/7 Wall St. · found behind 2 moves · too minor to count as news (materiality 0.50 < 0.6) · test trade taken'
		});
	});

	it('a reason that counted, a move with no reason, and plain news are not listed', async () => {
		const { moveReasons } = await import('./listen');
		const passed = { ...verdict({ fail: undefined }, 'reason: a deal'), ok: true };
		const none = { name: 'verdict', ok: false, reason: 'no public reason found for the move', data: { why: true, searched: true, sources: [], fail: 'none' } };
		const news = { name: 'verdict', ok: true, reason: 'up, sentiment +0.80', data: { tier: 'gemini' } };
		expect(moveReasons([{ heard_at: 'a', steps: [passed] }, { heard_at: 'b', steps: [none] }, { heard_at: 'c', steps: [news] }, { heard_at: 'd', steps: [] }])).toEqual([]);
		expect(moveReasons(null)).toEqual([]);
	});

	it('a reason that points against the move says so, and a link that is not a web address is not a link', async () => {
		const { moveReasons } = await import('./listen');
		const against = verdict({ fail: 'direction', rating: { sentiment: 0.7 }, sources: [{ url: 'javascript:alert(1)', publisher: 'A wire' }] }, 'the reason found points up, the move is down: x');
		const [r] = moveReasons([{ heard_at: '2026-12-30T15:33:01+00:00', steps: [against] }]);
		expect(r).toMatchObject({ direction: 'up', url: null, at: '2026-12-30T15:33:01+00:00', moves: 1, booked: false, note: 'news up · A wire · found behind a move · points the other way' });
		const [n] = moveReasons([{ heard_at: 't', steps: [verdict({ fail: 'no_direction', rating: {}, sources: [] }, 'x')] }]);
		expect(n).toMatchObject({ direction: 'none', source: '', note: 'found behind a move · points neither way' });
	});

	it('a line the engine no longer tracks says so and never reads as still going', async () => {
		const { storyNote, storyMark } = await import('./listen');
		expect(storyNote({ live: true })).toBe('');
		expect(storyNote({ live: false })).toBe(', reaction faded');
		expect(storyNote({ live: false, carried: true })).toBe(', from earlier today');
		// the ticker's mark: a carried line alone is hollow, not solid
		const mark = storyMark([{ gist: 'price target raised', direction: 'up', live: false, carried: true }]);
		expect(mark?.glyph).toBe('△');
		expect(mark?.help).toContain('from earlier today, no longer measured');
	});
});

describe('a direction is an arrow only when the stock confirmed it', () => {
	it('a headline the stock did not follow is said in words, never as an arrow', async () => {
		const { directionMark } = await import('./listen');
		// owner, 2026-12-30: the desk read a post as "up"; NVDA, SMH and SOXX showed a green
		// up arrow while the stock had not followed (and was falling)
		const m = directionMark('up', { outcome: 'unconfirmed', stopped: 'stock' });
		expect(m).toMatchObject({ confirmed: false, glyph: '', text: 'news up, stock did not follow' });
		expect(m?.help).toContain('not a call');
		expect(directionMark('down', { outcome: 'unconfirmed', stopped: 'options' })?.text).toBe('news down, options did not confirm');
		expect(directionMark('up', { outcome: 'unconfirmed', stopped: 'decision' })?.text).toBe('news up, not confirmed');
		expect(directionMark('up', { outcome: 'weak', stopped: 'verdict' })?.text).toBe('news up, too weak to act on');
		expect(directionMark('up', { outcome: 'repeat' })?.text).toBe('news up, already known');
		expect(directionMark('up', { outcome: 'pending' })?.text).toBe('news up, checking the stock');
		expect(directionMark('down', { outcome: 'cut_off' })?.text).toBe('news down, too close to the close');
		expect(directionMark('up', { outcome: 'error' })?.text).toBe('news up, not checked');
	});

	it('only a would-trade is a green or red arrow', async () => {
		const { directionMark } = await import('./listen');
		expect(directionMark('up', { outcome: 'would_trade' })).toMatchObject({ confirmed: true, glyph: '▲', text: '' });
		expect(directionMark('down', { outcome: 'would_trade' }, { move: true })).toMatchObject({ confirmed: true, glyph: '▼' });
		for (const outcome of ['pending', 'dropped', 'repeat', 'weak', 'unconfirmed', 'cut_off', 'session_ended', 'routed', 'noted', 'error', 'something new'])
			expect(directionMark('up', { outcome })?.confirmed, outcome).toBe(false);
	});

	it('with no result at hand it says what the headline says and nothing about the stock', async () => {
		const { directionMark } = await import('./listen');
		expect(directionMark('up')).toMatchObject({ confirmed: false, text: 'news up' });
		expect(directionMark('up', null)?.help).toContain('not known here');
		expect(directionMark('none', { outcome: 'would_trade' })).toBeNull();
		expect(directionMark(undefined)).toBeNull();
	});

	it("a volume move is the stock's own move, not news", async () => {
		const { directionMark, itemResult } = await import('./listen');
		const row = { outcome: 'unconfirmed', steps: [{ name: 'filter', ok: true }, { name: 'verdict', ok: false }, { name: 'trial', ok: null }] };
		expect(itemResult(row)).toEqual({ outcome: 'unconfirmed', stopped: 'verdict' });
		expect(directionMark('down', itemResult(row), { move: true })?.text).toBe('move down, no news behind it that counts');
		expect(directionMark('down', { outcome: 'unconfirmed', stopped: 'options' }, { move: true })?.text).toBe('move down, options did not confirm');
		expect(directionMark('up', { outcome: 'pending' }, { move: true })?.text).toBe('move up, checking');
		expect(itemResult({ outcome: 'would_trade', steps: [] })).toEqual({ outcome: 'would_trade', stopped: null });
	});

	it('a row cut off by the close, or whose session ended, is not "did not follow"', async () => {
		const { directionMark, itemResult } = await import('./listen');
		// real rows: both are stored as "unconfirmed"; the steps tell them apart
		const cut = { outcome: 'unconfirmed', steps: [{ name: 'verdict', ok: true }, { name: 'decision', ok: false, reason: 'too close to the close', data: { cut_by_close: true } }] };
		expect(itemResult(cut).outcome).toBe('cut_off');
		expect(directionMark('up', itemResult(cut))?.text).toBe('news up, too close to the close');
		const ended = { outcome: 'unconfirmed', steps: [{ name: 'verdict', ok: true }, { name: 'stock', ok: null, reason: 'session ended: the market is shut — not checked' }] };
		expect(itemResult(ended)).toEqual({ outcome: 'session_ended', stopped: null });
		expect(directionMark('down', itemResult(ended))?.text).toBe('news down, session ended first');
	});

	it("a desk pill shows the ticker's own read, and says when it differs from the desk's", async () => {
		const { deskMark } = await import('./listen');
		// same read, stock did not follow (the owner's NVDA case)
		expect(deskMark({ direction: 'up', routed: true, result: { outcome: 'unconfirmed', stopped: 'stock', direction: 'up' } })).toMatchObject({
			confirmed: false,
			text: 'news up, stock did not follow'
		});
		// review 2026-12-30: desk "up", the ticker read "down" and it would trade (a put) —
		// never a green up arrow with "confirmed"
		const put = deskMark({ direction: 'up', routed: true, result: { outcome: 'would_trade', stopped: null, direction: 'down' } });
		expect(put).toMatchObject({ confirmed: true, direction: 'down', glyph: '▼', text: 'desk read up, this ticker read down' });
		// the ticker read "down" and the stock did not fall: not "news up, stock did not follow"
		const no = deskMark({ direction: 'up', routed: true, result: { outcome: 'unconfirmed', stopped: 'stock', direction: 'down' } });
		expect(no).toMatchObject({ confirmed: false, direction: 'down', text: 'desk read up, this ticker read down, stock did not follow' });
		// the ticker's analyst found no direction in it
		const none = deskMark({ direction: 'up', routed: true, result: { outcome: 'weak', stopped: 'verdict', direction: 'none' } });
		expect(none).toMatchObject({ confirmed: false, text: 'desk read up, this ticker read no clear direction, too weak to act on' });
		// no direction yet is NOT "read no clear direction": the ticker has not read the post
		// (review 2026-12-30: every pill said so just after the hand-over)
		expect(deskMark({ direction: 'up', routed: true, result: { outcome: 'pending', direction: null } })?.text).toBe('news up, checking the stock');
		expect(deskMark({ direction: 'up', routed: true, result: { outcome: 'repeat', stopped: 'filter' } })?.text).toBe('news up, already known');
		expect(deskMark({ direction: 'down', routed: true, result: { outcome: 'error', direction: null } })?.text).toBe('news down, not checked');
		expect(deskMark({ direction: 'up', routed: true, result: { outcome: 'would_trade', direction: null } })).toMatchObject({ confirmed: false, text: 'news up' });
		expect(deskMark({ direction: 'none', routed: true, result: { outcome: 'pending', direction: null } })).toBeNull();
		// the desk had none, the ticker read one: the ticker's
		expect(deskMark({ direction: 'none', routed: true, result: { outcome: 'would_trade', direction: 'up' } })).toMatchObject({ confirmed: true, glyph: '▲', text: '' });
		// no result at hand, or never handed on: only what the desk read
		expect(deskMark({ direction: 'up', routed: true })?.text).toBe('news up');
		expect(deskMark({ direction: 'up', routed: false, result: { outcome: 'would_trade', direction: 'up' } })).toMatchObject({ confirmed: false, text: 'news up, not handed on' });
		expect(deskMark({ direction: 'none', routed: true })).toBeNull();
	});

	it("a story line and the ticker's mark follow the same rule", async () => {
		const { lineMark, storyMark } = await import('./listen');
		const line = { at: 't', platform: 'x', gist: 'chips running', direction: 'up' as const, live: true };
		expect(lineMark({ ...line, outcome: 'unconfirmed', stopped: 'stock' })?.text).toBe('news up, stock did not follow');
		// a check a restart cut short is not "still checking"
		expect(lineMark({ ...line, outcome: 'pending', carried: true, live: false })?.text).toBe('news up, check not finished');
		const not = storyMark([{ ...line, outcome: 'unconfirmed', stopped: 'stock' }]);
		expect(not).toMatchObject({ glyph: '▲', direction: 'up', confirmed: false });
		expect(not?.help).toBe('▲ story today: 1 line, latest news up, stock did not follow');
		const yes = storyMark([{ ...line, outcome: 'would_trade' }]);
		expect(yes?.confirmed).toBe(true);
		expect(yes?.help).toBe('▲ story today: 1 line, latest news up, confirmed by the stock');
	});
	it("in a ticker's pane a row and a story line always carry their arrow, never the words", async () => {
		const { arrowOf } = await import('./listen');
		expect(arrowOf('up')).toBe('▲');
		expect(arrowOf('down')).toBe('▼');
		const pages = import.meta.glob('/src/routes/listen/+page.svelte', { query: '?raw', import: 'default', eager: true });
		const page = String(Object.values(pages)[0]);
		expect(page).toContain('{arrowOf(dm.direction)}'); // the row beside its stages
		expect(page).toContain('{arrowOf(lm.direction)}'); // a line of Today's story
		expect(page).not.toContain('${lm.text}'); // (the desk's pills still write theirs out)
	});
});
