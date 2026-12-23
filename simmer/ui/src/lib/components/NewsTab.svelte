<script lang="ts">
	// The card's "News" tab: what the news listeners heard for this ticker today and
	// the listening-only watch result (spec §18.15). No outer card / header — the parent
	// card owns those. Loads its own data; refreshes every 60 s while the page is
	// visible; the timer is cleared on unmount. Plain text only.
	import {
		dirArrow,
		dirWord,
		emptyLine,
		fmtSeconds,
		getNewsToday,
		hhmmET,
		materialityWord,
		moveAfter,
		paperLine,
		tierLabel,
		type NewsToday
	} from '$lib/news';
	import { errorMessage } from '$lib/api';
	import { safeHref } from '$lib/fmt';

	let {
		symbol,
		readinessWorthy = false,
		onJumpReadiness,
		onData,
		initial = null
	}: {
		symbol: string;
		/** The parent's first read (for its tab dot) — shown at once, not read again. */
		initial?: NewsToday | null;
		readinessWorthy?: boolean;
		onJumpReadiness?: () => void;
		/** Called after each successful read (e.g. the parent's tab dot from has_news). */
		onData?: (d: NewsToday) => void;
	} = $props();

	let data = $state<NewsToday | null>(null);
	let failed = $state(false);
	let loading = $state(false);

	async function load(sym: string) {
		if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
		loading = true;
		try {
			const d = await getNewsToday(sym);
			if (sym === symbol) {
				data = d;
				failed = false;
				onData?.(d);
			}
		} catch (e) {
			if (sym === symbol) {
				failed = true;
				console.warn('news tab:', errorMessage(e));
			}
		} finally {
			loading = false;
		}
	}

	$effect(() => {
		const sym = symbol;
		if (!sym) return;
		const seed = initial && initial.symbol === sym.toUpperCase() ? initial : null;
		data = seed;
		failed = false;
		if (!seed) void load(sym);
		const id = setInterval(() => void load(sym), 60_000);
		const onVis = () => {
			if (document.visibilityState === 'visible') void load(sym);
		};
		document.addEventListener('visibilitychange', onVis);
		return () => {
			clearInterval(id);
			document.removeEventListener('visibilitychange', onVis);
		};
	});

	const empty = $derived(data ? emptyLine(data) : null);
	const earlier = $derived((data?.items ?? []).slice(1, 6));
	const dirClass = (d: string | null | undefined) =>
		d === 'up' ? 'text-emerald-300' : d === 'down' ? 'text-rose-300' : 'text-slate-400';
</script>

