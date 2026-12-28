import { describe, expect, it } from 'vitest';
import { closeNote, nextDayWord, type MarketSession } from './session';

// Monday 2026-12-28, regular close 16:00 New York = 21:00 UTC
const S: MarketSession = { day: '2026-12-28', trading: true, close: '2026-12-28T16:00:00-05:00', next_day: '2026-12-29' };
const at = (iso: string) => Date.parse(iso);

describe("the dashboard's end-of-day note", () => {
	it('says nothing until 10 minutes before the close', () => {
		expect(closeNote(S, at('2026-12-28T10:00:00-05:00'))).toBeNull();
		expect(closeNote(S, at('2026-12-28T15:49:59-05:00'))).toBeNull();
	});
	it('from 3:50 PM says the signals end at the close, and when new plays come', () => {
		expect(closeNote(S, at('2026-12-28T15:50:00-05:00'))).toBe(
			"These signals are valid only until today's close (4:00 PM ET). Check back tomorrow for new plays."
		);
		expect(closeNote(S, at('2026-12-28T15:59:59-05:00'))).toContain("until today's close");
	});
	it('after the close says they have ended, for the rest of that New York day', () => {
		const ended = "Today's signals ended at the close. Check back tomorrow for new plays.";
		expect(closeNote(S, at('2026-12-28T16:00:00-05:00'))).toBe(ended);
		expect(closeNote(S, at('2026-12-28T23:59:00-05:00'))).toBe(ended);
		// past midnight the session read for yesterday says nothing
		expect(closeNote(S, at('2026-12-29T00:01:00-05:00'))).toBeNull();
	});
	it('follows a half day: the note starts 10 minutes before the early close', () => {
		const half: MarketSession = { day: '2026-12-24', trading: true, close: '2026-12-24T13:00:00-05:00', next_day: '2026-12-28' };
		expect(closeNote(half, at('2026-12-24T12:49:00-05:00'))).toBeNull();
		expect(closeNote(half, at('2026-12-24T12:50:00-05:00'))).toBe(
			"These signals are valid only until today's close (1:00 PM ET). Check back on Monday for new plays."
		);
		expect(closeNote(half, at('2026-12-24T15:55:00-05:00'))).toBe("Today's signals ended at the close. Check back on Monday for new plays.");
	});
	it('names the day when the next session is not tomorrow', () => {
		expect(nextDayWord('2026-12-31', '2027-01-04')).toBe('on Monday'); // Thursday → Friday is a holiday
		expect(nextDayWord('2026-12-28', '2026-12-29')).toBe('tomorrow');
		expect(nextDayWord('2026-12-28', null)).toBe('on the next trading day');
		expect(nextDayWord('2026-12-28', '2026-12-28')).toBe('on the next trading day');
	});
	it('says nothing on a day that is not a trading day, or when the calendar was not read', () => {
		expect(closeNote({ day: '2026-12-26', trading: false, close: null, next_day: '2026-12-28' }, at('2026-12-26T15:55:00-05:00'))).toBeNull();
		expect(closeNote({ day: '2026-12-28', trading: null, close: null, next_day: null }, at('2026-12-28T15:55:00-05:00'))).toBeNull();
		expect(closeNote(null, at('2026-12-28T15:55:00-05:00'))).toBeNull();
		expect(closeNote({ ...S, close: 'junk' }, at('2026-12-28T15:55:00-05:00'))).toBeNull();
	});
});
