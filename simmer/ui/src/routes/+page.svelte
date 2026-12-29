<script lang="ts">
	// Dashboard. Refusal-first: the lead line is "N of M vetoed", and every
	// card explains its gates before showing any score. Charts are a later
	// pass (stubs exist); nothing here pretends readiness it can't defend.
	import WatchlistManager from '$lib/components/WatchlistManager.svelte';
	import ReadinessCard from '$lib/components/ReadinessCard.svelte';
	import OvernightMoverCard from '$lib/components/OvernightMoverCard.svelte';
	import AlertFeed from '$lib/components/AlertFeed.svelte';
	import { watchlist } from '$lib/stores/watchlist.svelte';
	import { settingsStore } from '$lib/stores/settings.svelte';
	import type { WatchlistRow } from '$lib/types';
	import { cardConf, passesMinConf, rowStatus } from '$lib/watchlistFilter';
	import { rqBoardNote } from '$lib/rqBoard';
	import { readSnap, snapOgImage, snapHref } from '$lib/snap';
	import { page } from '$app/state';
	import { closeNote, getSession, type MarketSession } from '$lib/session';

	let selected = $state<string | null>(null);

	// `?snap=1&symbol=SYM`: render just that symbol's card for the screenshot
	// service. The layout has already stripped the nav/toasts/social chrome.
	const snap = readSnap();
	const snapRow = $derived.by(() => {
		if (!snap.snap) return null;
		const rows = watchlist.rows.filter((r) => r.readiness);
		return (snap.symbol ? rows.find((r) => r.symbol === snap.symbol) : rows[0]) ?? null;
	});

	// End-of-day note beside the ready count (from 10 minutes before the close): today's
	// session comes from the backend's market calendar, re-read every 5 minutes so a new
	// day is picked up; the clock ticks every 20 s. A failed read shows no note.
	let session = $state<MarketSession | null>(null);
	let nowMs = $state(Date.now());
	$effect(() => {
		if (snap.snap) return;
		const read = () =>
			getSession()
				.then((s) => (session = s))
				.catch(() => {});
		read();
		const a = setInterval(read, 5 * 60_000);
		const b = setInterval(() => (nowMs = Date.now()), 20_000);
		return () => {
			clearInterval(a);
			clearInterval(b);
		};
	});
	const endNote = $derived(closeNote(session, nowMs));

	// `?symbol=SYM` (non-snap) deep link — the click-through from a social post.
	// Focus that ticker and open its card. One-shot so a later "show all" or a
	// manual selection isn't overridden on re-render.
	const deepSymbol = $derived(
		snap.snap ? null : (page.url.searchParams.get('symbol') || '').toUpperCase() || null
	);
	let deepApplied = false;
	$effect(() => {
		if (!deepApplied && deepSymbol) {
			selected = deepSymbol;
			deepApplied = true;
		}
	});

	const statusOf = (r: WatchlistRow) => rowStatus(r, settingsStore.config?.decision.ready ?? 70);
	// Rows some engine has evaluated — the regular sweep, or the overnight one for RQ names.
	const evaluated = $derived(watchlist.rows.filter((r) => statusOf(r) !== null));
	const readyCount = $derived(evaluated.filter((r) => statusOf(r) === 'ready').length);

	// Filter/sort bar — revealed in the full-list view (after "show all"); a
	// focused single card is never filtered. Overnight gap comes from the row's
	// RQ overlay; readiness status/confidence from the sweep envelope.
	let search = $state('');
	let statusFilter = $state<'all' | 'ready' | 'watch' | 'avoid' | 'vetoed'>('all');
	let minConf = $state(0);
	let sortBy = $state<'expiry' | 'gap' | 'confidence'>('expiry');
	let rqOnly = $state(false);
	const ovnGap = (r: WatchlistRow) =>
		Math.abs(Number((r.overrides?.overnight as { gap?: number } | undefined)?.gap ?? 0));
	// Confidence the card shows (overnight reconciled read, else readiness) — the min-conf
	// filter and the sort both judge a row on this. See $lib/watchlistFilter.
	const confVal = cardConf;

	// Nearest expiry first; rows without an evaluated expiry sink to the bottom.
	// Expirations are ISO YYYY-MM-DD, so a string compare is chronological.
	const shown = $derived.by(() => {
		let list = selected
			? watchlist.rows.filter((r) => r.symbol === selected)
			: watchlist.rows.slice();
		if (!selected) {
			const q = search.trim().toUpperCase();
			list = list.filter((r) => {
				if (q && !r.symbol.toUpperCase().includes(q)) return false;
				if (statusFilter !== 'all' && statusOf(r) !== statusFilter) return false;
				// Min confidence (percent), judged on the number the card SHOWS — a name
				// flipped to 'wait' at ~30% is dropped at min 80 even if its frozen
				// combiner was 82. See $lib/watchlistFilter.
				if (!passesMinConf(r, minConf)) return false;
				if (rqOnly && !r.overrides?.overnight) return false;
				return true;
			});
		}
		return list.sort((a, b) => {
			if (!selected && sortBy === 'gap') return ovnGap(b) - ovnGap(a);
			if (!selected && sortBy === 'confidence') return confVal(b) - confVal(a);
			const ax = a.readiness?.expiration ?? a.expiration ?? null;
			const bx = b.readiness?.expiration ?? b.expiration ?? null;
			if (ax && bx) return ax < bx ? -1 : ax > bx ? 1 : 0;
			if (ax) return -1;
			if (bx) return 1;
			return 0;
		});
	});
	const rqNote = $derived(rqBoardNote(watchlist.status?.rq_board, watchlist.rows));
	const bands = $derived({
		ready: settingsStore.config?.decision.ready ?? 70,
		watch: settingsStore.config?.decision.watch ?? 50
	});

	function select(row: WatchlistRow) {
		selected = selected === row.symbol ? null : row.symbol;
	}
