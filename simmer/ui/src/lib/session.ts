// The dashboard's end-of-day note (owner, 2026-12-28): from 10 minutes before the
// close, say that today's signals end at the close and when new plays come.
// Backend: app/path_a/listen/public_api.py `session_payload` — today's session as
// read from the market calendar (a half day's early close included). When the
// calendar was not read the fields are null and no note is shown: never a guessed
// closing time.
import { getJSON } from './api';

export interface MarketSession {
	day: string; // New York date, "2026-12-28"
	trading: boolean | null; // null = the calendar was not read
	close: string | null; // today's regular close (ISO), null when not a trading day
	next_day: string | null; // the next trading day, null when not read
}

/** The note starts this long before the close. */
export const NOTE_BEFORE_CLOSE_MS = 10 * 60_000;

export function getSession(): Promise<MarketSession> {
	return getJSON<MarketSession>('/simmer/market-session');
}

const nyDay = (ms: number): string =>
	new Date(ms).toLocaleDateString('en-CA', { timeZone: 'America/New_York' });

const closeET = (iso: string): string =>
	new Date(iso).toLocaleTimeString('en-US', {
		timeZone: 'America/New_York',
		hour: 'numeric',
		minute: '2-digit'
	}) + ' ET';

/** "tomorrow", or the weekday when the next trading day is further away ("Monday"). */
export function nextDayWord(day: string, next: string | null): string {
	if (!next) return 'on the next trading day';
	const a = Date.parse(`${day}T12:00:00Z`);
	const b = Date.parse(`${next}T12:00:00Z`);
	if (Number.isNaN(a) || Number.isNaN(b) || b <= a) return 'on the next trading day';
	if (Math.round((b - a) / 86_400_000) === 1) return 'tomorrow';
	return `on ${new Date(b).toLocaleDateString('en-US', { timeZone: 'UTC', weekday: 'long' })}`;
}

/**
 * The line beside "N ready · M held back", or null when there is nothing to say:
 * not a trading day, the calendar not read, more than 10 minutes before the close, or
 * the New York day has moved on from the one the session was read for.
 */
export function closeNote(s: MarketSession | null | undefined, nowMs: number): string | null {
	if (!s || s.trading !== true || !s.close) return null;
	const close = Date.parse(s.close);
	if (Number.isNaN(close) || nyDay(nowMs) !== s.day) return null;
	const when = nextDayWord(s.day, s.next_day);
	if (nowMs >= close) return `Today's signals ended at the close. Check back ${when} for new plays.`;
	if (nowMs >= close - NOTE_BEFORE_CLOSE_MS)
		return `These signals are valid only until today's close (${closeET(s.close)}). Check back ${when} for new plays.`;
	return null;
}
