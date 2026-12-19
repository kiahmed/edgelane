<script lang="ts">
	// Market bias for today (docs/simmer_overnight_rq_impl_spec.md §9.2). Per day: a new
	// day starts off and blank. From 10:30 ET it steers YOUR overnight-mover alerts and
	// the "with market bias" view of your paper account; the engine's call stays as is.
	import { getJSON, postJSON, errorMessage } from '$lib/api';
	import { toast } from '$lib/stores/toast.svelte';
	import { BIAS_LABEL } from '$lib/paper';

	interface BiasState {
		session_date: string;
		enabled: boolean;
		mode: 'auto' | 'manual';
		bias: string | null;
		matrix_bias: string | null;
		applies: string | null;
	}

	let st = $state<BiasState | null>(null);
	let error = $state<string | null>(null);
	let saving = $state(false);
	const LABELS = ['bullish', 'mild_bullish', 'neutral', 'mild_bearish', 'bearish'];

	async function load() {
		try {
			st = await getJSON<BiasState>('/simmer/market-bias');
			error = null;
		} catch (e) {
			error = errorMessage(e);
		}
	}

	async function save(patch: Partial<BiasState>) {
		if (!st) return;
		const next = { ...st, ...patch };
		if (next.enabled && next.mode === 'manual' && !next.bias) {
			st = next; // wait for a pick before saving
			return;
		}
		saving = true;
		try {
			st = await postJSON<BiasState>('/simmer/market-bias', {
				enabled: next.enabled,
				mode: next.mode,
				bias: next.mode === 'manual' ? next.bias : null
			});
			toast(st.enabled ? `Market bias: ${st.applies ? BIAS_LABEL[st.applies] : 'none yet'}` : 'Market bias off');
		} catch (e) {
			toast(errorMessage(e));
			await load();
		} finally {
			saving = false;
		}
	}

	$effect(() => {
		void load();
		const id = setInterval(load, 120_000); // auto mode follows Matrix during the day
		return () => clearInterval(id);
	});
</script>

<div class="card p-4">
	<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Market bias today</h2>
	<p class="mb-3 text-[0.72rem] text-slate-500">
		From 10:30 AM ET, overnight-mover calls against the market are held back (bullish / bearish) and
		closed sooner if the stock gives back half its move (any bias but neutral). Today only — it's off
		again tomorrow. Your paper account shows P&amp;L with and without it.
	</p>
	{#if error && !st}
		<p class="text-[0.72rem] text-rose-300">{error}</p>
	{:else if st}
		<label class="toggle-row cursor-pointer">
			<span>Consider the market bias today</span>
			<input
				type="checkbox"
				checked={st.enabled}
				disabled={saving}
				onchange={(e) => save({ enabled: (e.currentTarget as HTMLInputElement).checked })}
			/>
		</label>
		{#if st.enabled}
			<div class="mt-3 flex flex-wrap items-center gap-3 text-[0.74rem] text-slate-300">
				<label class="flex items-center gap-1.5">
					<input
						type="radio"
						name="bias-mode"
						checked={st.mode === 'auto'}
						disabled={saving}
						onchange={() => save({ mode: 'auto' })}
					/>
					Auto-detect (Matrix bias engine)
				</label>
				<label class="flex items-center gap-1.5">
					<input
						type="radio"
						name="bias-mode"
						checked={st.mode === 'manual'}
						disabled={saving}
						onchange={() => save({ mode: 'manual' })}
					/>
					Manual
				</label>
				{#if st.mode === 'manual'}
					<select
						class="bias-pick"
						value={st.bias ?? ''}
						disabled={saving}
						aria-label="Market bias"
						onchange={(e) => save({ bias: (e.currentTarget as HTMLSelectElement).value || null })}
					>
						<option value="" disabled>Pick a bias…</option>
						{#each LABELS as l (l)}<option value={l}>{BIAS_LABEL[l]}</option>{/each}
					</select>
				{/if}
			</div>
			<p class="mt-2 text-[0.68rem] text-slate-500">
				{#if st.mode === 'auto'}
					Matrix reads {st.matrix_bias ? BIAS_LABEL[st.matrix_bias] : 'nothing right now (not polling)'}
					— {st.matrix_bias ? 'applied from 10:30' : 'no bias applies until it does'}.
				{:else if st.applies}
					{BIAS_LABEL[st.applies]} — applied from 10:30.
				{:else}
					Pick a bias to turn it on.
				{/if}
			</p>
		{/if}
	{/if}
</div>

<style>
	.bias-pick {
		background: rgba(15, 23, 42, 0.6);
		border: 1px solid rgba(120, 140, 170, 0.3);
		border-radius: 6px;
		padding: 0.2rem 0.4rem;
		color: #e2e8f0;
	}
</style>