<div class="news-tab space-y-3 text-sm">
	{#if failed && !data}
		<p class="text-slate-400">
			Couldn't load the news.
			<button type="button" class="underline hover:text-slate-200" onclick={() => load(symbol)}>Retry</button>
		</p>
	{:else if !data}
		<p class="text-slate-500">{loading ? 'Loading news…' : ''}</p>
	{:else if empty}
		<p class="text-slate-500">{empty}</p>
	{:else}
		{#if data.state === 'closed'}
			<p class="text-[0.7rem] text-slate-500">
				Listening closed{data.opens_at ? ` until ${hhmmET(data.opens_at)}` : ''} — showing today's results.
			</p>
		{/if}

		{#if data.theme.length}
			<div>
				<h4 class="text-[0.65rem] font-bold tracking-wider text-slate-400 uppercase">Today's theme</h4>
				<ul class="mt-1 space-y-0.5">
					{#each data.theme as t, i (i)}
						<li class="flex gap-2 break-words">
							<span class="shrink-0 {dirClass(t.direction)}" title={dirWord(t.direction)}>{dirArrow(t.direction)}</span>
							<span class="min-w-0 text-slate-200">{t.gist}</span>
							{#if t.at}<span class="ml-auto shrink-0 text-[0.65rem] text-slate-500">{hhmmET(t.at)}</span>{/if}
						</li>
					{/each}
				</ul>
			</div>
		{/if}

		{#if data.latest}
			{@const it = data.latest}
			{@const href = safeHref(it.url)}
			<div>
				<h4 class="text-[0.65rem] font-bold tracking-wider text-slate-400 uppercase">Latest</h4>
				<div class="mt-1 flex flex-wrap items-baseline gap-x-2 text-[0.7rem] text-slate-500">
					<span>{hhmmET(it.heard_at)}</span>
					<span>{it.source}</span>
					{#if materialityWord(it.materiality)}<span>{materialityWord(it.materiality)} impact</span>{/if}
				</div>
				<p class="flex gap-2 break-words">
					<span class="shrink-0 {dirClass(it.direction)}" title={dirWord(it.direction)}>{dirArrow(it.direction)}</span>
					<span class="min-w-0 text-slate-200">{it.gist ?? 'News item'}</span>
				</p>
				{#if href}
					<a class="text-[0.7rem] text-blue-400 hover:underline" {href} target="_blank" rel="noopener noreferrer">Read at {it.source} →</a>
				{/if}
			</div>
		{/if}

		{#if data.watch_result}
			{@const w = data.watch_result}
			<div class="rounded border border-slate-700/60 p-2">
				<h4 class="text-[0.65rem] font-bold tracking-wider text-slate-400 uppercase">
					Watch result{#if !w.paper}
						<span class="font-normal normal-case">(listening only — no trade placed)</span>{/if}
				</h4>
				<p class="mt-1">
					<span class={dirClass(w.direction)}>{dirArrow(w.direction)} {dirWord(w.direction)}</span>
					{#if w.tier}<span class="text-slate-300"> · {tierLabel(w.tier)}</span>{/if}
					{#if w.at}<span class="text-slate-500"> · {hhmmET(w.at)}</span>{/if}
					{#if w.count > 1}<span class="text-slate-500"> · {w.count} today</span>{/if}
				</p>
				{#if w.gist}<p class="text-[0.7rem] text-slate-400">{w.gist}{w.source ? ` · ${w.source}` : ''}</p>{/if}
				{#if w.confirm_s != null}
					<p class="text-[0.7rem] text-slate-500">Confirmed {fmtSeconds(w.confirm_s)} after it was heard.</p>
				{/if}
				{#if paperLine(w.paper)}
					<p class="text-[0.7rem] {w.paper?.booked ? 'text-slate-200' : 'text-slate-500'}">{paperLine(w.paper)}</p>
				{/if}
				{#if data.grading}
					{@const g = data.grading}
					<p class="text-[0.7rem] text-slate-400">
						{#if moveAfter(g.fav_pct_10, g.adv_pct_10)}+10 min: {moveAfter(g.fav_pct_10, g.adv_pct_10)}{/if}
						{#if moveAfter(g.fav_pct_20, g.adv_pct_20)}<br />+20 min: {moveAfter(g.fav_pct_20, g.adv_pct_20)}{/if}
					</p>
				{/if}
			</div>
		{/if}

		{#if earlier.length}
			<div>
				<h4 class="text-[0.65rem] font-bold tracking-wider text-slate-400 uppercase">Earlier today</h4>
				<ul class="mt-1 space-y-1">
					{#each earlier as it, i (i)}
						<li class="flex gap-2 break-words">
							<span class="shrink-0 {dirClass(it.direction)}">{dirArrow(it.direction)}</span>
							<span class="min-w-0 text-slate-300">{it.gist ?? 'News item'}<span class="text-slate-500"> · {it.source}</span></span>
							<span class="ml-auto shrink-0 text-[0.65rem] text-slate-500">{hhmmET(it.heard_at)}</span>
						</li>
					{/each}
				</ul>
			</div>
		{/if}
	{/if}

	{#if readinessWorthy && onJumpReadiness}
		<button type="button" class="text-[0.7rem] text-emerald-300 hover:underline" onclick={() => onJumpReadiness?.()}>
			Credit spread worth a look →
		</button>
	{/if}
</div>
