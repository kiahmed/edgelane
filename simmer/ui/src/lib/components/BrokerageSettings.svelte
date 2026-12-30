<script lang="ts">
	// Brokerage tab (spec §10): the paper account, and the ONE live account (or none).
	// While the live account's connection test is green, every credit spread the paper
	// account opens — in the view your settings choose (with market bias when today's bias
	// is on) — is also placed there for real, 1 contract, and closed when paper closes it.
	import { getJSON, postJSON, errorMessage } from '$lib/api';
	import { toast } from '$lib/stores/toast.svelte';
	import { NEWS_EXITS, STRUCTURE_LABEL, parseExitPct, strikes, usd, type PaperAccount } from '$lib/paper';
	import {
		GROUP_LABEL,
		ORDER_STATUS,
		TEST_LABEL,
		grouped,
		trading,
		type LiveSelected,
		type LiveState
	} from '$lib/live';

	let { account, onchange }: { account: PaperAccount; onchange: (a: PaperAccount) => void } = $props();
	let saving = $state(false);
	let live = $state<LiveState | null>(null);
	let liveError = $state<string | null>(null);
	let busy = $state(false);
	let testing = $state(false);
	let adding = $state(false);
	let form = $state({
		broker: 'tradier' as 'tradier' | 'webull',
		tradier_token: '',
		tradier_account_id: '',
		tradier_env: 'production' as 'production' | 'sandbox',
		webull_app_key: '',
		webull_app_secret: ''
	});

	async function loadLive() {
		try {
			live = await getJSON<LiveState>('/simmer/live');
			liveError = null;
		} catch (e) {
			liveError = errorMessage(e);
		}
	}

	$effect(() => {
		void loadLive();
		const id = setInterval(loadLive, 60_000);
		return () => clearInterval(id);
	});

	async function savePaper(on: boolean): Promise<boolean> {
		saving = true;
		try {
			await postJSON('/simmer/paper/account', { paper_enabled: on });
			onchange({ ...account, paper_enabled: on });
			toast(on ? 'Paper account on' : 'Paper account off');
			return true;
		} catch (e) {
			toast(errorMessage(e));
			return false;
		} finally {
			saving = false;
		}
	}

	// News trades' exits (% of the premium); blank = the default
	let exitsSaving = $state(false);
	let exitsRev = $state(0);
	async function saveExit(which: 'sl' | 'tp', raw: string) {
		const key = which === 'sl' ? 'watchlist_sl_pct' : 'watchlist_tp_pct';
		const r = parseExitPct(raw, which);
		if (!r.ok) {
			toast(r.error);
			exitsRev++;
			return;
		}
		if ((account[key] ?? null) === r.value) return;
		exitsSaving = true;
		try {
			await postJSON('/simmer/paper/account', { [key]: r.value });
			onchange({ ...account, [key]: r.value });
			toast(
				`News trades ${which === 'sl' ? 'stop loss' : 'take profit'}: ${r.value ?? NEWS_EXITS[which].default}%` +
					(r.value == null ? ' (default)' : '')
			);
		} catch (e) {
			toast(errorMessage(e));
			exitsRev++;
		} finally {
			exitsSaving = false;
		}
	}

	let rev = $state(0); // bumped when a save fails: the inputs are rebuilt from saved state

	async function pick(key: string | null) {
		if (!live || busy) return;
		busy = true;
		try {
			const res = await postJSON<{ selected: LiveSelected | null }>('/simmer/live/select', { key });
			live = { ...live, selected: res.selected };
			toast(res.selected ? `${res.selected.label} picked — test the connection` : 'Live trading off');
		} catch (e) {
			rev++; // rebuild the radios from the saved pick (a checked input keeps its own state)
			toast(errorMessage(e));
		} finally {
			busy = false;
		}
	}

	async function setRqOnly(on: boolean) {
		if (!live || busy) return;
		busy = true;
		try {
			const res = await postJSON<{ rq_only: boolean }>('/simmer/live/rq-only', { on });
			live = { ...live, rq_only: res.rq_only };
			toast(res.rq_only ? 'Live copies RQ trades only' : 'Live also copies the watchlist news trades');
		} catch (e) {
			rev++; // rebuild the box from the saved setting
			toast(errorMessage(e));
		} finally {
			busy = false;
		}
	}

	async function test() {
		if (!live) return;
		testing = true;
		try {
			const res = await postJSON<{ selected: LiveSelected | null }>('/simmer/live/test', {});
			live = { ...live, selected: res.selected };
			toast(res.selected ? TEST_LABEL[res.selected.test_status] : 'Tested');
		} catch (e) {
			toast(errorMessage(e));
		} finally {
			testing = false;
		}
	}

	async function addBroker() {
		if (!live) return;
		busy = true;
		try {
			const body =
				form.broker === 'tradier'
					? {
							broker: 'tradier',
							tradier_token: form.tradier_token,
							tradier_account_id: form.tradier_account_id || null,
							tradier_env: form.tradier_env
						}
					: { broker: 'webull', webull_app_key: form.webull_app_key, webull_app_secret: form.webull_app_secret };
			const res = await postJSON<{ options: LiveState['options'] }>('/simmer/live/brokers', body);
			live = { ...live, options: res.options };
			adding = false;
			form.tradier_token = form.webull_app_key = form.webull_app_secret = form.tradier_account_id = '';
			toast('Broker added — pick it below, then test it');
		} catch (e) {
			toast(errorMessage(e));
		} finally {
			busy = false;
		}
	}

	async function connect(reconnect: string | null = null) {
		busy = true;
		try {
			const res = await postJSON<{ url: string }>('/simmer/live/connect', reconnect ? { reconnect } : {});
			window.location.href = res.url;
		} catch (e) {
			toast(errorMessage(e));
			busy = false;
		}
	}

	const badge = (s: LiveSelected['test_status']) =>
		s === 'ok'
			? 'border-emerald-500/50 bg-emerald-500/10 text-emerald-300'
			: s === 'failed'
				? 'border-rose-500/50 bg-rose-500/10 text-rose-300'
				: 'border-amber-500/40 bg-amber-500/10 text-amber-200';
	const spread = (o: {
		symbol: string;
		structure: string;
		short_strike: number | null;
		long_strike: number;
	}) => `${o.symbol} ${STRUCTURE_LABEL[o.structure] ?? o.structure} ${strikes(o)}`;
