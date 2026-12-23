import { describe, expect, it } from 'vitest';
import { rqBoardNote } from './rqBoard';
import type { WatchlistRow } from './types';

const board = { min_gap: 0.02, eligible: 0, biggest: { symbol: 'GEHC', gap: 0.0168 }, final: false };
const row = (overrides: object) => ({ symbol: 'MU', overrides }) as unknown as WatchlistRow;

describe('rqBoardNote', () => {
	it('names the biggest move while the list is still open, and once it is final', () => {
		expect(rqBoardNote(board, [row({})])).toBe('No overnight mover has reached 2% yet. Biggest: GEHC +1.6%.');
		expect(rqBoardNote({ ...board, final: true, biggest: { symbol: 'AMAT', gap: -0.0198 } }, [])).toBe(
			'No overnight mover reached 2% today. Biggest: AMAT −1.9%.'
		);
	});
	it('says nothing when there are RQ tickers, or nothing was read', () => {
		expect(rqBoardNote({ ...board, eligible: 2 }, [])).toBe('');
		expect(rqBoardNote(board, [row({ overnight: { gap: 0.03 } })])).toBe('');
		expect(rqBoardNote({ ...board, biggest: null }, [])).toBe('');
		expect(rqBoardNote(null, [])).toBe('');
	});
});
