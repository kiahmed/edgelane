<script lang="ts">
	// The core surface. Refusal-first: gate checklist leads, score is a
	// supporting horizontal bar, and the trade block only appears when the
	// engine says "ready". credit_fill is labeled ACHIEVABLE vs credit_mid's
	// ADVERTISED — the gap is the fill-slippage honesty the docs demand.
	import { onMount } from 'svelte';
	import GateChecklist from './GateChecklist.svelte';
	import ScoreMatrix from './ScoreMatrix.svelte';
	import ReadinessHistory from './ReadinessHistory.svelte';
	import ScoreBar from './ScoreBar.svelte';
	import EarningsPanel from './EarningsPanel.svelte';
	import { gateChecklist } from '$lib/gates';
	import { resolve } from '$app/paths';
	import {
		ago,
		decisionBadgeClass,
		DECISION_LABEL,
		etDateTime,
		etTime,
		isPreMarketET,
		humanizeReason,
		money,
		prob,
		sigInt,
		strike,
		structureName
	} from '$lib/fmt';
	import OvernightPanel from './OvernightPanel.svelte';
	import NewsTab from './NewsTab.svelte';
	import { getNewsToday, type NewsToday } from '$lib/news';
	import { getJSON } from '$lib/api';
	import type {
		OvernightData,
		ReadinessEnvelope,
		StrikesCondor,
		StrikesVertical
	} from '$lib/types';

	let {
		env,
		readyBand = 70,
		watchBand = 50,
		activeOverrides = [],
		pinnedExpiration = null,
		startExpanded = false,
		isRQ = false
	}: {
		env: ReadinessEnvelope;
		readyBand?: number;
		watchBand?: number;
		/** toggleable gates the user has switched OFF (global settings or
		 *  per-ticker) — must surface HERE, not buried in settings. */
		activeOverrides?: string[];
		pinnedExpiration?: string | null;
		/** Open on first render (e.g. a ?symbol= deep link lands on this card). */
		startExpanded?: boolean;
		/** This name is on today's RelativeQs board (has the overnight overlay) — known
		 *  from the row before the overnight read lazy-loads, so the pre-market badge
		 *  shows on a collapsed card too. */
		isRQ?: boolean;
	} = $props();

	const preMarket = $derived(isPreMarketET());

	// Cards start collapsed — the watchlist can grow long, and the header's
	// summary chip already carries the one thing that matters at a glance (the
	// sell target, or the veto count). Expand to see the full evaluation.
	let expanded = $state(false);
	// Open expanded when asked — a deep link (?symbol=SYM) OR the user selecting
	// this ticker in the left list (startExpanded flips true). Reactive, not just
	// onMount, because the card component is reused (keyed) rather than remounted
	// when the selection changes. Collapsing still sticks (startExpanded unchanged).
	$effect(() => {
		if (startExpanded) expanded = true;
	});

	// Overnight tab (docs/simmer_path_b_spec.md §C). Lazy-loaded from the
	// backend when the card expands; the tab only appears when there's an
	// analysis for this name, and lights up when the call is decisive.
	let tab = $state<'news' | 'readiness' | 'overnight'>('readiness');
	// News tab (spec §18.15): first tab; the default when there is material news
	// today, else the tabs fall back as before. A tab the user picks sticks.
	let tabPicked = $state(false);
	let newsLit = $state(false);
	let newsFirst = $state<NewsToday | null>(null); // the first read, handed to the tab
	const pickTab = (t: 'news' | 'readiness' | 'overnight') => {
		tab = t;
		tabPicked = true;
	};
	let overnight = $state<OvernightData | null>(null);
	let overnightLoaded = $state(false);
	async function loadOvernight() {
		overnightLoaded = true;
		try {
			const res = await getJSON<{ data: OvernightData }>(
				`/simmer/overnight/${encodeURIComponent(env.symbol)}`
			);
			overnight = res?.data ?? null;
			if (overnight?.active && !tabPicked) tab = 'overnight'; // an overnight mover opens here, news or not
		} catch {
			overnight = null;
		}
	}
	$effect(() => {
		if (expanded && !overnightLoaded) loadOvernight();
	});
	let newsChecked = $state(false);
	$effect(() => {
		if (!expanded || newsChecked) return;
		newsChecked = true;
		void getNewsToday(env.symbol)
			.then((d) => {
				newsFirst = d;
				newsLit = d.has_news;
				if (d.has_news && !tabPicked && !overnight?.active) tab = 'news';
			})
			.catch(() => {
				/* the tab shows its own read-failed state */
			});
	});
	const ovnLit = $derived(
		!!overnight?.active && !!overnight?.verdict && overnight.verdict.call !== 'wait'
	);

	const isReady = $derived(env.decision === 'ready');
	const condor = $derived(
		env.strikes && 'put' in env.strikes ? (env.strikes as StrikesCondor) : null
	);
	const vertical = $derived(
		env.strikes && 'short' in env.strikes ? (env.strikes as StrikesVertical) : null
	);

	// Header summary: the short strike(s) you'd sell (the "target"), else how
	// many of the 10 gates vetoed. x/10 uses the gate checklist, not the raw
	// reason tokens (one gate can raise several reasons).
	const checklist = $derived(gateChecklist(env));
	const failedGates = $derived(checklist.filter((c) => c.state === 'fail').length);
	const totalGates = $derived(checklist.length);
	const sellTarget = $derived.by(() => {
		if (!isReady) return null;
		if (vertical) return `${strike(vertical.short)} / ${strike(vertical.long)}`;
		if (condor) return `${strike(condor.put.short)}P / ${strike(condor.call.short)}C`;
		return null;
	});
	const popForecast = $derived(
		(env.candidate?.pop_breakeven_forecast as number | null | undefined) ?? null
	);
	const mgmt = $derived(env.management ?? {});

	const OVERRIDE_TEXT: Record<string, string> = {
		squeeze_veto: 'Squeeze veto off',
		sentiment_veto: 'Sentiment veto off',
		sector_dispersion: 'Sector-dispersion check off'
	};
