import { describe, it, expect } from 'vitest';
import { isPreMarketET } from './fmt';

// Dec 2026 is EST (UTC-5). 2026-12-07 is a Monday, 2026-12-05 a Saturday.
describe('isPreMarketET', () => {
	it('true on a weekday before 9:30 ET', () => {
		expect(isPreMarketET(new Date('2026-12-07T13:00:00Z'))).toBe(true); // 8:00 AM ET Mon
		expect(isPreMarketET(new Date('2026-12-07T14:29:00Z'))).toBe(true); // 9:29 AM ET Mon
		expect(isPreMarketET(new Date('2026-12-07T05:15:00Z'))).toBe(true); // 00:15 ET — midnight not "24"
	});
	it('false once the market has opened', () => {
		expect(isPreMarketET(new Date('2026-12-07T14:30:00Z'))).toBe(false); // 9:30 AM ET
		expect(isPreMarketET(new Date('2026-12-07T18:00:00Z'))).toBe(false); // 1:00 PM ET
	});
	it('false on weekends', () => {
		expect(isPreMarketET(new Date('2026-12-05T13:00:00Z'))).toBe(false); // Sat 8 AM ET
	});
});
