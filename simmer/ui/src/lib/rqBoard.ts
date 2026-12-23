// Why there are no RQ tickers today, in one line. Empty when there is nothing to explain.
import type { RqBoard, WatchlistRow } from './types';

export function rqBoardNote(board: RqBoard | null | undefined, rows: WatchlistRow[]): string {
	if (!board?.biggest || board.eligible > 0 || rows.some((r) => r.overrides?.overnight)) return '';
	const min = `${Math.round(board.min_gap * 1000) / 10}%`;
	const g = board.biggest.gap * 100;
	// rounded toward zero, so 1.98% never reads as the 2% it didn't reach
	const move = `${g < 0 ? '−' : '+'}${(Math.floor(Math.abs(g) * 10 + 1e-9) / 10).toFixed(1)}%`;
	return `No overnight mover ${board.final ? 'reached' : 'has reached'} ${min} ${board.final ? 'today' : 'yet'}. Biggest: ${board.biggest.symbol} ${move}.`;
}
