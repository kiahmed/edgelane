<script lang="ts">
	// The card's "News" tab: what the news listeners heard for this ticker today, the
	// decision path each item took (heard → … → trade), why it stopped or how it was
	// confirmed, and the price around it (spec §18.15). No outer card / header — the
	// parent card owns those. Loads its own data; refreshes every 60 s while the page
	// is visible; the timer is cleared on unmount. Plain text only (no third-party
	// text: our gist, the source name and a link).
	import {
		dirArrow,
		dirWord,
		emptyLine,
		fmtSeconds,
		getNewsToday,
		heardMeta,
		heardPill,
		hhmmET,
		LEGEND,
		listeningPill,
		moveAfter,
		paperLine,
		paperPill,
		sentimentPill,
		sourcesPill,
		STATE_WORD,
		tierLabel,
		type NewsToday,
		type NodeState,
		type RichItem,
		spikesLine
	} from '$lib/news';
	import { errorMessage } from '$lib/api';
	import { safeHref } from '$lib/fmt';
	import NewsPath from './NewsPath.svelte';
	import NewsChart from './NewsChart.svelte';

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
	let openRow = $state<number | null>(null);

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
		openRow = null;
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
	/** Nothing to show at all (excluded / off / not watched with no news). */
	const blank = $derived(
		!!data && !!empty && (data.state === 'excluded' || data.state === 'off' || data.state === 'not_watched')
	);
	const earlier = $derived((data?.earlier ?? []).slice(0, 8));
	const spikes = $derived(spikesLine(data?.volume_spikes));
	const live = $derived(data ? listeningPill(data) : null);
	const sent = $derived(sentimentPill(data?.signal));
	const dirClass = (d: string | null | undefined) =>
		d === 'up' ? 'text-[#86efac]' : d === 'down' ? 'text-[#fca5a5]' : 'text-[#94a3b8]';
	const DOT: Record<NodeState, string> = {
		passed: 'bg-[#22c55e]',
		stopped: 'bg-[#ef4444]',
		neutral: 'bg-[#f59e0b]',
		checking: 'bg-[#3b82f6]',
		not_reached: 'bg-[#334155]'
	};
	const SUMMARY_BOX: Record<string, string> = {
		stopped: 'bg-[#1c1410] border-[#3b2a1a]',
		confirmed: 'bg-[#052e1a] border-[#14532d]',
		checking: 'bg-[#0c1a33] border-[#1e3a8a]',
		neutral: 'bg-[#1c1410] border-[#3b2a1a]'
	};
	const SUMMARY_MARK: Record<string, string> = {
		stopped: 'text-[#fbbf24]',
		confirmed: 'text-[#22c55e]',
		checking: 'text-[#60a5fa]',
		neutral: 'text-[#f59e0b]'
	};
	const pill = 'rounded-full px-2.5 py-1 text-xs';
</script>

