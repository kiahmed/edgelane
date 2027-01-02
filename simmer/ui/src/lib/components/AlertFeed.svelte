<script lang="ts">
	// In-app alert feed (/simmer/alerts). One row per state TRANSITION (the
	// watcher fires once, with hysteresis); ack is a POST the backend applies
	// to the user's own rows. Payload carries the full component breakdown, so
	// "why did this fire" needs no recompute — surfaced via the title tooltip
	// Detail lives in a click-through dialog (AlertDetailModal), not a title
	// tooltip — the payload is the raw engine envelope and dumping it as JSON on
	// hover was unreadable at exactly the moment a decision gets made.
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { getJSON, postJSON } from '$lib/api';
	import { isTrialAlert, trialAlertHref, trialAlertText } from '$lib/listen';
	import { btcAlert, isBtcAlert } from '$lib/btc';
	import AlertDetailModal from './AlertDetailModal.svelte';
	import { ago, money, scoreClass, structureName } from '$lib/fmt';
	import { toast } from '$lib/stores/toast.svelte';
	import type { AlertErosion, AlertsResponse, SimmerAlert } from '$lib/types';

	let alerts = $state<SimmerAlert[]>([]);
	let error = $state<string | null>(null);
	let unackedOnly = $state(true);

	// Sound on a NEW alert (overnight ≥70 plays, readiness, etc). Tracks ids seen
	// so only genuinely new rows beep — not the initial load or a re-render. A
	// short WebAudio chirp avoids shipping an audio asset; muted per-browser.
	let seenIds = new Set<string>();
	let primed = false;
	let muted = $state(false);
	try {
		muted = localStorage.getItem('simmer_alert_muted') === '1';
	} catch {
		/* private mode */
	}
	// Two distinct cues so you can tell an opportunity from a warning without looking:
	//   · ENTRY (a new ready/overnight alert, or a name that turned back INTO an entry)
	//     — a short, sharp, bright rising chirp.
	//   · EXIT (an existing pick dropped to wait/skip/non-tradable) — deliberately
	//     LOUDER, LONGER and a descending TWO-STEP, so it reads as "handle this".
	// `freqSteps` set the pitch over time; `gainSteps` drive the loudness envelope,
	// so a cue can be re-articulated into SEPARATE blips (gain → ~0 between notes),
	// not just a single glide. That's what makes entry vs exit instantly tellable.
	function tone(
		freqSteps: [number, number][],
		gainSteps: [number, number][],
		dur: number,
		type: OscillatorType
	) {
		if (muted) return;
		try {
			const Ctx =
				window.AudioContext ??
				(window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
			const ac = new Ctx();
			const o = ac.createOscillator();
			const g = ac.createGain();
			o.type = type;
			g.gain.value = 0.0001;
			o.connect(g).connect(ac.destination);
			for (const [freq, at] of freqSteps) o.frequency.setValueAtTime(freq, ac.currentTime + at);
			for (const [val, at] of gainSteps) g.gain.setValueAtTime(val, ac.currentTime + at);
			o.start();
			o.stop(ac.currentTime + dur);
		} catch {
			/* autoplay/codec blocked — silent */
		}
	}
	// ENTRY — two bright ascending blips ("di-dit"), louder and sharper than the old
	// single chirp, so a new/returning opportunity is unmistakable.
	const beepEntry = () =>
		tone(
			[[988, 0], [1319, 0.12]],
			[[0.11, 0], [0.0001, 0.09], [0.11, 0.12], [0.0001, 0.22]],
			0.24,
			'triangle'
		);
	// EXIT — louder, longer, a descending three-step warning: a held pick has turned.
	const beepExit = () =>
		tone(
			[[660, 0], [494, 0.2], [370, 0.4]],
			[[0.13, 0], [0.13, 0.56], [0.0001, 0.6]],
			0.62,
			'square'
		);
	// TRIAL — a trial rule booked a test-ledger trade (admin only). Soft and round, three
	// quick rising notes: clearly not one of the two cues above, and not urgent.
	const beepTrial = () =>
		tone(
			[[523, 0], [659, 0.1], [784, 0.2]],
			[[0.09, 0], [0.0001, 0.08], [0.09, 0.1], [0.0001, 0.18], [0.09, 0.2], [0.0001, 0.34]],
			0.36,
			'sine'
		);
	// A trial alert has no detail dialog: its story is the ticker's panel on Listeners.
	const openTrial = (a: SimmerAlert) => void goto(trialAlertHref(a, resolve('/listen')));
	function toggleMute() {
		muted = !muted;
		try {
			localStorage.setItem('simmer_alert_muted', muted ? '1' : '0');
		} catch {
			/* ignore */
		}
	}
	let selected = $state<SimmerAlert | null>(null);

	export async function refresh(): Promise<void> {
		try {
			const r = await getJSON<AlertsResponse>(
				`/simmer/alerts?limit=50${unackedOnly ? '&unacknowledged_only=true' : ''}`
			);
			if (!r.supabase) {
				// Keep what is on screen: an empty list would read as "no alerts".
				error = "Can't reach the database. New alerts will appear here once it's back.";
				return;
			}
			alerts = r.alerts ?? [];
			error = null;
			// Two cues on genuinely new rows (skip the very first load): an EXIT alert
			// (a pick that turned) sounds the warning; any other new alert (ready /
			// overnight / a name that re-entered) sounds the entry chirp. A poll that
			// brings both plays both.
			const fresh = alerts.filter((a) => !seenIds.has(a.id));
			for (const a of alerts) seenIds.add(a.id);
			if (primed && fresh.length) {
				const calls = fresh.filter((a) => !isTrialAlert(a));
				if (calls.some(isWarning)) beepExit();
				if (calls.some((a) => !isWarning(a))) beepEntry();
				// its own cue, after the others when a poll brings both
				if (fresh.some(isTrialAlert)) setTimeout(beepTrial, calls.length ? 800 : 0);
			}
			primed = true;
		} catch (e) {
			error = e instanceof Error ? e.message : String(e);
		}
	}

	$effect(() => {
		void unackedOnly;
		void refresh();
	});

	// A browser plays no sound on a page that has not been clicked or typed in since it
	// loaded. Until then a new alert would arrive silently — so say so, instead of
	// letting "no sound" look like "no alert".
	let soundBlocked = $state(false);
	$effect(() => {
		const ua = (navigator as Navigator & { userActivation?: { hasBeenActive: boolean } }).userActivation;
		if (!ua || ua.hasBeenActive) return;
		soundBlocked = true;
		const unblock = () => {
			soundBlocked = false;
			window.removeEventListener('pointerdown', unblock);
			window.removeEventListener('keydown', unblock);
		};
		window.addEventListener('pointerdown', unblock);
		window.addEventListener('keydown', unblock);
		return unblock;
	});

	// As often as the cards refresh: an alert that takes most of a minute to show up
	// reads as "it did not fire".
	const POLL_MS = 15000;

	// Poll so new alerts arrive (and beep) without a reload. A background tab's timers
	// are throttled or frozen by the browser, so the moment the tab is looked at again
	// it catches up at once instead of waiting a stale interval out (what the cards'
	// poller already does).
	$effect(() => {
		const id = setInterval(() => void refresh(), POLL_MS);
		const onVisible = () => {
			if (document.visibilityState === 'visible') void refresh();
		};
		document.addEventListener('visibilitychange', onVisible);
		return () => {
			clearInterval(id);
			document.removeEventListener('visibilitychange', onVisible);
		};
	});

	async function ack(a: SimmerAlert) {
		try {
			await postJSON('/simmer/alerts/ack', { ids: [a.id] });
			alerts = alerts.filter((x) => x.id !== a.id);
		} catch (e) {
			toast(`ack failed: ${e instanceof Error ? e.message : e}`);
		}
	}

	// Something you may be holding has turned: an exit, or an overnight call that went
	// straight from one sell side to the other.
	const isWarning = (a: SimmerAlert) =>
		a.state === 'exit' ||
		(isBtcAlert(a) && a.payload?.kind === 'warning') ||
		!!(a.payload?.changed as { from_structure?: string } | undefined)?.from_structure?.startsWith('sell_');

	/** The call on the row. An exit reads "Bull Put → Wait", so the change is visible unclicked. */
	const callLabel = (a: SimmerAlert): string => {
		const x = a.payload?.exit as { from_structure?: string; to_structure?: string } | undefined;
		return a.state === 'exit' && x?.from_structure && x?.to_structure && x.from_structure !== x.to_structure
			? `${structureName(x.from_structure)} → ${structureName(x.to_structure)}`
			: structureName(a.structure);
	};

	const stateClass = (s: string) =>
		s === 'trial'
			? 'badge-directional'
			: s === 'ready'
			? 'badge-healthy'
			: s === 'overnight'
				? 'badge-thin'
				: s === 'cooling'
					? 'badge-thin'
					: 'badge-broken'; // includes `exit` — a lost pick reads as a red "manage it"

	// An earnings-window "ready" is a run-up play — flag it so it's never mistaken
	// for a plain hold-through sell.
	const isEarningsRunup = (a: SimmerAlert) =>
		!!(a.payload?.earnings as { in_window?: boolean } | undefined)?.in_window;

	// Inline erosion indicator (Feature B): a bracketed word after the call when
	// the position is moving against you. Empty bracket space = healthy. Numbers
	// live in the click-through modal; the hover title carries a quick read.
	const erosion = (a: SimmerAlert): AlertErosion | null =>
		(a.payload?.erosion as AlertErosion | null | undefined) ?? null;
	const erosionTip = (e: AlertErosion) =>
		e.level === 'deep_itm'
			? `Short strike breached — now deep in the money. Costs ${money(e.cost_now, 2)} to close vs ${money(e.entry_credit, 2)} credit taken.`
			: `Cost to close has been rising for a while: ${money(e.cost_now, 2)} vs ${money(e.entry_credit, 2)} credit (${Math.round(e.ratio * 100)}%).`;
</script>

<div class="card p-4">
	<div class="mb-2 flex items-baseline justify-between">
		<h2 class="text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Alerts</h2>
		<div class="flex items-center gap-2">
			<button
				type="button"
				class="text-[0.75rem] text-slate-400 hover:text-slate-200"
				title={muted ? 'alert sound off' : 'alert sound on'}
				onclick={toggleMute}>{muted ? '🔇' : '🔊'}</button
			>
			{#if soundBlocked && !muted}
				<span
					class="text-[0.7rem] text-amber-300"
					title="Your browser plays no sound on a page until you click or type in it. Alerts still appear; they are silent until then."
					>no sound until you click this page</span
				>
			{/if}
			<label class="flex items-center gap-1.5 text-[0.7rem] text-slate-400">
				<input type="checkbox" bind:checked={unackedOnly} />
				unread only
			</label>
		</div>
	</div>

	{#if error}
		<p class="mb-2 text-sm text-rose-300">{error}</p>
	{:else if !alerts.length}
		<p class="text-sm text-slate-400">
			Nothing yet. Alerts fire when a call appears or changes — silence is the normal state.
		</p>
	{/if}
	{#if alerts.length}
		<div class="space-y-1.5">
			{#each alerts as a (a.id)}
				<button
					class="alert-row flex w-full cursor-pointer items-center gap-2 text-left text-sm"
					type="button"
					title={isBtcAlert(a)
						? String(a.payload?.text ?? 'Click to open Bitcoin on Listeners')
						: isTrialAlert(a)
						? 'A trial rule booked a trade in the test ledger — not a signal. Click to open this ticker on Listeners'
						: 'Click to see what this alert means and what to do'}
					onclick={() => (isTrialAlert(a) || isBtcAlert(a) ? openTrial(a) : (selected = a))}
				>
					{#if isBtcAlert(a)}
						{@const b = btcAlert(a)}
						<span class="pill {b.tone}">{b.pill}</span>
						<span class="text-[0.7rem] text-slate-200">{b.text}</span>
						<span class="ml-auto text-[0.7rem] text-slate-300">{ago(a.created_at)}</span>
					{:else}
						<span class="pill {stateClass(a.state)}">{a.state}</span>
						<span class="font-bold">{a.symbol}</span>
						<span class="text-[0.7rem] text-slate-300">{a.expiration}</span>
					{/if}
					{#if isTrialAlert(a)}
						<span class="text-[0.7rem] text-slate-300">
							{trialAlertText(a)}{#if a.replaces}
								<span class="text-slate-400" title="A newer trial trade on this ticker took the place of its last alert">(overwrote last alert)</span>
							{/if}
						</span>
						<span class="ml-auto text-[0.7rem] text-slate-400">test ledger</span>
						<span class="text-[0.7rem] text-slate-300">{ago(a.created_at)}</span>
					{/if}
					{#if a.structure}
						<span class="text-[0.7rem] text-slate-300">
							{callLabel(a)}{#if a.replaces}
								<span class="text-slate-400" title="A newer call on this ticker took the place of its last alert">(overwrote last alert)</span>
							{/if}
						</span>
					{/if}
					{#if erosion(a)}
						{@const e = erosion(a)!}
						<span
							class="text-[0.7rem] font-semibold {e.level === 'deep_itm'
								? 'text-rose-400'
								: 'text-amber-300'}"
							title={erosionTip(e)}
						>
							({e.level === 'deep_itm' ? 'deep ITM' : 'eroding'})
						</span>
					{/if}
					{#if isEarningsRunup(a)}
						<span
							class="rounded border border-amber-500/40 bg-amber-500/10 px-1.5 py-0.5 text-[0.62rem] font-semibold text-amber-300"
							title="Earnings run-up play — sell the drift, CLOSE BEFORE THE PRINT. Never hold through earnings."
						>
							⚡ earnings · close before print
						</span>
					{/if}
					<!-- Snapshot at fire time. The card beside it shows the CURRENT score,
					     which drifts away within minutes — an alert that fired at 70 sitting
					     next to a card reading 55 is the engine working, not a mismatch. -->
					{#if !isTrialAlert(a) && !isBtcAlert(a)}
						<span
							class="ml-auto font-mono text-xs {scoreClass(a.score)}"
							title="Score when this alert fired — the card shows the current score, which moves"
							>{money(a.score, 0)}</span
						>
						<span class="text-[0.7rem] text-slate-300">at fire</span>
						<span class="text-[0.7rem] text-slate-300">{ago(a.created_at)}</span>
					{/if}
					{#if !a.acknowledged}
						<!-- stopPropagation: ack must not also open the detail dialog -->
						<span
							class="btn"
							role="button"
							tabindex="0"
							title="Acknowledge"
							onclick={(e) => {
								e.stopPropagation();
								ack(a);
							}}
							onkeydown={(e) => {
								if (e.key === 'Enter' || e.key === ' ') {
									e.preventDefault();
									e.stopPropagation();
									ack(a);
								}
							}}>ack</span
						>
					{/if}
				</button>
			{/each}
		</div>
	{/if}
</div>

<AlertDetailModal alert={selected} onclose={() => (selected = null)} />
