<script lang="ts">
	// Listeners → "Sources & costs": every listening source, what it connects to, how
	// often it is read, and what it has cost today and since the first record.
	import { onMount } from 'svelte';
	import { errorMessage } from '$lib/api';
	import {
		credentialText,
		dayLabel,
		every,
		getListenCosts,
		howOften,
		paceHelp,
		paceInput,
		setListenPace,
		sourceFault,
		todayDetail,
		usd,
		type ListenCosts,
		type Pace
	} from '$lib/listenCosts';

	let data = $state<ListenCosts | null>(null);
	let error = $state<string | null>(null);

	// Changing a pace (owner, 2026-12-29): one at a time, typed in seconds.
	let editing = $state<string | null>(null); // the setting being changed
	let draft = $state('');
	let paceError = $state<string | null>(null);
	let saving = $state(false);
	const changed = (p: Pace) => !!p.setting && (data?.pace_set ?? []).includes(p.setting);

	function edit(p: Pace) {
		editing = p.setting;
		draft = String(Math.round(p.seconds));
		paceError = null;
	}

	/** `reset` = remove this page's value (back to the default); else save what was typed. */
	async function save(p: Pace, reset = false) {
		if (!p.setting || saving) return;
		let value: number | null = null;
		if (!reset) {
			const got = paceInput(draft, p);
			if ('error' in got) {
				paceError = got.error;
				return;
			}
			value = got.seconds;
		}
		saving = true;
		try {
			await setListenPace({ setting: p.setting, seconds: value });
			editing = null;
			paceError = null;
			await load();
		} catch (e) {
			paceError = errorMessage(e);
		} finally {
			saving = false;
		}
	}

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
							<td class="py-1.5 pr-3 text-slate-300">
								{#if !s.pace.length}
									{#each howOften(s) as line (line)}<div>{line}</div>{/each}
								{/if}
								{#each s.pace as p (p.setting ?? p.label)}
									<div class="flex flex-wrap items-center gap-1.5" title={paceHelp(p, changed(p))}>
										{#if editing && editing === p.setting}
											<span>{s.pace.length > 1 ? `${p.label}: ` : ''}every</span>
											<input class="w-16 rounded border border-slate-600 bg-slate-900 px-1 py-0.5 text-slate-100"
												type="text" inputmode="numeric" autocomplete="off" bind:value={draft}
												aria-label="seconds between reads" disabled={saving}
												onkeydown={(e) => { if (e.key === 'Enter') void save(p); if (e.key === 'Escape') editing = null; }} />
											<span>s</span>
											<button type="button" class="text-sky-300 hover:underline" disabled={saving} onclick={() => save(p)}>save</button>
											{#if changed(p)}
												<button type="button" class="text-slate-300 hover:underline" disabled={saving}
													title="remove this page's value: back to {p.default != null ? every(p.default).replace('every ', '') : 'the default'}"
													onclick={() => save(p, true)}>default</button>
											{/if}
											<button type="button" class="text-slate-400 hover:underline" disabled={saving} onclick={() => (editing = null)}>cancel</button>
										{:else}
											<span>{s.pace.length > 1 ? `${p.label}: ` : ''}{every(p.seconds)}{changed(p) ? ' *' : ''}</span>
											{#if p.setting}
												<button type="button" class="text-sky-300 hover:underline" onclick={() => edit(p)}>change</button>
											{/if}
										{/if}
									</div>
									{#if editing && editing === p.setting && paceError}
										<div class="text-amber-300">! {paceError}</div>
									{/if}
								{/each}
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
			cost stored with each call, web searches included.
			{#if data.kept_for_good === false}
				Those call records are kept {data.call_history_days} days, so an AI total starts at the day shown.
			{:else}
				Each finished day's total is kept for good, so a total starts at the first day shown and never loses a day.
			{/if}
			"change" sets how often a source is read (from its next read: a source first finishes the wait it is in; * = changed
			here, hover for the default and the allowed range). A live stream has no pace: it is pushed as it happens.
		</p>
	{/if}
</section>