</script>

<div class="space-y-4">
	<div class="card p-4">
		<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Paper account</h2>
		<p class="mb-3 text-[0.72rem] text-slate-400">
			Trades every overnight-mover signal, and confirmed news moves on your watchlist, with $10,000 of play money. It keeps running next to a live
			account. Live trades copy the paper account's trades, so turning paper off also stops new live
			entries.
		</p>
		<label class="toggle-row cursor-pointer">
			<span>Use the paper account</span>
			<input
				type="checkbox"
				checked={account.paper_enabled}
				disabled={saving}
				onchange={async (e) => {
					const box = e.currentTarget as HTMLInputElement;
					if (!(await savePaper(box.checked))) box.checked = account.paper_enabled;
				}}
			/>
		</label>
		{#key exitsRev}
			<div class="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
				<label class="exit-row">
					<span>News trades: stop loss %</span>
					<input
						type="number"
						inputmode="decimal"
						min={NEWS_EXITS.sl.min}
						max={NEWS_EXITS.sl.max}
						step="1"
						placeholder={String(NEWS_EXITS.sl.default)}
						value={account.watchlist_sl_pct ?? ''}
						disabled={exitsSaving}
						onchange={(e) => saveExit('sl', (e.currentTarget as HTMLInputElement).value)}
					/>
				</label>
				<label class="exit-row">
					<span>News trades: take profit %</span>
					<input
						type="number"
						inputmode="decimal"
						min={NEWS_EXITS.tp.min}
						max={NEWS_EXITS.tp.max}
						step="1"
						placeholder={String(NEWS_EXITS.tp.default)}
						value={account.watchlist_tp_pct ?? ''}
						disabled={exitsSaving}
						onchange={(e) => saveExit('tp', (e.currentTarget as HTMLInputElement).value)}
					/>
				</label>
			</div>
		{/key}
		<p class="mt-1.5 text-[0.68rem] text-slate-400">
			News trades buy one call or put when breaking news on a watchlist ticker is confirmed, and sell at
			these % of the premium paid (blank = {NEWS_EXITS.sl.default}% / {NEWS_EXITS.tp.default}%), or at
			3:55 PM ET at the latest. Overnight-mover trades are not affected. Confirmed-move trades (a sharp
			move the stock and its options both confirmed, with no strong news behind it) always use
			{NEWS_EXITS.sl.default}% / {NEWS_EXITS.tp.default}%, whatever is set here, and are paper only.
		</p>
	</div>

	<div class="card p-4">
		<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Live account</h2>
		<p class="mb-3 text-[0.72rem] text-slate-400">
			Pick one account, or none. After its connection test turns green, your paper account's trades are
			also placed there for real — 1 contract, following your settings (with your market bias when it's
			on) — and closed when the paper trade closes, by 3:55 PM at the latest.
		</p>

		{#if liveError && !live}
			<p class="text-sm text-rose-300">{liveError}</p>
		{:else if !live}
			<p class="text-sm text-slate-400">Loading brokers…</p>
		{:else}
			{#if !live.live_orders_on}
				<p class="mb-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-2 text-[0.72rem] text-amber-200">
					Live orders are switched off on the server. You can pick and test an account; nothing is sent.
				</p>
			{/if}

			{#if live.selected}
				<div class="mb-4 flex flex-wrap items-center gap-2 rounded-lg border border-slate-700/50 p-3">
					<span class="font-semibold text-slate-100">{live.selected.label}</span>
					<span class="rounded-full border px-2 py-0.5 text-[0.65rem] font-semibold {badge(live.selected.test_status)}">
						{TEST_LABEL[live.selected.test_status]}
					</span>
					<button type="button" class="btn ml-auto" disabled={testing || busy} onclick={test}>
						{testing ? 'Testing…' : 'Test connection'}
					</button>
					{#if live.selected.test_detail}
						<p class="w-full text-[0.7rem] text-slate-400">{live.selected.test_detail}</p>
					{/if}
					<p
						class="w-full text-[0.7rem] {trading(live, account.paper_enabled)
							? 'text-emerald-300'
							: 'text-slate-400'}"
					>
						{trading(live, account.paper_enabled)
							? live.rq_only
								? 'Trading live: new RQ credit spreads are placed on this account.'
								: 'Trading live: new overnight-mover and watchlist news trades are placed on this account. Confirmed-move trades stay paper only.'
							: !account.paper_enabled
								? 'Paused: live copies the paper account, and paper is off. Turn paper on to trade live.'
								: !live.live_orders_on
									? 'Not trading live: live orders are switched off on the server.'
									: 'Not trading live yet: the connection test has to be green.'}
					</p>
				</div>
			{/if}

			{#key rev}
			<div class="space-y-3">
				<label class="flex cursor-pointer items-center gap-2 text-[0.8rem] text-slate-300">
					<input type="radio" name="live" checked={!live.selected} disabled={busy || testing} onchange={() => pick(null)} />
					None — paper only
				</label>
				{#each grouped(live.options) as [group, list] (group)}
					<div>
						<div class="mb-1 text-[0.62rem] font-bold tracking-wider text-slate-400 uppercase">
							{GROUP_LABEL[group]}
						</div>
						{#each list as o (o.key)}
							<label
								class="flex items-center gap-2 py-1 text-[0.8rem] {o.can_trade
									? 'cursor-pointer text-slate-200'
									: 'text-slate-400'}"
							>
								<input
									type="radio"
									name="live"
									checked={live.selected?.key === o.key}
									disabled={busy || testing || o.key === 'st:error'}
									onchange={() => pick(o.key)}
								/>
								<span class="font-semibold">{o.label}</span>
								<span class="text-[0.7rem] text-slate-400">{o.detail}</span>
								{#if o.reconnect}
									<button
										type="button"
										class="btn ml-auto !px-2 !py-0.5 text-[0.68rem]"
										disabled={busy}
										onclick={(e) => {
											e.preventDefault();
											connect(o.reconnect ?? null);
										}}>Reconnect</button
									>
								{/if}
							</label>
						{/each}
					</div>
				{/each}
			</div>

			<label class="mt-4 flex cursor-pointer items-start gap-2 text-[0.8rem] text-slate-300">
				<input
					type="checkbox"
					class="mt-0.5"
					checked={live.rq_only}
					disabled={busy || testing}
					onchange={(e) => setRqOnly(e.currentTarget.checked)}
				/>
				<span>
					<span class="font-semibold text-slate-200">RQ tickers only</span>
					<span class="block text-[0.7rem] text-slate-400">
						On: live copies only the overnight-mover (RQ) credit spreads. Off: live also copies the watchlist
						news trades, credit or debit (long calls/puts, debit spreads). Paper takes them all
						either way. Confirmed-move trades are paper only — never sent to your broker.
					</span>
				</span>
			</label>
			{/key}

			<div class="mt-4 flex flex-wrap gap-2">
				<button type="button" class="btn" disabled={busy} onclick={() => (adding = true)}>
					Add a new broker
				</button>
				{#if live.snaptrade.configured}
					<button type="button" class="btn" disabled={busy} onclick={() => connect()}>Connect another broker</button>
				{/if}
			</div>
			{#if live.snaptrade.configured}
				<p class="mt-2 text-[0.68rem] text-slate-400">
					"Connect another broker" opens SnapTrade's secure sign-in (E*TRADE, Schwab, Webull and more). Your
					broker password never reaches Simmer.
				</p>
			{/if}
		{/if}
	</div>

	{#if live && live.orders.length}
		<div class="card overflow-x-auto p-4">
			<h2 class="mb-2 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Live orders</h2>
			<table class="w-full text-left text-[0.74rem]">
				<thead class="text-slate-400">
					<tr>
						<th class="py-1 pr-3">Day</th>
						<th class="pr-3">Spread</th>
						<th class="pr-3">Account</th>
						<th class="pr-3">Status</th>
						<th class="pr-3 text-right">Credit</th>
						<th class="pr-3 text-right">Exit</th>
						<th class="text-right">P&amp;L</th>
					</tr>
				</thead>
				<tbody>
					{#each live.orders as o (o.id)}
						<tr class="border-t border-slate-800/70" title={o.error ?? ''}>
							<td class="py-1 pr-3 text-slate-400">{o.session_date}</td>
							<td class="pr-3 text-slate-200">{spread(o)}</td>
							<td class="pr-3 text-slate-400">{o.label}</td>
							<td class="pr-3 {o.status === 'failed' ? 'text-rose-300' : 'text-slate-300'}">
								{ORDER_STATUS[o.status]}{o.error && o.status !== 'closed' ? ' ⓘ' : ''}
							</td>
							<td class="pr-3 text-right">{(o.open_fill ?? o.open_limit)?.toFixed(2) ?? '—'}</td>
							<td class="pr-3 text-right">{o.close_fill?.toFixed(2) ?? '—'}</td>
							<td class="text-right {o.pnl == null ? '' : o.pnl >= 0 ? 'text-emerald-300' : 'text-rose-300'}">
								{o.pnl == null ? '—' : usd(o.pnl, true)}
							</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
	{/if}
</div>

<div class="modal-mask" class:show={adding} role="presentation" onclick={(e) => e.target === e.currentTarget && (adding = false)}>
	<div class="modal-card space-y-3" role="dialog" aria-modal="true" aria-label="Add a new broker">
		<h3>Add a new broker</h3>
		<p class="text-[0.72rem] text-slate-400">
			Saved encrypted. It's added to your brokers below; pick it, then test the connection.
		</p>
		<div>
			<label for="nb-broker">Broker</label>
			<select id="nb-broker" bind:value={form.broker}>
				<option value="tradier">Tradier</option>
				<option value="webull">Webull</option>
			</select>
		</div>
		{#if form.broker === 'tradier'}
			<div>
				<label for="nb-token">Access token</label>
				<input id="nb-token" type="password" autocomplete="off" bind:value={form.tradier_token} />
			</div>
			<div>
				<label for="nb-acct">Account number (optional)</label>
				<input id="nb-acct" autocomplete="off" bind:value={form.tradier_account_id} />
			</div>
			<div>
				<label for="nb-env">Environment</label>
				<select id="nb-env" bind:value={form.tradier_env}>
					<option value="production">Production (real money)</option>
					<option value="sandbox">Sandbox (paper)</option>
				</select>
			</div>
		{:else}
			<div>
				<label for="nb-key">App key</label>
				<input id="nb-key" type="password" autocomplete="off" bind:value={form.webull_app_key} />
			</div>
			<div>
				<label for="nb-secret">App secret</label>
				<input id="nb-secret" type="password" autocomplete="off" bind:value={form.webull_app_secret} />
			</div>
			<p class="text-[0.68rem] text-amber-200">Webull can be saved and tested; live orders on Webull aren't supported yet.</p>
		{/if}
		<div class="flex justify-end gap-2 pt-1">
			<button type="button" class="btn" onclick={() => (adding = false)}>Cancel</button>
			<button type="button" class="btn btn-primary" disabled={busy} onclick={addBroker}>Save</button>
		</div>
	</div>
</div>

<style>
	.exit-row {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 0.5rem;
		font-size: 0.78rem;
		color: #cbd5e1;
	}
	.exit-row input {
		width: 5rem;
		background: #0f172a;
		border: 1px solid rgba(120, 140, 170, 0.3);
		border-radius: 6px;
		padding: 0.2rem 0.4rem;
		font-size: 0.78rem;
		color: #e2e8f0;
		text-align: right;
	}
</style>
