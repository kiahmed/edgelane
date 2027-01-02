import { describe, expect, it } from 'vitest';
import { emailBox, emailPatch } from './alertEmail';

describe('which alerts are emailed', () => {
	it('a box never touched is ticked', () => {
		expect(emailBox({}, 'crypto')).toBe(true);
		expect(emailBox({ prefs: {} }, 'watchlist')).toBe(true);
		expect(emailBox({ prefs: { email: { overnight: false } } }, 'overnight')).toBe(false);
	});
	it('a click saves all three', () => {
		expect(emailPatch({ prefs: { email: { overnight: false } } }, 'crypto', false)).toEqual({
			prefs: { email: { watchlist: true, overnight: false, crypto: false } }
		});
	});
});
