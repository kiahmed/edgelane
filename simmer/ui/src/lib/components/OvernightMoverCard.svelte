<script lang="ts">
	// The card for an RQ ticker. The overnight engine alone owns these for the day, so
	// this is the only opinion shown. It keeps re-reading: the engine re-checks every few
	// minutes and a card that loaded once would sit on the morning's call all day.
	import OvernightPanel from './OvernightPanel.svelte';
	import NewsTab from './NewsTab.svelte';
	import { getNewsToday, type NewsToday } from '$lib/news';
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
	// News tab (spec §18.15): the default when there is material news today, else
	// Overnight. A tab the user picks sticks.
	let tab = $state<'news' | 'overnight'>('overnight');
	let tabPicked = $state(false);
	let newsLit = $state(false);
	let newsFirst = $state<NewsToday | null>(null); // the first read, handed to the tab
	$effect(() => {
		const sym = symbol;
		let live = true;
		void getNewsToday(sym)
			.then((d) => {
				if (!live) return;
				newsFirst = d;
				newsLit = d.has_news;
				if (d.has_news && !tabPicked) tab = 'news';
			})
			.catch(() => {
				/* the tab shows its own read-failed state */
			});
		return () => {
			live = false;
		};
	});
	const pickTab = (t: 'news' | 'overnight') => {
		tab = t;
		tabPicked = true;
	};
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

	<div class="ovn-tabs mb-3">
		<button type="button" class="ovn-tab" class:active={tab === 'news'} onclick={() => pickTab('news')}>
			News<span class="ovn-dot" class:lit={newsLit} aria-hidden="true"></span>
		</button>
		<button type="button" class="ovn-tab" class:active={tab === 'overnight'}
			onclick={() => pickTab('overnight')}>Overnight</button>
	</div>

	{#if tab === 'news'}
		<NewsTab {symbol} initial={newsFirst} onData={(d) => (newsLit = d.has_news)} />
	{:else if data?.pending}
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
	/* Tab strip — the same look as ReadinessCard's .ovn-tabs. */
	.ovn-tabs {
		display: flex;
		gap: 0.25rem;
		border-bottom: 1px solid rgba(100, 116, 139, 0.25);
	}
	.ovn-tab {
		border: none;
		background: transparent;
		padding: 0.3rem 0.6rem;
		font-size: 0.78rem;
		font-weight: 600;
		color: #94a3b8;
		border-bottom: 2px solid transparent;
		cursor: pointer;
	}
	.ovn-tab.active {
		color: #e2e8f0;
		border-bottom-color: #10b981;
	}
	.ovn-dot {
		display: inline-block;
		width: 0.42rem;
		height: 0.42rem;
		margin-left: 0.35rem;
		border-radius: 9999px;
		background: rgba(100, 116, 139, 0.6);
		vertical-align: middle;
	}
	.ovn-dot.lit {
		background: #f59e0b;
		box-shadow: 0 0 6px rgba(245, 158, 11, 0.8);
	}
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
