<script lang="ts">
	// News for one symbol: the one verdict (is there a call today, or not — the only
	// place a direction is shown) and today's material items. Our own one-line gist, the source name and a link out:
	// third-party headlines and post text are never shown here (licensing).
	import { safeHref } from '$lib/fmt';
	import {
		getNewsToday,
		newsVerdict,
		hhmmET,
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

	const verdict = $derived(newsVerdict(news));
	const VERDICT_CLASS: Record<string, string> = {
		up: 'bg-emerald-500/20 text-emerald-200',
		down: 'bg-rose-500/20 text-rose-200',
		checking: 'bg-sky-500/15 text-sky-300',
		none: 'bg-slate-700 text-slate-300'
	};
</script>

<div class="card p-4">
	<div class="mb-3 flex flex-wrap items-center gap-2">
		<h2 class="text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">
			News · {symbol}
		</h2>
		{#if verdict}
			<span class="pill {VERDICT_CLASS[verdict.tone]}" title="Today's verdict for this ticker: a direction is shown only when the stock confirmed the news">
				{verdict.title}
			</span>
		{/if}
	</div>

	{#if verdict}
		{#each verdict.lines as line (line)}
			<p class="mb-2 text-sm text-slate-300">{line}</p>
		{/each}
	{/if}
	{#if loading && !news}
		<p class="text-sm text-slate-400">Loading news…</p>
	{:else if error}
		<p class="text-sm text-rose-300">{error}</p>
	{:else if news && !news.items.length}
		{#if !verdict}<p class="text-sm text-slate-400">{emptyLine(news) ?? 'Nothing material heard yet today.'}</p>{/if}
	{:else if news}
		<div class="space-y-1.5">
			{#each news.items as it, i (`${it.heard_at}-${i}`)}
				<div class="flex items-baseline gap-2 text-sm">
					<span class="min-w-0 flex-1 text-slate-200">{it.gist ?? '(no summary)'}</span>
					{#if safeHref(it.url ?? null)}
						<a
							class="shrink-0 text-[0.65rem] text-slate-400 hover:text-emerald-200 hover:underline"
							href={safeHref(it.url ?? null)}
							target="_blank"
							rel="noopener noreferrer">{it.source} →</a
						>
					{:else}
						<span class="shrink-0 text-[0.65rem] text-slate-400">{it.source}</span>
					{/if}
					<span class="shrink-0 text-[0.65rem] text-slate-400">{hhmmET(it.heard_at)}</span>
				</div>
			{/each}
		</div>
	{/if}
</div>
