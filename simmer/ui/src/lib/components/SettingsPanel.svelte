<script lang="ts">
	// Consumer settings are intentionally TINY: a risk-appetite preset (an
	// alert-strictness bar over the SHARED engine's output) and notifications.
	// Engine behavior — DTE window, strike delta, structures, regime, soft
	// vetoes — is admin-global (Supabase simmer_engine_settings), never per user, so a
	// consumer can't alter what the engine finds/validates. Presets only filter
	// the already-analyzed result, and only tighten (never loosen) the floors.
	import { settingsStore, PRESETS, type Preset } from '$lib/stores/settings.svelte';
	import { toast } from '$lib/stores/toast.svelte';
	import { onMount } from 'svelte';
	import { EMAIL_KINDS, emailBox, emailPatch, type EmailKind } from '$lib/alertEmail';
	import { getListenAccess } from '$lib/listen';
	import MarketBiasSettings from './MarketBiasSettings.svelte';

	const s = $derived(settingsStore.settings);

	const presetLabel: Record<Preset, string> = {
		conservative: 'Conservative',
		balanced: 'Balanced',
		aggressive: 'Aggressive'
	};
	const presetBlurb: Record<Preset, string> = {
		conservative: 'Fewest, strictest alerts — only the richest, highest-conviction setups.',
		balanced: 'The engine default. Where calibration has the most data.',
		aggressive: 'More alerts — a lower bar on the same validated setups.'
	};

	async function applyPreset(p: Preset) {
		const err = await settingsStore.applyPreset(p);
		toast(err ?? `${presetLabel[p]} preset applied`);
	}

	async function toggleNotify(on: boolean) {
		const err = await settingsStore.save({ notify_email: on });
		toast(err ?? (on ? 'Email alerts on' : 'Email alerts off'));
	}

	// Bitcoin is on the Listeners page, which only an admin can open
	let bitcoin = $state(false);
	onMount(() => void getListenAccess().then((r) => (bitcoin = r.admin === true)).catch(() => {}));

	async function toggleEmailKind(k: EmailKind, label: string, on: boolean) {
		const err = await settingsStore.save(emailPatch(s, k, on));
		toast(err ?? `${label}: email ${on ? 'on' : 'off'}`);
	}

	async function toggleOvernightAlert(on: boolean) {
		const err = await settingsStore.save({ notify_overnight: on });
		toast(err ?? (on ? 'Overnight play alerts on' : 'Overnight play alerts off'));
	}

	let showRqInfo = $state(false);     // the "what is RelativeQs" popover

	async function toggleImportRq(on: boolean) {
		const err = await settingsStore.save({ import_rq_overnight: on });
		toast(err ?? (on ? 'Overnight import on' : 'Overnight import off'));
	}
	async function toggleAnalyzeAll(on: boolean) {
		const err = await settingsStore.save({ overnight_analyze_all: on });
		toast(
			err ?? (on ? 'Overnight analysis: all watchlist items' : 'Overnight analysis: imported names only')
		);
	}
</script>

