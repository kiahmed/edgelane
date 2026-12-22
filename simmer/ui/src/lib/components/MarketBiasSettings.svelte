<script lang="ts">
	// Market bias for today (docs/simmer_path_b_spec.md §9.2). Per day: a new
	// day starts on, on Auto. From 10:00 ET it steers YOUR overnight-mover alerts and the "with
	// market bias" view of your paper account; the engine's own call stays as is.
	import { getJSON, postJSON, errorMessage } from '$lib/api';
	import { toast } from '$lib/stores/toast.svelte';
	import { BIAS_LABEL } from '$lib/paper';

	interface Reading {
		settled: string | null;
		latest: string | null;
		at: string | null;
		changes: number;
		detail: { equal_pct?: number; advancers?: number; measured?: number; symbol?: string };
	}
	interface Applies {
		label: string;
		mode: 'auto' | 'manual';
		source: string | null;
	}
	interface BiasState {
		session_date: string;
		enabled: boolean;
		mode: 'auto' | 'manual';
		source: 'rq_breadth' | 'matrix';
		bias: string | null;
		applies: Applies | null;
		readings: Record<'rq_breadth' | 'matrix', Reading>;
		from: string;
	}

	let st = $state<BiasState | null>(null);
	let error = $state<string | null>(null);
	let saving = $state(false);
	const LABELS = ['bullish', 'mild_bullish', 'neutral', 'mild_bearish', 'bearish'];
	const SOURCE_LABEL = { rq_breadth: 'RQ breadth', matrix: 'Engine bias' };

	async function load() {
		try {
			st = await getJSON<BiasState>('/simmer/market-bias');
			error = null;
		} catch (e) {
			error = errorMessage(e);
		}
	}

	// Every change is saved as chosen — the toggle alone, a mode, a source, a label.
	async function save(patch: Partial<BiasState>) {
		if (!st) return;
		const next = { ...st, ...patch };
		saving = true;
		try {
			st = await postJSON<BiasState>('/simmer/market-bias', {
				enabled: next.enabled,
				mode: next.mode,
				source: next.source,
				bias: next.mode === 'manual' ? next.bias : null
			});
			toast(
				!st.enabled
					? 'Market bias off'
					: st.applies
						? `Market bias: ${BIAS_LABEL[st.applies.label]}`
						: 'Market bias on — nothing applies yet'
			);
		} catch (e) {
			toast(errorMessage(e));
			await load();
		} finally {
			saving = false;
		}
	}

	const readingText = (src: 'rq_breadth' | 'matrix') => {
		const r = st?.readings?.[src];
		if (!r || !r.latest) return 'no reading yet';
		const now = r.settled ? BIAS_LABEL[r.settled] : 'none (no fresh reading)';
		const pct =
			src === 'rq_breadth' && r.detail?.equal_pct != null
				? ` · ${r.detail.advancers}/${r.detail.measured} names up`
				: '';
		const moving = r.latest !== r.settled ? ` · now reading ${BIAS_LABEL[r.latest]}, not settled` : '';
		return `${now}${pct}${moving}`;
	};

	$effect(() => {
		void load();
		const id = setInterval(load, 60_000); // auto readings move during the day
		return () => clearInterval(id);
	});
</script>

<div class="card p-4">
	<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Market bias today</h2>
	<p class="mb-3 text-[0.72rem] text-slate-500">
		From 10:00 AM ET, no new overnight-mover trade is opened against the market's direction; it goes
		in later if the direction turns neutral or its way. A change here is for today only: every day
		starts on, on Auto. Your paper account shows P&amp;L with and without it.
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
					Auto-detect
				</label>
				{#if st.mode === 'auto'}
					<select
						class="bias-pick"
						value={st.source}
						disabled={saving}
						aria-label="Auto source"
						onchange={(e) =>
							save({ source: (e.currentTarget as HTMLSelectElement).value as BiasState['source'] })}
					>
						<option value="rq_breadth">RQ breadth (Nasdaq-100 names up)</option>
						<option value="matrix">Engine bias</option>
					</select>
				{/if}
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
			<p class="mt-2 text-[0.68rem] leading-relaxed text-slate-500">
				{#if st.mode === 'auto'}
					{SOURCE_LABEL[st.source]}: {readingText(st.source)}. A new reading counts once it has held 15
					minutes.
				{:else if st.bias}
					{BIAS_LABEL[st.bias]} — applied from {st.from}. Also closes a trade against it if the stock
					gives back half its move.
				{:else}
					Pick a bias — nothing applies until you do.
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