</script>

<svelte:head>
	{#if snap.snap}
		{@const sym = snapRow?.symbol ?? snap.symbol ?? 'Simmer'}
		<title>{sym} — Simmer readiness</title>
		<meta property="og:title" content={`${sym} — Simmer readiness`} />
		<meta
			property="og:description"
			content="Refusal-first premium-selling readiness. Most days the right trade is no trade."
		/>
		{#if snapRow}<meta property="og:image" content={snapOgImage(sym)} />{/if}
	{/if}
</svelte:head>

{#if snap.snap}
	{@const sym = snapRow?.symbol ?? snap.symbol ?? 'Simmer'}
	<!-- Click-through back to the full board; the crop targets the wrapper. -->
	<a href={snapHref(sym)} class="block max-w-xl">
		{#if snapRow?.readiness}
			<ReadinessCard
				env={snapRow.readiness}
				readyBand={bands.ready}
				watchBand={bands.watch}
				activeOverrides={settingsStore.activeGateOverrides}
				pinnedExpiration={snapRow.expiration}
			/>
		{:else}
			<div class="card p-6 text-center text-sm text-slate-400">
				{sym}: no analysis yet.
			</div>
		{/if}
	</a>
{:else}
<div class="grid gap-4 lg:grid-cols-[minmax(280px,1fr)_2fr]">
	<div class="space-y-4">
		<WatchlistManager {selected} onselect={select} />
		<AlertFeed />
	</div>

	<div class="space-y-2">
		{#if rqNote && !selected}
			<p class="px-1 text-xs text-violet-300/90">{rqNote}</p>
		{/if}
		{#if watchlist.rows.length}
			<div class="flex items-baseline gap-2 px-1 text-sm">
				{#if evaluated.length === 0}
					<span class="text-slate-400">Waiting for the first read…</span>
				{:else if readyCount === 0}
					<span class="font-bold text-slate-300">
						{evaluated.length} of {evaluated.length} vetoed or below band
					</span>
					<span class="text-slate-400">— the engine's default answer is no. Each card says why.</span>
				{:else}
					<span class="font-bold text-emerald-300">{readyCount} ready</span>
					<span class="text-slate-400">· {evaluated.length - readyCount} held back</span>
				{/if}
				{#if endNote}
					<span class="pl-2 text-xs text-amber-300/90">{endNote}</span>
				{/if}
				{#if selected}
					<button
						class="btn ml-auto"
						type="button"
						onclick={() => (selected = null)}>show all</button
					>
				{/if}
			</div>

			{#if !selected}
				<div
					class="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-lg border border-slate-700/40 bg-slate-800/30 px-3 py-2 text-xs">
					<input
						class="gate-input mt-0!"
						style="margin-top:0;flex:1 1 9rem;min-width:7rem"
						placeholder="search ticker"
						bind:value={search}
						autocomplete="off"
						spellcheck="false"
					/>
					<select
						class="gate-input mt-0!"
						style="margin-top:0;width:auto;flex:0 0 auto"
						bind:value={statusFilter}>
						<option value="all">all status</option>
						<option value="ready">ready</option>
						<option value="watch">watch</option>
						<option value="avoid">avoid</option>
						<option value="vetoed">vetoed</option>
					</select>
					<label class="flex items-center gap-1.5 whitespace-nowrap text-slate-400">
						min&nbsp;conf&nbsp;%
						<input
							class="gate-input mt-0! text-center"
							style="margin-top:0;width:4rem"
							type="number"
							min="0"
							max="100"
							placeholder="0"
							bind:value={minConf}
						/>
					</label>
					<select
						class="gate-input mt-0!"
						style="margin-top:0;width:auto;flex:0 0 auto"
						bind:value={sortBy}>
						<option value="expiry">sort: expiry</option>
						<option value="gap">sort: gap ↓</option>
						<option value="confidence">sort: conf ↓</option>
					</select>
					<label class="flex items-center gap-1 whitespace-nowrap text-violet-300">
						<input type="checkbox" bind:checked={rqOnly} /> RQ
					</label>
					<span class="ml-auto whitespace-nowrap text-slate-400">{shown.length} shown</span>
				</div>
			{/if}
		{/if}

		{#each shown as row (row.id)}
			{#if row.rq_owned || (row.overrides?.overnight && !row.readiness)}
				<!-- RQ ticker the overnight engine owns: its card is the only one. (An RQ ticker it
				     can't read falls through to the regular card.) -->
				<OvernightMoverCard symbol={row.symbol} expiration={row.expiration} />
			{:else if row.readiness}
				<ReadinessCard
					env={row.readiness}
					readyBand={bands.ready}
					watchBand={bands.watch}
					activeOverrides={settingsStore.activeGateOverrides}
					pinnedExpiration={row.expiration}
					startExpanded={row.symbol === deepSymbol || row.symbol === selected}
					isRQ={!!row.overrides?.overnight}
				/>
			{:else}
				<div class="card p-4 text-sm text-slate-400">
					{row.symbol}: <span class="text-amber-300/90">no analysis yet</span> — first sweep is
					still running (a freshly-added ticker is analyzed within a few minutes; one added
					while the market is closed, at the next open).
				</div>
			{/if}
		{/each}

		{#if !watchlist.rows.length && watchlist.backendUp}
			<div class="card p-6 text-center text-sm text-slate-400">
				Add tickers on the left. Simmer evaluates each one continuously and refuses loudly — a
				quiet dashboard is the system working.
			</div>
		{/if}
	</div>
</div>
{/if}
