import { describe, expect, it } from 'vitest';
import { credentialText, dayLabel, every, howOften, paceHelp, paceInput, sourceFault, todayDetail, usd } from './listenCosts';

describe('sources & costs helpers', () => {
	it('money: unread is said, small amounts keep their cents', () => {
		expect(usd(null)).toBe('not read');
		expect(usd(undefined)).toBe('not read');
		expect(usd(Number.NaN)).toBe('not read');
		expect(usd(0)).toBe('$0.00');
		expect(usd(0.0047)).toBe('$0.0047');
		expect(usd(0.125)).toBe('$0.13');
		expect(usd(4.8272)).toBe('$4.83');
	});
	it('pace in plain words', () => {
		expect(every(60)).toBe('every 60 s');
		expect(every(180)).toBe('every 3 min');
		expect(every(1800)).toBe('every 30 min');
		expect(every(21600)).toBe('every 6 h');
		expect(every(0)).toBe('');
	});
	it('how often: a stream, on demand, one pace, several paces', () => {
		expect(howOften({ how: 'stream', pace: [] })).toEqual(['live stream: pushed as it happens']);
		expect(howOften({ how: 'on demand', pace: [] })).toEqual(['only when a headline or a move needs a read']);
		expect(howOften({ how: 'poll', pace: [{ label: 'each feed', seconds: 60, setting: null }] })).toEqual(['every 60 s']);
		const tape = {
			how: 'poll',
			pace: [
				{ label: 'tickers with a live story', seconds: 60, setting: 'tape_poll_s' },
				{ label: 'the other tickers', seconds: 120, setting: 'tape_slow_poll_s' }
			]
		};
		expect(howOften(tape)).toEqual(['tickers with a live story: every 60 s', 'the other tickers: every 2 min']);
		const p = { label: 'each feed', seconds: 60, setting: 'wires_poll_s', min: 30, max: 1800, default: 60 };
		expect(paceHelp(p, false)).toBe('default 60 s · allowed 30–1800 s');
		expect(paceHelp({ ...p, seconds: 120 }, true)).toBe('changed on this page · default 60 s · allowed 30–1800 s');
		expect(paceHelp({ label: 'x', seconds: 60, setting: null }, false)).toBe('fixed in the code');
	});
	it('dates', () => {
		expect(dayLabel('2026-12-22', '2026-12-29')).toBe('Dec 22');
		expect(dayLabel('2026-12-22', '2027-01-04')).toBe('Dec 22, 2026');
		expect(dayLabel(null)).toBe('');
		expect(dayLabel('garbage')).toBe('');
	});
	it('what today is made of', () => {
		expect(todayDetail({ key: 'x', today: { posts: 9, lookups: 1 } })).toBe('9 posts, 1 account check');
		expect(todayDetail({ key: 'gemini', today: { calls: 1, searches: 3 } })).toBe('1 call, 3 web searches');
		expect(todayDetail({ key: 'openrouter', today: { calls: 12, searches: 0 } })).toBe('12 calls');
		expect(todayDetail({ key: 'edgar', today: null })).toBe('');
	});
	it('a key is set, missing or not needed — and missing is a fault', () => {
		expect(credentialText(true)).toBe('set');
		expect(credentialText(false)).toBe('missing');
		expect(credentialText(null)).toBe('none needed');
		expect(sourceFault({ credential: false, state: 'up', detail: '' })).toBe('its key is missing');
		expect(sourceFault({ credential: true, state: 'key_rejected', detail: 'Alpaca rejected the key (402 auth failed)' })).toBe(
			'key rejected: Alpaca rejected the key (402 auth failed)'
		);
		expect(sourceFault({ credential: true, state: 'down', detail: 'X rate limit (429) — retry in 60s' })).toBe(
			'down: X rate limit (429) — retry in 60s'
		);
		expect(sourceFault({ credential: true, state: 'no_credit', detail: '' })).toBe('no credit');
		expect(sourceFault({ credential: true, state: 'up', detail: 'following 47 handles' })).toBeNull();
		expect(sourceFault({ credential: null, state: null, detail: '' })).toBeNull();
	});
	it('a typed pace: whole seconds inside the allowed range, or the reason', () => {
		const p = { min: 30, max: 1800 };
		expect(paceInput('90', p)).toEqual({ seconds: 90 });
		expect(paceInput(' 45.4 ', p)).toEqual({ seconds: 45 });
		expect(paceInput('', p)).toEqual({ error: 'a number of seconds' });
		expect(paceInput('fast', p)).toEqual({ error: 'a number of seconds' });
		expect(paceInput('10', p)).toEqual({ error: 'between 30 and 1800 seconds' });
		expect(paceInput('5000', p)).toEqual({ error: 'between 30 and 1800 seconds' });
		// what a bound input can hand over: a number, or null when emptied
		expect(paceInput(90, p)).toEqual({ seconds: 90 });
		expect(paceInput(10, p)).toEqual({ error: 'between 30 and 1800 seconds' });
		expect(paceInput(null, p)).toEqual({ error: 'a number of seconds' });
		expect(paceInput(undefined, p)).toEqual({ error: 'a number of seconds' });
		expect(paceInput(Number.NaN, p)).toEqual({ error: 'a number of seconds' });
	});
});