</script>

<div class="card p-4" class:recommended-glow={isReady}>
	<!-- Header (always visible; carries the summary chip + collapse toggle) -->
	<div class="flex flex-wrap items-center gap-x-3 gap-y-1" class:mb-3={expanded}>
		<span class="text-lg font-black tracking-tight">{env.symbol}</span>
		{#if isRQ || overnight?.active}
			<span class="rq-badge" title="From RelativeQs overnight mover scans (Nasdaq-100 pre-market movers)">RQ</span>
		{/if}
		{#if (isRQ || overnight?.active) && preMarket}
			<span class="premarket-badge" title="US pre-market — updates at the open">pre-market</span>
		{/if}
		{#if env.computed_at}
			<span class="text-[0.65rem] text-slate-400" title="when the engine last evaluated this">{etTime(env.computed_at)}</span>
		{/if}
		<span class="pill {decisionBadgeClass(env.decision)}">{DECISION_LABEL[env.decision] ?? env.decision}</span>
		<span class="text-xs text-slate-400">
			{env.expiration ?? '—'} · {sigInt(env.dte)} DTE
			{#if pinnedExpiration}<span class="text-sky-300" title="Expiration pinned by you — the engine is not auto-picking">📌 pinned</span>{/if}
		</span>

		<!-- Summary chip (the white box): the sell target when ready, else the veto count -->
		{#if isReady && sellTarget}
			<span class="summary-chip summary-chip--sell" title="Short/long strikes to sell — expand for credit, POP, EV, management">
				<span class="summary-chip__lead">SELL</span>{sellTarget}
			</span>
		{:else if env.decision === 'vetoed'}
			<span class="summary-chip summary-chip--veto" title="No sellable spread — expand for the gate checklist">
				No sellable spread · {failedGates}/{totalGates} vetoed
			</span>
		{:else}
			<span class="summary-chip summary-chip--veto" title="Score below the ready band — the engine is holding, not selling">
				No sellable spread · below band
			</span>
		{/if}

		<!-- Right group: timestamp (expanded only) + collapse toggle -->
		<div class="ml-auto flex items-center gap-2">
			{#if expanded}
				<span class="text-[0.68rem] text-slate-400" title={env.computed_at ?? ''}>
					underlying {strike(env.spot)} ·
					{#if env.rehydrated}
						<span
							class="text-amber-300/90"
							title="Served from the last persisted sweep (backend restart / market closed) — not a live evaluation"
							>as of {etDateTime(env.computed_at)}</span>
					{:else}
						{ago(env.computed_at)}
					{/if}
					{#if env.market_open === false}
						<span
							class="text-amber-300/90"
							title="Market is closed — computed from the last session's closing chain. Refreshes live during market hours (09:30–16:00 ET)."
							>· last session (check back next session)</span>
					{/if}
				</span>
			{/if}
			<button
				type="button"
				class="collapse-btn"
				aria-expanded={expanded}
				aria-label={expanded ? 'Collapse card' : 'Expand card'}
				title={expanded ? 'Collapse' : 'Expand'}
				onclick={() => (expanded = !expanded)}
			>
				<svg
					viewBox="0 0 24 24"
					class="chevron"
					class:chevron--open={expanded}
					fill="none"
					stroke="currentColor"
					stroke-width="2.5"
					stroke-linecap="round"
					stroke-linejoin="round"
					aria-hidden="true"><path d="M6 9l6 6 6-6" /></svg>
			</button>
		</div>
	</div>

	{#if expanded}
	<!-- Tabs: News, the credit readiness view, and the Overnight tab (only when there
	     is an overnight analysis for this name; lit when the call is decisive). -->
	<div class="ovn-tabs mb-3">
		<button type="button" class="ovn-tab" class:active={tab === 'news'}
			onclick={() => pickTab('news')}>
			News<span class="ovn-dot" class:lit={newsLit} aria-hidden="true"></span>
		</button>
		<button type="button" class="ovn-tab" class:active={tab === 'readiness'}
			onclick={() => pickTab('readiness')}>Credit readiness</button>
		{#if overnight?.active}
			<button type="button" class="ovn-tab" class:active={tab === 'overnight'}
				onclick={() => pickTab('overnight')}>
				Overnight<span class="ovn-dot" class:lit={ovnLit} aria-hidden="true"></span>
			</button>
		{/if}
	</div>
	{#if tab === 'news'}
		<NewsTab symbol={env.symbol} initial={newsFirst} readinessWorthy={isReady}
			onJumpReadiness={() => pickTab('readiness')} onData={(d) => (newsLit = d.has_news)} />
	{:else if tab === 'overnight' && overnight?.active}
		<OvernightPanel data={overnight} />
	{:else}
	<!-- Active override warnings — a guard is down; say so where the user looks -->
	{#each activeOverrides as ov (ov)}
		<div class="override-warn mb-2">
			<span>⚠</span>
			<span>{OVERRIDE_TEXT[ov] ?? `${humanizeReason(ov)} off`} — this envelope was scored with that guard down.</span>
		</div>
	{/each}

	<!-- 1. Gate checklist (leads) + score matrix — the two halves of the verdict:
	     WHY it's un/vetoed (left) and WHERE the number comes from (right). Stacks
	     on narrow, side-by-side once there's room. -->
	<div class="grid gap-x-6 gap-y-3 md:grid-cols-2">
		<GateChecklist {env} />
		<!-- Right column: the score matrix collapses to "0.0 / 0.0" on a vetoed
		     card, and vetoed is the common state — so the history strip sits under
		     it and gives the column something to say either way. -->
		<div>
			<ScoreMatrix {env} />
			<ReadinessHistory symbol={env.symbol} {readyBand} {watchBand} />
		</div>
	</div>

	<!-- 2. Score bar -->
	<div class="mt-3">
		<!-- null, not env.score: a vetoed name was never scored, and the envelope's
			     0.0 would render as a real "0.0" reading. ScoreBar's money() shows "—". -->
			<ScoreBar
				score={env.decision === 'vetoed' ? null : env.score}
				ready={readyBand}
				watch={watchBand}
			/>
		<div class="mt-1 flex justify-between text-[0.65rem] text-slate-400">
			<span>confidence {money((env.confidence ?? 0) * 100, 0)}%</span>
			{#if env.regime?.state}
				<span class="uppercase">regime: {String(env.regime.state).replace(/_/g, ' ')}</span>
			{/if}
		</div>
	</div>

	<!-- 3. Trade block — only when the engine is ready -->
	{#if isReady && env.structure}
		<div class="mt-3 rounded-lg border border-emerald-500/25 bg-emerald-500/5 p-3">
			<div class="mb-2 flex items-baseline gap-2">
				<span class="text-sm font-bold text-emerald-200">{structureName(env.structure)}</span>
				{#if vertical}
					<code class="kv">{strike(vertical.short)} / {strike(vertical.long)} · {strike(vertical.width)} wide</code>
				{:else if condor}
					<code class="kv">
						P {strike(condor.put.short)}/{strike(condor.put.long)} · C {strike(condor.call.short)}/{strike(condor.call.long)}
					</code>
				{/if}
			</div>
			<div class="grid grid-cols-2 gap-x-4 gap-y-1 text-[0.78rem] sm:grid-cols-3">
				<div>
					<span class="text-slate-400">credit</span>
					<div class="font-mono">
						<span class="text-emerald-200" title="Achievable — mid less realistic fill slippage, rounded down to the tick">
							{money(env.credit_fill)}</span>
						<span class="text-slate-400"> achievable</span>
					</div>
					<div class="font-mono text-slate-400" title="Advertised — the package mid; you will rarely be filled here">
						{money(env.credit_mid)} <span class="text-slate-400">advertised</span>
					</div>
				</div>
				<div>
					<span class="text-slate-400">max loss</span>
					<div class="font-mono">{money(env.max_loss)}</div>
				</div>
				<div>
					<span class="text-slate-400" title="Probability the spread expires at/above breakeven (market IV)">POP</span>
					<div class="font-mono">
						{prob(env.pop_breakeven)}
						{#if popForecast != null}
							<span class="text-slate-400" title="Forecast-vol POP — the gap vs market POP is the edge">
								/ {prob(popForecast)} fc</span>
						{/if}
					</div>
				</div>
				<div>
					<span class="text-slate-400" title="EV per share at forecast vol">EV</span>
					<div class="font-mono">{money(env.expected_value, 3)}</div>
				</div>
				<div>
					<span class="text-slate-400" title="EV / max loss — edge per unit of risk">alpha</span>
					<div class="font-mono">{env.alpha == null ? '—' : (100 * env.alpha).toFixed(2) + '%'}</div>
				</div>
			</div>
			<!-- Management targets: the exit is known before entry -->
			<div class="mt-2 border-t border-emerald-500/15 pt-2 text-[0.7rem] text-slate-400">
				manage: take profit at {money(mgmt.profit_target_pct, 0)}% of max profit ·
				manage at {sigInt(mgmt.manage_dte)} DTE ·
				stop at {money(mgmt.stop_credit_multiple, 0)}× credit
			</div>
		</div>
	{:else if env.structure && env.decision !== 'vetoed'}
		<!-- WATCH: gates all clear, score just short of the ready band. The engine
		     HAS picked a candidate here — envelope carries structure/strikes/credit
		     — and hiding it left the card unable to answer "ready for what?" while
		     the alert feed was already naming a Bull Put. Shown deliberately muted:
		     this is the shape it is leaning toward, not a call to act. -->
		<div class="mt-3 rounded-lg border border-amber-500/25 bg-amber-500/5 p-3">
			<div class="mb-1 flex flex-wrap items-baseline gap-2">
				<span class="text-sm font-bold text-amber-200">{structureName(env.structure)}</span>
				<span class="text-[0.7rem] text-amber-300/80">leaning — not sellable yet</span>
			</div>
			<div class="mb-2 text-[0.75rem] text-slate-400">
				All gates clear. Score {money(env.score, 0)} is under the {readyBand} ready line, so the
				engine is not calling it. This is the structure it would sell if it got there.
			</div>
			{#if vertical}
				<code class="kv">{strike(vertical.short)} / {strike(vertical.long)} · {strike(vertical.width)} wide</code>
			{:else if condor}
				<code class="kv">
					P {strike(condor.put.short)}/{strike(condor.put.long)} · C {strike(condor.call.short)}/{strike(condor.call.long)}
				</code>
			{/if}
			<div class="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-[0.75rem] sm:grid-cols-3">
				<div>
					<span class="text-slate-400">credit</span>
					<div class="font-mono text-slate-300">{money(env.credit_fill)}</div>
				</div>
				<div>
					<span class="text-slate-400">max loss</span>
					<div class="font-mono text-slate-300">{money(env.max_loss)}</div>
				</div>
				<div>
					<span class="text-slate-400">chance of profit</span>
					<div class="font-mono text-slate-300">{prob(env.pop_breakeven)}</div>
				</div>
			</div>
		</div>
	{:else}
		<!-- Vetoed: NO strike is produced (a lone underlying price is not a strike).
		     Say so plainly — the short strike is delta-selected and placed beyond
		     the expected move + wall ONLY when the name clears the gates. -->
		<div class="mt-3 rounded-lg border border-slate-600/30 bg-slate-800/30 p-3 text-[0.8rem] text-slate-400">
			<span class="text-slate-300">No sellable spread.</span>
			{#if env.decision === 'vetoed'}
				Blocked by {failedGates} of {totalGates} gate{failedGates === 1 ? '' : 's'}
				— see the checklist above. Strikes are chosen (delta 0.20–0.35, beyond the
				expected move &amp; wall) only when a name passes.
			{:else}
				Score below the ready band — the engine is holding, not selling.
			{/if}
		</div>
	{/if}

	<!-- Earnings — self-hides unless the expiry is in an earnings window -->
	<EarningsPanel {env} />

	<!-- 4. Soft warnings (avoid_if) — inform, never veto -->
	{#if env.avoid_if?.length}
		<div class="mt-2 space-y-0.5">
			{#each env.avoid_if as w (w)}
				<div class="text-[0.7rem] text-amber-300/90" title={w}>⚠ {humanizeReason(w)}</div>
			{/each}
		</div>
	{/if}
	{/if}
	{/if}

	<!-- Footer: per-symbol news link, anchored to the card bottom (visible while
	     collapsed too, so it lives inside the chip rather than in the gap below). -->
	<div class="mt-2 text-right">
		<a class="card-news-link" href={resolve(`/news/${env.symbol}`)}
			>news &amp; sentiment for {env.symbol} →</a>
	</div>
</div>

<style>
	/* Summary chip — the "white box" in the header. Reads at a glance whether
	   there's a target to sell or how many gates vetoed, even while collapsed. */
	.summary-chip {
		display: inline-flex;
		align-items: center;
		gap: 0.3rem;
		border-radius: 0.375rem;
		border: 1px solid;
		padding: 0.1rem 0.45rem;
		font-size: 0.72rem;
		line-height: 1.1rem;
		white-space: nowrap;
	}
	.rq-badge {
		display: inline-block;
		border-radius: 0.25rem;
		border: 1px solid rgba(96, 165, 250, 0.5);
		background: rgba(96, 165, 250, 0.12);
		color: #93c5fd;
		padding: 0 0.3rem;
		font-size: 0.6rem;
		font-weight: 700;
		letter-spacing: 0.03em;
		vertical-align: middle;
	}
	.premarket-badge {
		display: inline-block;
		border-radius: 0.25rem;
		background: rgba(245, 158, 11, 0.15);
		color: #fbbf24;
		padding: 0 0.3rem;
		font-size: 0.6rem;
		font-weight: 700;
		letter-spacing: 0.03em;
		text-transform: uppercase;
		vertical-align: middle;
	}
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
	.summary-chip--sell {
		background: #ffffff;
		border-color: rgba(16, 185, 129, 0.55); /* emerald */
		color: #0f172a; /* slate-900 */
		font-weight: 700;
		font-variant-numeric: tabular-nums;
	}
	.summary-chip__lead {
		font-size: 0.6rem;
		font-weight: 800;
		letter-spacing: 0.05em;
		color: #047857; /* emerald-700 */
	}
	.summary-chip--veto {
		background: rgba(226, 232, 240, 0.92); /* slate-200 — a light box */
		border-color: rgba(100, 116, 139, 0.5);
		color: #334155; /* slate-700: dark text on this LIGHT box (not dim text on dark) */
	}

	/* Collapse / expand chip (top-right). */
	.collapse-btn {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		height: 1.5rem;
		width: 1.5rem;
		flex: none;
		border-radius: 0.375rem;
		border: 1px solid rgba(71, 85, 105, 0.4);
		color: rgb(148, 163, 184);
		transition: background-color 0.15s, color 0.15s;
	}
	.collapse-btn:hover {
		background: rgba(51, 65, 85, 0.45);
		color: rgb(226, 232, 240);
	}
	.chevron {
		height: 0.85rem;
		width: 0.85rem;
		transition: transform 0.2s ease;
	}
	.chevron--open {
		transform: rotate(180deg);
	}

	/* Per-symbol news link, now living inside the card footer. */
	.card-news-link {
		font-size: 0.68rem;
		color: #94a3b8; /* slate-400 — clearer than the old muted slate-500 */
		transition: color 0.15s;
	}
	.card-news-link:hover {
		color: #7dd3fc; /* sky-300 */
		text-decoration: underline;
	}
</style>
