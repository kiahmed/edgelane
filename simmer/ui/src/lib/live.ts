// Live trading (app/simmer_live.py, spec §10): one live account per user, tested
// before it trades; it copies the paper account's RQ credit spreads and, with "RQ tickers
// only" off, its watchlist news trades too, credit or debit (spec §10.6). Nothing else:
// a confirmed-move trade (origin "move") is paper only and is never copied.

export interface LiveOption {
	key: string; // bc:<broker config id> | st:<SnapTrade account id> (house: older picks only)
	target: 'house' | 'tradier' | 'webull' | 'snaptrade';
	label: string;
	detail: string;
	group: 'house' | 'mine' | 'linked';
	can_trade: boolean;
	reconnect?: string | null; // a disabled linked connection: repair it in place
}

export interface LiveSelected {
	key: string;
	target: LiveOption['target'];
	label: string;
	test_status: 'untested' | 'ok' | 'waiting' | 'failed';
	test_detail: string;
	tested_at: string | null;
}

export interface LiveOrder {
	id: string;
	session_date: string;
	symbol: string;
	structure: string;
	expiration: string;
	short_strike: number | null;
	long_strike: number;
	qty: number;
	kind?: 'credit' | 'debit';
	origin?: 'rq' | 'watchlist';
	label: string;
	status: 'opening' | 'open' | 'closing' | 'closed' | 'not_filled' | 'failed';
	open_limit: number | null;
	open_fill: number | null;
	close_fill: number | null;
	close_reason: string | null;
	pnl: number | null;
	error: string | null;
	created_at: string;
}

export interface LiveState {
	admin: boolean;
	live_orders_on: boolean;
	snaptrade: { configured: boolean; linked: boolean };
	options: LiveOption[];
	selected: LiveSelected | null;
	orders: LiveOrder[];
	/** "RQ tickers only": live copies only RQ trades (default on); off: the watchlist news trades too — never a confirmed-move trade */
	rq_only: boolean;
}

export const GROUP_LABEL: Record<LiveOption['group'], string> = {
	house: 'House account',
	mine: 'Your brokers',
	linked: 'Linked brokers'
};

export const TEST_LABEL: Record<LiveSelected['test_status'], string> = {
	untested: 'Not tested',
	ok: 'Ready',
	waiting: 'Waiting for the open',
	failed: 'Test failed'
};

export const ORDER_STATUS: Record<LiveOrder['status'], string> = {
	opening: 'Entry sent',
	open: 'Open',
	closing: 'Closing',
	closed: 'Closed',
	not_filled: 'Not filled',
	failed: 'Refused'
};

/** Group the options in display order (house first), dropping empty groups. */
export function grouped(options: LiveOption[]): [LiveOption['group'], LiveOption[]][] {
	const order: LiveOption['group'][] = ['house', 'mine', 'linked'];
	return order
		.map((g) => [g, options.filter((o) => o.group === g)] as [LiveOption['group'], LiveOption[]])
		.filter(([, list]) => list.length > 0);
}

/** Live orders go out only while the picked account's test is green — and paper is on,
 *  since live copies the paper account's trades. */
export const trading = (s: LiveState | null, paperOn = true): boolean =>
	!!(paperOn && s?.live_orders_on && s.selected && s.selected.test_status === 'ok');
