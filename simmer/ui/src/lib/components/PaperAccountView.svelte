<script lang="ts">
	// The paper account: totals, then one Monday–Friday week of trades at a time.
	import { etTime } from '$lib/fmt';
	import {
		addWeeks,
		EXIT_LABEL,
		maxLoss,
		mondayOf,
		STRUCTURE_LABEL,
		summarize,
		todayET,
		usd,
		weekLabel,
		weekTrades,
		type PaperAccount,
		type PaperTrade
	} from '$lib/paper';

	let { account, trades }: { account: PaperAccount; trades: PaperTrade[] } = $props();

	const thisWeek = mondayOf(todayET());
	let week = $state(thisWeek);
	const sum = $derived(
		summarize(trades, account.starting_balance, {
			pnl: account.carried_pnl,
			backtest: account.carried_backtest_pnl,
			trades: account.carried_trades,
			wins: account.carried_wins
		})
	);
	const rows = $derived(weekTrades(trades, week));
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
			<div class="ml-auto text-right text-[0.74rem] text-slate-400">
				Week: <span class="font-semibold {pnlClass(weekPnl)}">{usd(weekPnl, true)}</span>
				· {weekWins}/{weekClosed} wins · {rows.length} trade{rows.length === 1 ? '' : 's'}
			</div>
		</div>

		{#if rows.length === 0}
			<p class="py-6 text-center text-sm text-slate-500">No paper trades this week.</p>
		{:else}
			<div class="overflow-x-auto">
				<table class="w-full text-[0.74rem]">
					<thead>
						<tr class="text-left text-[0.65rem] tracking-wider text-slate-500 uppercase">
							<th class="py-1.5 pr-2">Day</th>
							<th class="pr-2">Ticker</th>
							<th class="pr-2">Trade</th>
							<th class="pr-2 text-right">Sold</th>
							<th class="pr-2 text-right">Bought back</th>
							<th class="pr-2">Why closed</th>
							<th class="text-right">P&amp;L</th>
						</tr>
					</thead>
					<tbody>
						{#each rows as t (t.id)}
							<tr class="border-t border-slate-700/40 align-top">
								<td class="py-1.5 pr-2 whitespace-nowrap text-slate-400">{day(t.session_date)}</td>
								<td class="pr-2 font-bold text-slate-100">
									{t.symbol}
									{#if t.source === 'backtest'}<span class="tag">backtest</span>{/if}
								</td>
								<td class="pr-2 whitespace-nowrap text-slate-300">
									{STRUCTURE_LABEL[t.structure] ?? t.structure}
									<span class="font-mono">{t.short_strike}/{t.long_strike}</span>
									<span class="text-slate-500">· exp {exp(t.expiration)} · max loss {usd(maxLoss(t))}</span>
								</td>
								<td class="pr-2 text-right whitespace-nowrap">
									<span class="font-mono text-slate-200">{usd(t.entry_credit * 100 * (t.qty || 1))}</span>
									<span class="block text-[0.65rem] text-slate-500">{etTime(t.entry_at)}</span>
								</td>
								<td class="pr-2 text-right whitespace-nowrap">
									{#if t.status === 'open'}
										<span class="text-sky-300">open</span>
									{:else}
										<span class="font-mono text-slate-200">{usd(Number(t.exit_debit) * 100 * (t.qty || 1))}</span>
										<span class="block text-[0.65rem] text-slate-500">{etTime(t.exit_at)}</span>
									{/if}
								</td>
								<td class="pr-2 text-slate-400">{t.exit_reason ? EXIT_LABEL[t.exit_reason] : '—'}</td>
								<td class="text-right font-mono font-semibold {pnlClass(t.pnl)}">
									{t.status === 'open' ? '—' : usd(t.pnl, true)}
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{/if}
	</div>

	<p class="px-1 text-[0.68rem] leading-relaxed text-slate-500">
		Every overnight-mover (RelativeQs) call is traded here: one contract of the credit spread one
		strike wide at the nearest out-of-the-money strike, filled at the mid when the alert fires. It is
		bought back when the call turns off or flips, and every position is closed 5 minutes before the
		close (3:55 PM ET, 12:55 PM on a half day). No fees. Rows marked backtest were replayed from the engine's recorded calls at real traded prices.
	</p>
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
		color: #64748b;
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
