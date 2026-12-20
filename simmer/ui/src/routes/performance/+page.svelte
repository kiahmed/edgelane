<script lang="ts">
	// Performance tab: the paper account that trades every Path B signal, and the
	// Brokerage tab — the one live account that copies those trades (spec §10).
	import { page } from '$app/state';
	import PaperAccountView from '$lib/components/PaperAccountView.svelte';
	import BrokerageSettings from '$lib/components/BrokerageSettings.svelte';
	import { getJSON, errorMessage } from '$lib/api';
	import type { BiasDay, PaperAccount, PaperCarried, PaperTrade } from '$lib/paper';

	// ?tab=brokerage: back from SnapTrade's broker sign-in
	let tab = $state<'paper' | 'brokerage'>(
		page.url.searchParams.get('tab') === 'brokerage' ? 'brokerage' : 'paper'
	);
	let account = $state<PaperAccount | null>(null);
	let trades = $state<PaperTrade[]>([]);
	let carried = $state<PaperCarried[]>([]);
	let biasDays = $state<BiasDay[]>([]);
	let error = $state<string | null>(null);
	let loading = $state(true);

	async function load() {
		try {
			const res = await getJSON<{
				account: PaperAccount;
				trades: PaperTrade[];
				carried?: PaperCarried[];
				bias_days?: BiasDay[];
			}>('/simmer/paper');
			account = res.account;
			trades = res.trades ?? [];
			carried = res.carried ?? [];
			biasDays = res.bias_days ?? [];
			error = null;
		} catch (e) {
			error = errorMessage(e);
		} finally {
			loading = false;
		}
	}

	$effect(() => {
		void load();
		const id = setInterval(load, 60_000); // positions open and close during the day
		return () => clearInterval(id);
	});
</script>

<div class="mb-4 flex gap-1">
	<button type="button" class="sub-tab" class:active={tab === 'paper'} onclick={() => (tab = 'paper')}>
		Paper account
	</button>
	<button
		type="button"
		class="sub-tab"
		class:active={tab === 'brokerage'}
		onclick={() => (tab = 'brokerage')}>Brokerage</button
	>
</div>

{#if loading && !account}
	<p class="text-sm text-slate-500">Loading your account…</p>
{:else if error && !account}
	<p class="text-sm text-rose-300">{error}</p>
{:else if account}
	{#if tab === 'paper'}
		<PaperAccountView {account} {trades} {carried} {biasDays} />
	{:else}
		<BrokerageSettings {account} onchange={(a) => (account = a)} />
	{/if}
{/if}

<style>
	.sub-tab {
		padding: 0.35rem 0.85rem;
		border-radius: 999px;
		border: 1px solid rgba(120, 140, 170, 0.3);
		font-size: 0.74rem;
		font-weight: 600;
		color: #94a3b8;
	}
	.sub-tab:hover {
		color: #cbd5e1;
	}
	.sub-tab.active {
		color: #bbf7d0;
		border-color: rgba(34, 197, 94, 0.45);
		background: rgba(34, 197, 94, 0.14);
	}
</style>
