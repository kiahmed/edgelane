// API-first data plane: the stores must hit the backend endpoints (bearer JWT
// attached by api.ts) and NEVER a Supabase table. These tests pin the request
// shapes (POST/DELETE/PATCH watchlist), the verbatim 422 surfacing, the
// /simmer/status entitlement inference (200/403/401) and the 401→refresh→
// replay behavior in api.ts.
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
	_resetForTests,
	getJSON,
	setAuthTokenProvider,
	setUnauthorizedHandler
} from '../api';
import { watchlist } from './watchlist.svelte';
import { auth, decodeJwtPayload } from './auth.svelte';
import type { WatchlistRow } from '../types';

const BASE = 'http://127.0.0.1:8789';

const res = (status: number, body: unknown): Response =>
	({
		ok: status >= 200 && status < 300,
		status,
		json: async () => body
	}) as unknown as Response;

interface Call {
	url: string;
	init?: RequestInit;
}
let calls: Call[];

function mockFetch(handler: (url: string, init?: RequestInit) => Response | Promise<Response>) {
	calls = [];
	vi.stubGlobal(
		'fetch',
		vi.fn(async (url: string, init?: RequestInit) => {
			calls.push({ url, init });
			return handler(url, init);
		})
	);
}

/** Default happy-path routing for the refresh() the store runs after writes. */
const okRoutes = (url: string, init?: RequestInit): Response => {
	const method = init?.method ?? 'GET';
	if (method !== 'GET') return res(200, { symbol: 'X', written: true, deleted: true, updated: [] });
	if (url.startsWith(`${BASE}/simmer/watchlist`))
		return res(200, { watchlist: [], supabase: true, write_model: 'api', last_sweep_at: null });
	return res(200, { alive: true });
};

beforeEach(() => {
	_resetForTests();
	auth.session = null;
	auth.toolsEnabled = null;
	auth.devBypass = false;
	auth.productDenied = false;
	auth.pendingEmail = null;
});

describe('watchlist writes go through the API', () => {
	it('add = single POST /simmer/watchlist {symbol} (validation is server-side)', async () => {
		mockFetch(okRoutes);
		const err = await watchlist.add('amd');
		expect(err).toBeNull();
		const post = calls[0];
		expect(post.url).toBe(`${BASE}/simmer/watchlist`);
		expect(post.init?.method).toBe('POST');
		expect(JSON.parse(String(post.init?.body))).toEqual({ symbol: 'AMD' });
	});

	it('add carries the optional expiration in the same POST', async () => {
		mockFetch(okRoutes);
		await watchlist.add('AMD', '2026-09-18');
		expect(JSON.parse(String(calls[0].init?.body))).toEqual({
			symbol: 'AMD',
			expiration: '2026-09-18'
		});
	});

	it('surfaces the backend 422 detail VERBATIM (dev-bypass identity case)', async () => {
		const detail =
			'watchlist rows belong to a signed-in user account; the admin/dev bypass has none';
		mockFetch(() => res(422, { detail }));
		const err = await watchlist.add('AMD');
		expect(err).toBe(detail);
	});

	it('remove = DELETE /simmer/watchlist/{symbol}', async () => {
		mockFetch(okRoutes);
		const row = { id: 'r1', symbol: 'AMD' } as WatchlistRow;
		const err = await watchlist.remove(row);
		expect(err).toBeNull();
		expect(calls[0].url).toBe(`${BASE}/simmer/watchlist/AMD`);
		expect(calls[0].init?.method).toBe('DELETE');
	});

	it('expiration pin = PATCH /simmer/watchlist/{symbol} {expiration}', async () => {
		mockFetch(okRoutes);
		const row = { id: 'r1', symbol: 'AMD' } as WatchlistRow;
		const err = await watchlist.pinExpiration(row, '2026-09-18');
		expect(err).toBeNull();
		expect(calls[0].url).toBe(`${BASE}/simmer/watchlist/AMD`);
		expect(calls[0].init?.method).toBe('PATCH');
		expect(JSON.parse(String(calls[0].init?.body))).toEqual({ expiration: '2026-09-18' });
	});
});

describe('entitlement inference from GET /simmer/status', () => {
	const session = { access_token: 'jwt', refresh_token: 'rt' };

	it('200 → entitled (hasSimmer true)', async () => {
		auth.session = { ...session };
		mockFetch(() => res(200, { alive: true }));
		await auth.loadEntitlements();
		expect(auth.toolsEnabled).toEqual(['simmer']);
		expect(auth.hasSimmer).toBe(true);
	});

	it('403 → signed in but not entitled → ProductGate state', async () => {
		auth.session = { ...session };
		mockFetch(() => res(403, { detail: 'simmer is not enabled for this account' }));
		await auth.loadEntitlements();
		expect(auth.toolsEnabled).toEqual([]);
		expect(auth.hasSimmer).toBe(false);
		expect(auth.toolsKnown).toBe(true);
	});

	it('401 (refresh already failed) → session invalidated → signed out', async () => {
		auth.session = { ...session };
		mockFetch(() => res(401, { detail: 'invalid token' }));
		await auth.loadEntitlements();
		expect(auth.session).toBeNull();
		expect(auth.toolsEnabled).toBeNull();
		expect(auth.isFull).toBe(false);
	});
});