{#snippet detail(it: RichItem, big: boolean)}
	{@const href = safeHref(it.url)}
	<div class="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
		<span class="text-xs text-[#94a3b8]">{heardMeta(it)}</span>
		<span class="flex-1"></span>
		{#if href}
			<a class="text-xs text-[#93c5fd] hover:text-[#bfdbfe]" {href} target="_blank" rel="noopener noreferrer"
				>Read at {it.source.split(' · ')[0]} →</a
			>
		{/if}
	</div>
	{#if big}
		<p class="flex gap-2 text-[15px] leading-snug font-semibold break-words">
			<span class="shrink-0 {dirClass(it.direction)}" title={dirWord(it.direction)}>{dirArrow(it.direction)}</span>
			<span class="min-w-0 text-[#e5e7eb]">{it.gist ?? 'News item'}</span>
		</p>
	{/if}
	{#if it.path?.length}
		<NewsPath path={it.path} />
	{/if}
	{#if it.summary}
		{@const s = it.summary}
		<div class="flex items-start gap-2.5 rounded-[10px] border px-3 py-2.5 {SUMMARY_BOX[s.tone] ?? SUMMARY_BOX.neutral}">
			<span class="text-lg leading-none {SUMMARY_MARK[s.tone] ?? SUMMARY_MARK.neutral}" aria-hidden="true">■</span>
			<p class="text-[13px] leading-snug text-[#e5e7eb]">
				{#if s.tone === 'stopped' && s.at}Stopped at <b>{s.at}</b>{': '}{/if}{#if s.tone === 'checking' && s.at}Checking <b>{s.at}</b>{': '}{/if}{s.text}
			</p>
		</div>
	{/if}
	{#if it.paper?.booked}
		<p class="text-xs text-[#e5e7eb]">
			<span class="rounded-full bg-[#052e1a] px-2 py-0.5 text-[#86efac]">{paperLine(it.paper)}</span>
		</p>
	{/if}
	{#if it.chart}
		<NewsChart chart={it.chart} {symbol} />
	{/if}
{/snippet}

<div class="news-tab flex flex-col gap-4 text-sm text-[#e5e7eb]">
	{#if failed && !data}
		<p class="text-[#94a3b8]">
			Couldn't load the news.
			<button type="button" class="underline hover:text-[#e5e7eb]" onclick={() => load(symbol)}>Retry</button>
		</p>
	{:else if !data}
		<p class="text-[#94a3b8]">{loading ? 'Loading news…' : ''}</p>
	{:else if blank}
		<p class="text-[#94a3b8]">{empty}</p>
	{:else}
		<!-- status pills -->
		<div class="flex flex-wrap gap-2">
			{#if live}
				<span
					class="{pill} flex items-center gap-1.5 {live.tone === 'on'
						? 'bg-[#052e1a] text-[#86efac]'
						: 'bg-[#1e293b] text-[#94a3b8]'}"
					title={live.title}
				>
					<span class="inline-block h-[7px] w-[7px] rounded-full {live.tone === 'on' ? 'bg-[#22c55e]' : 'bg-[#64748b]'}"
					></span>{live.text}
				</span>
			{/if}
			{#if sourcesPill(data.pills?.sources)}
				<span class="{pill} bg-[#1e293b] text-[#cbd5e1]" title="What listens for this ticker"
					>{sourcesPill(data.pills?.sources)}</span
				>
			{/if}
			{#if heardPill(data.pills)}
				<span class="{pill} bg-[#1e293b] text-[#cbd5e1]" title="Items heard today: material / all"
					>{heardPill(data.pills)}</span
				>
			{/if}
			{#if sent}
				<span
					class="{pill} {sent.tone === 'down'
						? 'bg-[#3b1111] text-[#fca5a5]'
						: sent.tone === 'up'
							? 'bg-[#052e1a] text-[#86efac]'
							: 'bg-[#1e293b] text-[#cbd5e1]'}"
					title="Today's net news sentiment, −1 to +1">{sent.text}</span
				>
			{/if}
			{#if paperPill(data.pills)}
				<span class="{pill} bg-[#1e293b] text-[#cbd5e1]" title="Paper trades booked on this ticker today, from news or from a confirmed move"
					>{paperPill(data.pills)}</span
				>
			{/if}
		</div>

		{#if empty}
			<p class="text-[#94a3b8]">{empty}</p>
		{/if}

		{#if data.latest}
			<div class="flex flex-col gap-3 rounded-xl border border-[#1f2937] bg-[#0f172a] px-4 py-3.5">
				{@render detail(data.latest, true)}
			</div>
		{/if}

		{#if data.watch_result && data.watch_result.gist !== data.latest?.gist}
			{@const w = data.watch_result}
			<div class="rounded-lg border border-[#1f2937] px-3 py-2 text-xs text-[#cbd5e1]">
				<span class="font-semibold text-[#e5e7eb]">Confirmed today:</span>
				<span class={dirClass(w.direction)}>{dirArrow(w.direction)} {dirWord(w.direction)}</span>
				{#if w.tier}· {tierLabel(w.tier)}{/if}
				{#if w.at}· {hhmmET(w.at)}{/if}
				{#if w.count > 1}· {w.count} today{/if}
				{#if w.confirm_s != null}· in {fmtSeconds(w.confirm_s)}{/if}
				{#if paperLine(w.paper)}<br /><span class="text-[#94a3b8]">{paperLine(w.paper)}</span>{/if}
				{#if data.grading && moveAfter(data.grading.fav_pct_20, data.grading.adv_pct_20)}
					<br /><span class="text-[#94a3b8]">+20 min: {moveAfter(data.grading.fav_pct_20, data.grading.adv_pct_20)}</span>
				{/if}
			</div>
		{/if}

		{#if earlier.length}
			<div class="flex flex-col gap-2">
				<h4 class="text-xs tracking-[.06em] text-[#94a3b8] uppercase">Earlier today</h4>
				{#each earlier as it, i (i)}
					<div class="rounded-lg bg-[#0f172a]">
						<button
							type="button"
							class="flex w-full flex-wrap items-center gap-x-3 gap-y-1 rounded-lg px-2.5 py-2 text-left hover:bg-[#131d33] sm:flex-nowrap"
							aria-expanded={openRow === i}
							title={it.summary?.text ?? ''}
							onclick={() => (openRow = openRow === i ? null : i)}
						>
							<span class="shrink-0 text-xs text-[#94a3b8] sm:w-[62px]">{hhmmET(it.heard_at).replace(' ET', '')}</span>
							{#if it.path?.length}<NewsPath path={it.path} compact />{/if}
							<span class="order-last min-w-0 basis-full text-[13px] break-words sm:order-none sm:flex-1 sm:basis-auto">
								<span class={dirClass(it.direction)}>{dirArrow(it.direction)}</span>
								{it.gist ?? 'News item'}{#if !(it.gist ?? '').startsWith(it.source)}<span class="text-[#94a3b8]"
										>{` · ${it.source}`}</span
									>{/if}
							</span>
							<span class="ml-auto shrink-0 text-[11px] text-[#94a3b8] sm:ml-0">{it.outcome_word ?? ''}</span>
						</button>
						{#if openRow === i}
							<div class="flex flex-col gap-3 px-3 pt-1 pb-3">
								{@render detail(it, false)}
							</div>
						{/if}
					</div>
				{/each}
			</div>
		{/if}

		{#if spikes}
			<p class="text-xs text-[#94a3b8]" title="Moments today when this stock traded far more than usual; no separate news item for them.">
				{spikes}
			</p>
		{/if}

		{#if data.latest || earlier.length}
			<div class="flex flex-wrap gap-3.5 border-t border-[#1f2937] pt-2.5 text-[11px] text-[#94a3b8]">
				{#each LEGEND as s (s)}
					<span class="flex items-center gap-1.5"
						><span class="inline-block h-2.5 w-2.5 rounded-full {DOT[s]}"></span>{STATE_WORD[s]}</span
					>
				{/each}
			</div>
		{/if}
	{/if}

	{#if readinessWorthy && onJumpReadiness}
		<button type="button" class="self-start text-xs text-[#6ee7b7] hover:underline" onclick={() => onJumpReadiness?.()}>
			Credit spread worth a look →
		</button>
	{/if}
</div>