<div class="space-y-4">
	<!-- Risk preset — the only engine-adjacent control, and it only sets the alert bar -->
	<div class="card p-4">
		<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Risk preset</h2>
		<p class="mb-3 text-[0.72rem] text-slate-400">
			How strict your alert bar is on the engine's shared analysis. It filters results — it does
			not change what the engine finds or how it validates.
		</p>
		<div class="grid gap-3 sm:grid-cols-3">
			{#each Object.keys(PRESETS) as p (p)}
				{@const preset = p as Preset}
				<button
					type="button"
					class="rounded-xl border p-3 text-left transition-colors {s.risk_profile === preset
						? 'border-emerald-500/50 bg-emerald-500/10'
						: 'border-slate-700/50 hover:border-slate-500/60'}"
					disabled={settingsStore.saving}
					onclick={() => applyPreset(preset)}
				>
					<div class="mb-1 font-bold text-slate-100">{presetLabel[preset]}</div>
					<div class="text-[0.72rem] leading-snug text-slate-400">{presetBlurb[preset]}</div>
					<div class="mt-2 font-mono text-[0.65rem] text-slate-400">
						score ≥ {PRESETS[preset].min_score} · IV% ≥ {PRESETS[preset].min_iv_percentile}
					</div>
				</button>
			{/each}
		</div>
	</div>

	<!-- Overnight movers (docs/simmer_path_b_spec.md §C) -->
	<div class="card p-4">
		<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">
			Overnight movers
		</h2>
		<p class="mb-3 text-[0.72rem] text-slate-400">
			<span class="relative inline-block">
				<button
					type="button"
					class="cursor-help font-bold text-violet-300 underline decoration-dotted underline-offset-2"
					aria-expanded={showRqInfo}
					onclick={() => (showRqInfo = !showRqInfo)}>RelativeQs's biggest overnight movers</button
				>
				{#if showRqInfo}
					<span
						class="absolute left-0 top-full z-10 mt-1 block w-64 rounded-lg border border-violet-500/30 bg-slate-900 p-2.5 text-[0.68rem] leading-relaxed font-normal text-slate-300 shadow-lg">
						<strong class="text-violet-200">RelativeQs</strong> is a proprietary pre-market scanner
						(our sibling app) that tracks the <strong>Nasdaq-100</strong> and surfaces the names that
						gapped the most overnight — the biggest movers into the open. Simmer imports its ≥2%
						movers for the catalyst read.
					</span>
				{/if}</span
			>
			(≥2%) are analyzed just before the open and once the market opens for a sell / wait / skip
			call — shown in each card's Overnight tab. It's a separate, read-only overlay; it never
			changes the regular readiness score or its gates.
		</p>
		<label class="toggle-row cursor-pointer">
			<span>Import RelativeQs overnight moves into my watchlist</span>
			<input
				type="checkbox"
				checked={s.import_rq_overnight ?? false}
				disabled={settingsStore.saving}
				onchange={(e) => toggleImportRq((e.currentTarget as HTMLInputElement).checked)}
			/>
		</label>
		<label class="toggle-row mt-2 cursor-pointer">
			<span>Run overnight analysis on my overnight-mover watchlist names</span>
			<input
				type="checkbox"
				checked={s.overnight_analyze_all ?? true}
				disabled={settingsStore.saving}
				onchange={(e) => toggleAnalyzeAll((e.currentTarget as HTMLInputElement).checked)}
			/>
		</label>
	</div>

	<MarketBiasSettings />

	<!-- Notifications -->
	<div class="card p-4">
		<h2 class="mb-2 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Notifications</h2>
		<label class="toggle-row cursor-pointer">
			<span>Email my alerts</span>
			<input
				type="checkbox"
				checked={s.notify_email ?? false}
				disabled={settingsStore.saving}
				onchange={(e) => toggleNotify((e.currentTarget as HTMLInputElement).checked)}
			/>
		</label>
		{#each EMAIL_KINDS.filter((k) => bitcoin || k.key !== 'crypto') as k (k.key)}
			<label class="toggle-row cursor-pointer pl-4" title={k.help}>
				<span>{k.label}</span>
				<input
					type="checkbox"
					checked={emailBox(s, k.key)}
					disabled={settingsStore.saving || !s.notify_email}
					onchange={(e) => toggleEmailKind(k.key, k.label, (e.currentTarget as HTMLInputElement).checked)}
				/>
			</label>
		{/each}
		{#if settingsStore.emailFault}
			<p class="text-xs text-amber-300">! Your last alert was not emailed: {settingsStore.emailFault}.</p>
		{/if}
		<label class="toggle-row mt-2 cursor-pointer">
			<span>Overnight play alerts (confidence ≥70)</span>
			<input
				type="checkbox"
				checked={s.notify_overnight ?? true}
				disabled={settingsStore.saving}
				onchange={(e) => toggleOvernightAlert((e.currentTarget as HTMLInputElement).checked)}
			/>
		</label>
	</div>

	<p class="px-1 text-[0.68rem] leading-relaxed text-slate-400">
		Engine behavior — DTE window, strike delta, structures, regime, and the safety gates — is set
		globally by the operator. It's the same validated engine for everyone; your settings only
		filter what you're alerted on.
	</p>
</div>
