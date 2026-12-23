<script lang="ts">
	// News + sentiment for one symbol: the news listeners' day signal — the same
	// read the credit-readiness board scores with (spec §18.17) — plus today's
	// material items. Our own one-line gist, the source name and a link out:
	// third-party headlines and post text are never shown here (licensing).
	import { safeHref } from '$lib/fmt';
	import {
		getNewsToday,
		signalLabel,
		fmtSentiment,
		dirArrow,
		hhmmET,
		tierLabel,
		emptyLine,
		type NewsToday
	} from '$lib/news';

	let { symbol }: { symbol: string } = $props();

	let news = $state<NewsToday | null>(null);
	let error = $state<string | null>(null);
	let loading = $state(false);

	$effect(() => {
		if (!symbol) return;
		loading = true;
		error = null;
		getNewsToday(symbol)
			.then((r) => (news = r))
			.catch((e) => (error = e instanceof Error ? e.message : String(e)))
			.finally(() => (loading = false));
	});

	const sig = $derived(news?.signal ?? null);
	const sigClass = $derived.by(() => {
		const s = sig?.sentiment;
		if (!sig || s == null || sig.state === 'none') return 'bg-slate-700 text-slate-300';
		return s > 0.15
			? 'bg-emerald-500/20 text-emerald-200'
			: s < -0.15
				? 'bg-rose-500/20 text-rose-200'
				: 'bg-slate-500/20 text-slate-200';
	});
	const dirClass = (d: string | null) =>
		d === 'up' ? 'text-emerald-300' : d === 'down' ? 'text-rose-300' : 'text-slate-400';
</script>

<div class="card p-4">
	<div class="mb-3 flex flex-wrap items-center gap-2">
		<h2 class="text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">
			News & Sentiment · {symbol}
		</h2>
		{#if news}
			<span class="pill {sigClass}" title="Today's news read for this ticker — what credit readiness scores with">
				{signalLabel(sig)}
			</span>
			{#if sig && sig.sentiment != null && sig.state !== 'none'}
				<span class="pill bg-slate-700 text-slate-300" title="Net sentiment of today's material news (−1 … +1); confirmed moves weigh most">
					sentiment {fmtSentiment(sig.sentiment)}
				</span>
			{/if}
			{#if sig?.confirmed && sig.tier}
				<span class="pill bg-sky-500/15 text-sky-300" title="How the stock confirmed it">{tierLabel(sig.tier)}</span>
			{/if}
		{/if}
	</div>

	{#if loading && !news}
		<p class="text-sm text-slate-500">Loading news…</p>
	{:else if error}
		<p class="text-sm text-rose-300">{error}</p>
	{:else if news && !news.items.length}
		<p class="text-sm text-slate-500">{emptyLine(news) ?? 'Nothing material heard yet today.'}</p>
	{:else if news}
		<div class="space-y-1.5">
			{#each news.items as it, i (`${it.heard_at}-${i}`)}
				<div class="flex items-baseline gap-2 text-sm">
					<span class="shrink-0 w-4 {dirClass(it.direction)}">{dirArrow(it.direction)}</span>
					<span class="min-w-0 flex-1 text-slate-200">{it.gist ?? '(no summary)'}</span>
					{#if safeHref(it.url ?? null)}
						<a
							class="shrink-0 text-[0.65rem] text-slate-400 hover:text-emerald-200 hover:underline"
							href={safeHref(it.url ?? null)}
							target="_blank"
							rel="noopener noreferrer">{it.source} →</a
						>
					{:else}
						<span class="shrink-0 text-[0.65rem] text-slate-500">{it.source}</span>
					{/if}
					<span class="shrink-0 text-[0.65rem] text-slate-600">{hhmmET(it.heard_at)}</span>
				</div>
			{/each}
		</div>
	{/if}
</div>
