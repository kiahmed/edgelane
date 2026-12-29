<script lang="ts">
	// Listeners → "Sources & costs": every listening source, what it connects to, how
	// often it is read, and what it has cost today and since the first record.
	import { onMount } from 'svelte';
	import { errorMessage } from '$lib/api';
	import {
		credentialText,
		dayLabel,
		getListenCosts,
		howOften,
		paceHelp,
		sourceFault,
		todayDetail,
		usd,
		type ListenCosts
	} from '$lib/listenCosts';

	let data = $state<ListenCosts | null>(null);
	let error = $state<string | null>(null);

	async function load() {
		try {
			data = await getListenCosts();
			error = null;
		} catch (e) {
			error = errorMessage(e); // the last figures stay on screen, marked below
		}
	}

	onMount(() => {
		void load();
		const t = setInterval(() => {
			if (document.visibilityState === 'visible') void load();
		}, 60_000);
		return () => clearInterval(t);
	});
</script>

<section class="card space-y-3 p-3">
	<div class="flex flex-wrap items-baseline gap-2">
		<h3 class="text-sm font-semibold text-slate-200">Sources &amp; costs</h3>
		{#if data}
			<span class="text-xs text-slate-400">
				Paid sources today: <span class="text-slate-100">{usd(data.total.today_usd)}</span>
				· since {dayLabel(data.total.since_day, data.day) || 'the first record'}:
				<span class="text-slate-100">{usd(data.total.since_usd)}</span>
			</span>
		{/if}
	</div>
	{#if error}
		<p class="text-sm text-amber-300">
			! The costs could not be read ({error}) — trying again every minute.
			{data ? 'Below are the last figures that were read.' : ''}
		</p>
	{/if}
	{#if !data}
		{#if !error}<p class="text-xs text-slate-400">Loading…</p>{/if}
	{:else}
		<div class="overflow-x-auto">
			<table class="w-full text-left text-xs">
				<thead class="text-slate-400">
					<tr>
						<th class="py-1 pr-3 font-normal">Source</th>
						<th class="py-1 pr-3 font-normal">Connects to</th>
						<th class="py-1 pr-3 font-normal">How often</th>
						<th class="py-1 pr-3 font-normal">State</th>
						<th class="py-1 pr-3 font-normal">Key</th>
						<th class="py-1 pr-3 text-right font-normal">Today</th>
						<th class="py-1 text-right font-normal">Since first record</th>
					</tr>
				</thead>
				<tbody>
					{#each data.sources as s (s.key)}
						{@const fault = sourceFault(s)}
						<tr class="border-t border-slate-700/50 align-top">
							<td class="py-1.5 pr-3">
								<div class="font-semibold text-slate-100">{s.name}</div>
								<div class="text-slate-400">{s.billing}</div>
							</td>
							<td class="py-1.5 pr-3 text-slate-300">{s.connects_to}</td>
							<td class="py-1.5 pr-3 text-slate-300" title={paceHelp(s)}>
								{#each howOften(s) as line (line)}<div>{line}</div>{/each}
							</td>
							<td class="py-1.5 pr-3">
								{#if fault}
									<span class="text-amber-300">! {fault}</span>
								{:else}
									<span class="text-slate-300" title={s.detail}>{(s.state ?? (s.how === 'on demand' ? 'ready' : '—')).replace('_', ' ')}</span>
								{/if}
							</td>
							<td class="py-1.5 pr-3" class:text-amber-300={s.credential === false} class:text-slate-300={s.credential !== false}>
								{credentialText(s.credential)}
							</td>
							<td class="py-1.5 pr-3 text-right">
								{#if s.paid}
									<div class={s.today_usd == null ? 'text-amber-300' : 'text-slate-100'}>{usd(s.today_usd)}</div>
									<div class="text-slate-400">{todayDetail(s)}</div>
								{:else}
									<span class="text-slate-400">no charge</span>
								{/if}
							</td>
							<td class="py-1.5 text-right">
								{#if s.paid}
									<div class={s.since_usd == null ? 'text-amber-300' : 'text-slate-100'}>{usd(s.since_usd)}</div>
									<div class="text-slate-400">{s.since_day ? `since ${dayLabel(s.since_day, data.day)}` : s.since_usd == null ? '' : 'nothing recorded yet'}</div>
								{:else}
									<span class="text-slate-400">no charge</span>
								{/if}
							</td>
						</tr>
					{/each}
				</tbody>
			</table>
		</div>
		<p class="text-xs text-slate-400">
			X is counted from what X bills — ${data.x_prices.post_usd} per post delivered and ${data.x_prices.lookup_usd} per account
			check, at X's list prices; the invoice itself is in the X console. A refused connection is not billed. AI figures are the
			cost stored with each call, web searches included; those call records are kept {data.call_history_days} days, so an AI
			total starts at the day shown. Hover "How often" to see which setting holds each pace.
		</p>
	{/if}
</section>
