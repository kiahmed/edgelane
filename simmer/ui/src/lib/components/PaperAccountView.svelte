<script lang="ts">
	// The paper account: totals, then one Monday–Friday week of trades at a time.
	import { etTime } from '$lib/fmt';
	import {
		addWeeks,
		biasEffect,
		BIAS_LABEL,
		callChange,
		cautiousPnl,
		cautiousTotal,
		marketChange,
		marketSource,
		PAGE_SIZES,
		pageOf,
		EXIT_LABEL,
		fmtHold,
		holdMin,
		maxLoss,
		mondayOf,
		STRUCTURE_LABEL,
		ORIGIN_LABEL,
		returnPct,
		sortTrades,
		strikes,
		summarize,
		tickersOf,
		todayET,
		usd,
		viewCarried,
		viewTrades,
		weekLabel,
		weekTrades,
		type BiasDay,
		type PaperAccount,
		type PaperCarried,
		type PaperTrade,
		type SortKey,
		type Source,
		type Strategy
	} from '$lib/paper';

	let {
		account,
		trades,
		carried = [],
		biasDays = []
	}: { account: PaperAccount; trades: PaperTrade[]; carried?: PaperCarried[]; biasDays?: BiasDay[] } =
		$props();

	const thisWeek = mondayOf(todayET());
	let week = $state(thisWeek);
	let strategy = $state<Strategy>('credit');
	let source = $state<Source>('all');
	let ticker = $state('');
	let sortKey = $state<SortKey>('opened');
	let sortDir = $state<'asc' | 'desc'>('desc');
	const sortBy = (k: SortKey) => {
		if (sortKey === k) sortDir = sortDir === 'asc' ? 'desc' : 'asc';
		else {
			sortKey = k;
			sortDir = k === 'ticker' ? 'asc' : 'desc';
		}
	};
	const arrow = (k: SortKey) => (sortKey === k ? (sortDir === 'asc' ? ' ▲' : ' ▼') : '');
	const ariaSort = (k: SortKey) => (sortKey === k ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none');
	// "With market bias" is offered once any day had a bias, and is on by default;
	// unchecked shows every day as the engine traded it without the bias. Days with no bias
	// are the same either way. One choice for the whole account, so totals never depend on
	// the week being viewed.
	let withBias = $state(true);
	const weekBias = $derived(
		biasDays.filter((d) => d.session_date >= week && d.session_date < addWeeks(week, 1))
	);
	const biased = $derived(withBias && biasDays.length > 0);
	const shown = $derived(viewTrades(trades, strategy, biased, source));
	// rolled-off totals have no source split; news trades only began in Dec 2026 (none rolled off)
	const sum = $derived(
		summarize(shown, account.starting_balance, source === 'watchlist' ? {} : viewCarried(carried, strategy, biased))
	);
	const careful = $derived(cautiousTotal(shown));
	const weekAll = $derived(weekTrades(shown, week));
	const weekTickers = $derived(tickersOf(weekAll));
	const rows = $derived(
		sortTrades(ticker && weekTickers.includes(ticker) ? weekAll.filter((t) => t.symbol === ticker) : weekAll, sortKey, sortDir)
	);
	// Paging is display only: the week line and the cards above always count every row.
	let pageSize = $state(10);
	let page = $state(0);
	const paged = $derived(pageOf(rows, page, pageSize));
	$effect(() => {
		void [week, strategy, source, ticker, sortKey, sortDir, biased, pageSize];
		page = 0; // a different list starts at its first page
	});
	const biasLine = $derived(
		source === 'watchlist' || !biasDays.length ? '' : biasEffect(trades, strategy, week, weekBias.length > 0)
	);
	const biasTip = (t: PaperTrade) =>
		t.bias_mode === 'auto'
			? `auto · ${t.bias_source === 'matrix' ? 'engine bias' : 'RQ breadth'} · ${t.bias_changes ?? 0} change(s) before entry`
			: t.bias_mode === 'manual'
				? 'manual'
				: t.entry_bias
					? 'market reading at the time; the setting was off, so it did not affect this trade'
					: 'market bias was off when this opened';
	const biasNote = (d: BiasDay) =>
		d.mode === 'auto'
			? `auto (${d.source === 'matrix' ? 'engine bias' : 'RQ breadth'})`
			: (BIAS_LABEL[d.bias ?? ''] ?? d.bias ?? 'manual, none picked');
	const weekPnl = $derived(
		Math.round(rows.reduce((s, t) => s + (t.status === 'closed' ? Number(t.pnl ?? 0) : 0), 0) * 100) / 100
	);
	const weekWins = $derived(rows.filter((t) => t.status === 'closed' && Number(t.pnl) > 0).length);
	const weekClosed = $derived(rows.filter((t) => t.status === 'closed').length);
	const pnlClass = (v: number | null | undefined) =>
		v == null ? 'text-slate-400' : v > 0 ? 'text-emerald-300' : v < 0 ? 'text-rose-300' : 'text-slate-300';
	const day = (d: string) =>
		new Date(d + 'T12:00:00Z').toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC' });
	const exp = (d: string) =>
		new Date(d + 'T12:00:00Z').toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
</script>

<div class="space-y-4">
	{#if !account.paper_enabled}
		<p class="card border-amber-500/30 p-3 text-[0.74rem] text-amber-200">
			Paper trading is off, so new signals aren't being traded. Turn it back on under Brokerage.
		</p>
	{/if}

	<div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
		<div class="card p-3">
			<div class="stat-label">Balance</div>
			<div class="stat {pnlClass(sum.realized)}">{usd(sum.balance)}</div>
			<div class="stat-sub">started at {usd(account.starting_balance)}</div>
		</div>
		<div class="card p-3">
			<div class="stat-label">Realized P&amp;L</div>
			<div class="stat {pnlClass(sum.realized)}">{usd(sum.realized, true)}</div>
			<div class="stat-sub">
				{sum.closed} closed trade{sum.closed === 1 ? '' : 's'}{#if sum.backtest}
					· {usd(sum.backtest, true)} of it backtest{/if}
			</div>
		</div>
		<div class="card p-3">
			<div class="stat-label">Win rate</div>
			<div class="stat text-slate-100">
				{sum.winRate == null ? '—' : `${Math.round(sum.winRate * 100)}%`}
			</div>
			<div class="stat-sub">{sum.wins} of {sum.closed} closed for a gain</div>
		</div>
		<div class="card p-3">
			<div class="stat-label">Open now</div>
			<div class="stat text-slate-100">{sum.open}</div>
			<div class="stat-sub">{usd(sum.atRisk)} at risk</div>
		</div>
	</div>

	{#if careful.count}
		<p class="px-1 text-[0.74rem] text-slate-400">
			<strong class="text-slate-300">Cautious P&amp;L:</strong>
			<span class="font-semibold {pnlClass(careful.cautious)}">{usd(careful.cautious, true)}</span>
			instead of {usd(careful.mid, true)}, if fills were worse than paper assumes ({careful.count} closed
			trade{careful.count === 1 ? '' : 's'} with saved quotes).
		</p>
	{/if}

	<div class="card p-4">
		<div class="mb-3 flex flex-wrap items-center gap-2">
			<button class="btn" type="button" onclick={() => (week = addWeeks(week, -1))} aria-label="Previous week"
				>‹</button
			>
			<div class="min-w-44 text-center text-sm font-semibold text-slate-100">{weekLabel(week)}</div>
			<button
				class="btn"
				type="button"
				disabled={week >= thisWeek}
				onclick={() => (week = addWeeks(week, 1))}
				aria-label="Next week">›</button
			>
			<input
				class="week-pick"
				type="date"
				max={todayET()}
				value={week}
				aria-label="Jump to a week"
				onchange={(e) => {
					const v = (e.currentTarget as HTMLInputElement).value;
					if (v) week = mondayOf(v);
				}}
			/>
			{#if week !== thisWeek}
				<button class="btn" type="button" onclick={() => (week = thisWeek)}>This week</button>
			{/if}
			<select class="week-pick" bind:value={source} aria-label="Source">
				<option value="all">All sources</option>
				<option value="watchlist">Watchlist (news)</option>
				<option value="rq">RQ (overnight)</option>
			</select>
			{#if source !== 'watchlist'}
				<select class="week-pick" bind:value={strategy} aria-label="Strategy">
					<option value="credit">Credit spreads</option>
					<option value="debit">Debit{source === 'all' ? ' (incl. news)' : ' spreads'}</option>
					<option value="all">All</option>
				</select>
			{/if}
			<select class="week-pick" bind:value={ticker} aria-label="Ticker">
				<option value="">All tickers</option>
				{#each weekTickers as s (s)}
					<option value={s}>{s}</option>
				{/each}
			</select>
			{#if biasDays.length}
				<label
					class="flex items-center gap-1.5 text-[0.74rem] text-slate-300"
					title={weekBias.length
						? weekBias.map((d) => `${day(d.session_date)}: ${biasNote(d)}`).join('\n')
						: 'No bias set this week — same trades either way'}
				>
					<input type="checkbox" bind:checked={withBias} />
					With market bias
				</label>
			{/if}
			<div class="ml-auto text-right text-[0.74rem] text-slate-400">
				Week: <span class="font-semibold {pnlClass(weekPnl)}">{usd(weekPnl, true)}</span>
				· {weekWins}/{weekClosed} wins · {rows.length} trade{rows.length === 1 ? '' : 's'}
			</div>
		</div>

		{#if biasLine}
			<p class="mb-3 text-[0.72rem] text-slate-400">{biasLine}</p>
		{/if}

		{#if rows.length === 0}
			<p class="py-6 text-center text-sm text-slate-400">
				No {source === 'watchlist' ? 'news ' : source === 'rq' ? 'overnight ' : ''}paper trades this week{ticker ? ` on ${ticker}` : ''}.
			</p>
		{:else}
			<div class="overflow-x-auto">
				<table class="w-full text-[0.74rem]">
					<thead>
						<tr class="text-left text-[0.65rem] tracking-wider text-slate-400 uppercase">
							<th class="py-1.5 pr-2" aria-sort={ariaSort('opened')}>
								<button class="sort" type="button" onclick={() => sortBy('opened')}>Day{arrow('opened')}</button>
							</th>
							<th class="pr-2" aria-sort={ariaSort('ticker')}>
								<button class="sort" type="button" onclick={() => sortBy('ticker')}>Ticker{arrow('ticker')}</button>
							</th>
							<th class="pr-2">Trade</th>
							<th class="pr-2 text-right">Opened</th>
							<th class="pr-2 text-right">Closed</th>
							<th class="pr-2 text-right" aria-sort={ariaSort('hold')}>
								<button class="sort" type="button" onclick={() => sortBy('hold')}>Held{arrow('hold')}</button>
							</th>
							<th class="pr-2" title="the engine's call when opened → when closed">Call</th>
							<th class="pr-2" title="consistency grade when opened → when closed">Grade</th>
							<th class="pr-2" title="the overall market when opened → when closed (it acts on new trades from 10:00 AM)">Market</th>
							<th class="pr-2">Why closed</th>
							<th class="pr-2 text-right" aria-sort={ariaSort('pnl')}>
				<button class="sort" type="button" onclick={() => sortBy('pnl')}>P&amp;L{arrow('pnl')}</button>
			</th>
			<th class="text-right" aria-sort={ariaSort('ret')}>
				<button class="sort" type="button" onclick={() => sortBy('ret')}>Return{arrow('ret')}</button>
			</th>
						</tr>
					</thead>
					<tbody>
						{#each paged.rows as t (t.id)}
							<tr class="border-t border-slate-700/40 align-top">
								<td class="py-1.5 pr-2 whitespace-nowrap text-slate-400">{day(t.session_date)}</td>
								<td class="pr-2 font-bold text-slate-100">
									{t.symbol}
									{#if t.source === 'backtest'}<span class="tag">backtest</span>{/if}
									{#if t.origin && t.origin !== 'rq'}<span class="tag">{ORIGIN_LABEL[t.origin] ?? t.origin}</span>{/if}
								</td>
								<td class="pr-2 whitespace-nowrap text-slate-300">
									{STRUCTURE_LABEL[t.structure] ?? t.structure}
									<span class="font-mono">{strikes(t)}</span>
									<span class="text-slate-400">· exp {exp(t.expiration)} · max loss {usd(maxLoss(t))}</span>
								</td>
								<td class="pr-2 text-right whitespace-nowrap">
									<span class="font-mono text-slate-200">{usd(t.entry_credit * 100 * (t.qty || 1))}</span>
									<span class="block text-[0.65rem] text-slate-400">{etTime(t.entry_at)}</span>
								</td>
								<td class="pr-2 text-right whitespace-nowrap">
									{#if t.status === 'open'}
										<span class="text-sky-300">open</span>
									{:else}
										<span class="font-mono text-slate-200">{usd(Number(t.exit_debit) * 100 * (t.qty || 1))}</span>
										<span class="block text-[0.65rem] text-slate-400">{etTime(t.exit_at)}</span>
									{/if}
								</td>
								<td class="pr-2 text-right font-mono whitespace-nowrap text-slate-400">{fmtHold(holdMin(t))}</td>
			<td class="pr-2 whitespace-nowrap text-slate-300">{callChange(t)}</td>
								<td class="pr-2 whitespace-nowrap text-slate-300">
									{#if t.entry_grade || t.exit_grade}
										{t.entry_grade ?? '—'}{#if t.status === 'closed'} → {t.exit_grade ?? '—'}{/if}
									{:else}—{/if}
								</td>
								<td class="pr-2 whitespace-nowrap text-slate-400" title={biasTip(t)}>
									{marketChange(t)}
									{#if marketSource(t)}<span class="block text-[0.65rem] text-slate-400">{marketSource(t)}</span>{/if}
								</td>
								<td class="pr-2 text-slate-400">{t.exit_reason ? EXIT_LABEL[t.exit_reason] : '—'}</td>
								<td class="pr-2 text-right font-mono font-semibold {pnlClass(t.pnl)}">
									{t.status === 'open' ? '—' : usd(t.pnl, true)}
									{#if cautiousPnl(t) != null}
										<span class="block text-[0.65rem] font-normal text-slate-400" title="with worse fills, halfway to the bid / ask">
											cautious {usd(cautiousPnl(t), true)}
										</span>
									{/if}
								</td>
								<td class="text-right font-mono {pnlClass(t.pnl)}">
									{#if returnPct(t) == null}—{:else}{(returnPct(t) ?? 0) > 0 ? '+' : ''}{returnPct(t)}%{/if}
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
			<div class="mt-3 flex flex-wrap items-center gap-2 text-[0.72rem] text-slate-400">
				<label class="flex items-center gap-1.5">
					Rows
					<select class="week-pick" bind:value={pageSize}>
						{#each PAGE_SIZES as n (n)}<option value={n}>{n}</option>{/each}
					</select>
				</label>
				<span class="ml-auto">{paged.from + 1}–{paged.to} of {rows.length}</span>
				<button class="btn" type="button" disabled={paged.page === 0} aria-label="Previous page"
					onclick={() => (page = paged.page - 1)}>‹</button>
				<button class="btn" type="button" disabled={paged.page >= paged.pages - 1} aria-label="Next page"
					onclick={() => (page = paged.page + 1)}>›</button>
			</div>
		{/if}
	</div>

	<details class="px-1 text-[0.68rem] leading-relaxed text-slate-400">
		<summary class="cursor-pointer text-[0.72rem] font-semibold text-slate-400">How this page works</summary>
	<p class="mt-2">
		<strong>With market bias:</strong> the engine makes its call on its own. The bias is a second check on
		new overnight trades from 10:00 AM: one that goes against a strong market is held back until the market
		eases. Checked shows your results with that check, unchecked shows the same days without it. Auto uses
		RQ breadth (60% or more of Nasdaq-100 names up is bullish, 40% or fewer is bearish) or Engine bias (the
		SPX direction), whichever you pick in Settings; the Market column names the one that was used.
	</p>
	<p class="mt-2">
		Every overnight-mover (RelativeQs) call is traded here: one contract of the credit spread one
		strike wide at the nearest out-of-the-money strike, filled at the mid when the alert fires. It is
		bought back when the call turns off or flips, and every position is closed 5 minutes before the
		close (3:55 PM ET, 12:55 PM on a half day). No fees. Each one also has a debit spread the same
		direction (bull call for a bull put, bear put for a bear call), bought nearest the money and
		closed with it — pick Debit spreads to see those (from Dec 21, 2026). Grade: A held steady, B
		wavered once, C flipped twice or more, new = too early to tell. Market is the overall market
		direction, not the trade's. Rows marked backtest were
		replayed from the engine's recorded calls at real traded prices.
	</p>
	<p class="mt-2">
		<strong>Cautious P&amp;L:</strong> paper fills overnight trades at the mid, which a real order often
		won't get. The cautious number fills each one halfway between the mid and the worst price (the bid when
		selling, the ask when buying), both opening and closing. Trades opened before quotes were saved
		(Dec 23, 2026) don't have one. News trades already buy at the ask and sell at the bid, so theirs is
		about the same. The balance and win rate still use the normal P&amp;L.
	</p>
	<p class="mt-2">
		Confirmed-move trades (shown as "Confirmed move · paper only"): when a watchlist ticker makes a sharp
		move that the stock and its options both confirm, but no news strong enough to explain it is found,
		one call or put may be bought the same way as a news trade. These are not breaking-news trades. They
		always sell at a 25% stop loss or a 40% take profit — your own news-trade settings do not apply —
		or 5 minutes before the close at the latest. Paper only — not sent to your broker.
	</p>
	<p class="mt-2">
		News trades (from Dec 22, 2026): when breaking news on a watchlist ticker is confirmed by the stock
		(and usually its options), one contract of a call (up) or put (down) is bought at the ask, at the
		nearest expiration that isn't same-day and the near-the-money strike with the tightest spread
		(from 9:33 AM ET until 20 minutes before the close; only the strongest calls in the 10 minutes
		after that). It is sold at your stop loss or take profit (Brokerage settings; 25% / 40% of the
		premium by default), or 5 minutes before the close at the latest (3:55 PM ET on a normal day) —
		never held overnight. Return is the P&amp;L
		over the premium paid (a credit spread's max loss).
	</p>
	</details>
</div>

<style>
	.stat-label {
		font-size: 0.65rem;
		font-weight: 700;
		letter-spacing: 0.08em;
		text-transform: uppercase;
		color: #94a3b8;
	}
	.stat {
		margin-top: 0.15rem;
		font-size: 1.15rem;
		font-weight: 700;
		font-family: ui-monospace, monospace;
	}
	.stat-sub {
		font-size: 0.65rem;
		color: #94a3b8;
	}
	.tag {
		margin-left: 0.3rem;
		padding: 0 0.3rem;
		border-radius: 4px;
		font-size: 0.58rem;
		font-weight: 600;
		color: #c4b5fd;
		border: 1px solid rgba(167, 139, 250, 0.35);
		vertical-align: middle;
	}
	.sort {
		text-transform: inherit;
		letter-spacing: inherit;
		color: inherit;
	}
	.sort:hover {
		color: #cbd5e1;
	}
	.week-pick {
		background: #0f172a;
		border: 1px solid rgba(120, 140, 170, 0.3);
		border-radius: 6px;
		padding: 0.25rem 0.4rem;
		font-size: 0.72rem;
		color: #cbd5e1;
		color-scheme: dark;
	}
</style>
