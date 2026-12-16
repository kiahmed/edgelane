<script lang="ts">
	// The card for an RQ ticker. The overnight engine alone owns these for the day, so
	// this is the only opinion shown. It keeps re-reading: the engine re-checks every few
	// minutes and a card that loaded once would sit on the morning's call all day.
	import OvernightPanel from './OvernightPanel.svelte';
	import { getJSON } from '$lib/api';
	import { resolve } from '$app/paths';
	import { isPreMarketET } from '$lib/fmt';
	import type { OvernightData } from '$lib/types';

	let { symbol, expiration = null }: { symbol: string; expiration?: string | null } = $props();

	let data = $state<OvernightData | null>(null);
	const REFRESH_MS = 60_000;
	$effect(() => {
		const url = `/simmer/overnight/${encodeURIComponent(symbol)}`;
		let live = true;
		const load = () =>
			getJSON<{ data: OvernightData }>(url)
				.then((r) => {
					if (live) data = r?.data ?? null;
				})
				.catch(() => {
					/* keep the last good read; its "as of" time shows the age */
				});
		void load();
		const id = setInterval(() => {
			if (!document.hidden) void load();
		}, REFRESH_MS);
		return () => {
			live = false;
			clearInterval(id);
		};
	});
	const shownExp = $derived(data?.expiration ?? expiration);
	const preMarket = $derived(isPreMarketET());
</script>

<div class="card p-4">
	<div class="mb-2 flex flex-wrap items-center gap-2">
		<span class="font-bold text-slate-200">{symbol}</span>
		<span class="badge-thin">RQ</span>
		{#if preMarket}<span class="badge-premarket" title="US pre-market — updates at the open">pre-market</span>{/if}
		{#if shownExp}<span class="text-xs text-slate-500">{shownExp}</span>{/if}
		<span class="ml-auto text-[0.68rem] text-slate-500">overnight mover · re-checked through the day</span>
	</div>

	{#if data?.pending}
		<div class="text-sm text-slate-400">
			{#if data.dir && data.gap != null}
				<span class="font-semibold {data.dir === 'up' ? 'text-emerald-400' : 'text-rose-400'}">
					{data.dir === 'up' ? '▲' : '▼'} {(Math.abs(data.gap) * 100).toFixed(1)}%
				</span>
				overnight{data.crowd ? ` · ${data.crowd.replace(/_/g, ' ')}` : ''}.
			{/if}
			<span class="text-slate-500">Evaluates at the open once quotes go live.</span>
		</div>
		{#if data.thesis}<div class="mt-1 text-xs text-slate-500">{data.thesis}</div>{/if}
	{:else if data?.active}
		<OvernightPanel {data} />
	{:else}
		<div class="text-sm text-slate-500">
			Overnight baseline captured — waiting for the open to evaluate.
		</div>
	{/if}

	<div class="mt-3 text-right">
		<a
			class="text-xs text-blue-400 hover:underline"
			href={resolve(`/news/${symbol}`)}>news &amp; sentiment for {symbol} →</a
		>
	</div>
</div>

<style>
	.badge-premarket {
		font-size: 0.6rem;
		font-weight: 700;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: #fbbf24;
		background: rgba(245, 158, 11, 0.15);
		border-radius: 0.3rem;
		padding: 0.1rem 0.4rem;
	}
</style>