describe('401 → refresh-once → replay (api.ts)', () => {
	it('replays with the fresh token when the handler refreshes', async () => {
		let token = 'stale';
		setAuthTokenProvider(() => token);
		setUnauthorizedHandler(async () => {
			token = 'fresh';
			return true;
		});
		mockFetch((_url, init) => {
			const authz = (init?.headers as Record<string, string>)?.Authorization;
			return authz === 'Bearer fresh' ? res(200, { ok: true }) : res(401, { detail: 'expired' });
		});
		await expect(getJSON('/simmer/status')).resolves.toEqual({ ok: true });
		expect(calls).toHaveLength(2);
	});

	it('does NOT try to refresh on a 401 from /auth/* (that 401 IS the answer)', async () => {
		const handler = vi.fn(async () => true);
		setUnauthorizedHandler(handler);
		mockFetch(() => res(401, { detail: 'Invalid login credentials' }));
		await expect(getJSON('/auth/login')).rejects.toThrow('Invalid login credentials');
		expect(handler).not.toHaveBeenCalled();
	});
});

describe('product entitlement carried through auth calls', () => {
	const SESSION = { access_token: 'jwt', refresh_token: 'rt', expires_at: 4102444800 };

	it('signIn sends product:simmer and, on 403, drops to ProductGate with no session', async () => {
		mockFetch(() => res(403, { detail: "Simmer isn't enabled for this account. Contact the operator." }));
		const err = await auth.signIn('pete@b.co', 'secret1');
		expect(err).toBeNull(); // not an inline error — the gate speaks instead
		expect(auth.productDenied).toBe(true);
		expect(auth.session).toBeNull();
		expect(auth.pendingEmail).toBe('pete@b.co');
		expect(JSON.parse(String(calls[0].init?.body))).toEqual({
			email: 'pete@b.co',
			password: 'secret1',
			product: 'simmer'
		});
	});

	it('signIn success clears productDenied and probes entitlements', async () => {
		auth.productDenied = true; // stale from a prior denied attempt
		mockFetch((url, init) => {
			const method = init?.method ?? 'GET';
			if (method === 'POST' && url.endsWith('/auth/login')) return res(200, { session: SESSION });
			return res(200, { alive: true }); // GET /simmer/status
		});
		const err = await auth.signIn('a@b.co', 'secret1');
		expect(err).toBeNull();
		expect(auth.productDenied).toBe(false);
		expect(auth.session?.access_token).toBe('jwt');
	});

	it('signUp sends product:simmer', async () => {
		mockFetch(() => res(200, { session: null, confirmation_required: true }));
		const out = await auth.signUp('new@b.co', 'secret1');
		expect(out.needsConfirmation).toBe(true);
		expect(JSON.parse(String(calls[0].init?.body))).toEqual({
			email: 'new@b.co',
			password: 'secret1',
			product: 'simmer'
		});
	});

	it('refresh sends product:simmer and a 403 signs out into ProductGate', async () => {
		auth.session = { ...SESSION };
		mockFetch(() => res(403, { detail: "Simmer isn't enabled for this account." }));
		const ok = await auth.tryRefresh();
		expect(ok).toBe(false);
		expect(auth.session).toBeNull();
		expect(auth.productDenied).toBe(true);
		expect(calls[0].url).toBe(`${BASE}/auth/refresh`);
		expect(JSON.parse(String(calls[0].init?.body))).toEqual({
			refresh_token: 'rt',
			product: 'simmer'
		});
	});
});

describe('watchlist refresh resilience (empty-pane bug)', () => {
	const rowsBody = (rows: WatchlistRow[], supabase: boolean) =>
		res(200, { watchlist: rows, supabase, write_model: 'api', last_sweep_at: null });
	const aRow = { id: '1', symbol: 'NVDA', expiration: null, active: true } as unknown as WatchlistRow;

	it('keeps the last good roster when the backend read fails (supabase:false)', async () => {
		// First poll succeeds with a row.
		mockFetch((url, init) =>
			(init?.method ?? 'GET') === 'GET' && url.startsWith(`${BASE}/simmer/watchlist`)
				? rowsBody([aRow], true)
				: res(200, { alive: true }));
		await watchlist.refresh();
		expect(watchlist.rows.map((r) => r.symbol)).toEqual(['NVDA']);

		// Next poll: Supabase read failed → 200 with an empty list + supabase:false.
		// The pane must NOT blank; the last roster stays and the backend reads down.
		mockFetch((url, init) =>
			(init?.method ?? 'GET') === 'GET' && url.startsWith(`${BASE}/simmer/watchlist`)
				? rowsBody([], false)
				: res(200, { alive: true }));
		await watchlist.refresh();
		expect(watchlist.rows.map((r) => r.symbol)).toEqual(['NVDA']); // unchanged
		expect(watchlist.backendUp).toBe(false);
	});

	it('clears rows on a genuine empty watchlist (supabase:true)', async () => {
		mockFetch((url, init) =>
			(init?.method ?? 'GET') === 'GET' && url.startsWith(`${BASE}/simmer/watchlist`)
				? rowsBody([aRow], true)
				: res(200, { alive: true }));
		await watchlist.refresh();
		mockFetch((url, init) =>
			(init?.method ?? 'GET') === 'GET' && url.startsWith(`${BASE}/simmer/watchlist`)
				? rowsBody([], true)
				: res(200, { alive: true }));
		await watchlist.refresh();
		expect(watchlist.rows).toEqual([]); // authoritative empty → cleared
		expect(watchlist.backendUp).toBe(true);
	});
});

describe('JWT payload decode (display only)', () => {
	it('decodes base64url payloads', () => {
		const payload = { sub: 'u-1', email: 'a@b.co' };
		const b64 = btoa(JSON.stringify(payload))
			.replace(/\+/g, '-')
			.replace(/\//g, '_')
			.replace(/=+$/, '');
		expect(decodeJwtPayload(`h.${b64}.sig`)).toEqual(payload);
	});
	it('returns null on garbage', () => {
		expect(decodeJwtPayload('not-a-jwt')).toBeNull();
		expect(decodeJwtPayload(null)).toBeNull();
	});
});
