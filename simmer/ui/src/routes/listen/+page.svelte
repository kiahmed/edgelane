<script lang="ts">
	// Path A2 listeners — the admin flow page (spec §18.7). What every listener
	// heard, today's story per ticker, and each item's path through the steps
	// filter → verdict (one LLM read) → stock → options → decision. Stage 2: a would-trade books paper trades → paper.
	import { errorMessage } from '$lib/api';
	import BtcPanel from '$lib/components/BtcPanel.svelte';
	import { BTC, btcFaults, setBtcRoundTheClock } from '$lib/btc';
	import ListenCosts from '$lib/components/ListenCosts.svelte';
	import {
		LISTENER_LABEL,
		paneTabs,
		type PaneKey,
		LISTENER_ORDER,
		OUTCOME_LABEL,
		addListenSource,
		addPendingNote,
		removePendingStory,
		pendingLine,
		pendingLookupLine,
		dueSoon,
		NOTE_MAX,
		NOTE_GOES_TO,
		type PendingStory,
		type PendingProposed,
		deskRead,
		deskTickers,
		fmtLag,
		getListenAccess,
		firstTicker,
		LAST_TICKER_KEY,
		trialAlertFault,
		getListenOverview,
		getListenReport,
		getListenTicker,
		getListenLlmCalls,
		setListenExcluded,
		windowBanner,
		callsForStep,
		LLM_STEPS,
		pillHelp,
		leadSeconds,
		orderedSteps,
		setListenSourceEnabled,
		stateTone,
		STEP_LEGEND,
		stepTitle,
		OUTCOME_HELP,
		outcomeKey,
		tickerChipHelp,
		storyMark,
		storyNote,
		lineMark,
		directionMark,
		deskMark,
		itemResult,
		moveReasons,
		TIER_HELP,
		sourceHelp,
		addedMessage,
		coverageLabel,
		handlePlaceholder,
		handlePrefix,
		removeConfirm,
		removeListenSource,
		removedMessage,
		sourceName,
		coverageReason,
		coverageSummary,
		coverageTone,
		isNotRead,
		lastDelivery,
		itemPaper,
		paperLine,
		testLine,
		promotionLine,
		moveLine,
		itemMove,
		itemTest,
		trialLine,
		itemLine,
		itemTrial,
		itemTier,
		platformLabel,
		RECORD_ONLY,
		RECORD_ONLY_HELP,
		REPO_ADDED,
		repoDocs,
		repoFault,
		repoNoteFor,
		repoScanNote,
		repoStatus,
		signed,
		type FlowItem,
		type ListenOverview,
		type ListenReport,
		type ListenSource,
		type ListenerHealth,
		type RepoSource,
		type LlmCall,
		type TickerDetail
	} from '$lib/listen';

	const PLATFORMS = ['x', 'wire', 'edgar', 'benzinga', 'ir', 'rss', 'stocktwits', 'web'];

	let admin = $state<boolean | null>(null);
	let overview = $state<ListenOverview | null>(null);
	let view = $state<'listen' | 'costs'>('listen');   // the page's two views
	// the selected ticker's right-hand pane: what was heard, or its sources (kept while
	// moving between tickers, so a run of source fixes does not jump back each time)
	let pane = $state<PaneKey>('heard');
	let detail = $state<TickerDetail | null>(null);
	let report = $state<ListenReport | null>(null);
	let selected = $state<string | null>(null);
	let error = $state<string | null>(null);
	let openStep = $state<Record<string, string>>({}); // item id → step name shown
	// item id → its saved LLM calls (prompt + raw response), fetched on demand
	let llmCalls = $state<Record<string, LlmCall[] | 'loading' | { error: string }>>({});
	let busy = $state(false);
	let form = $state({ platform: 'x', handle: '', label: '' });
	let formMsg = $state<string | null>(null);
	let repoForm = $state({ handle: '', label: '' });
	let repoMsg = $state<string | null>(null);
	let repoOpen = $state<Record<string, boolean>>({}); // repo item id → its documents shown

	const tickers = $derived(Object.keys(overview?.tickers ?? {}).sort());
	const btc = $derived(overview?.btc ?? null); // always shown, after the tickers
	const openable = $derived(btc ? [...tickers, BTC] : tickers);
	const desk = $derived(overview?.desk ?? null);
	const repos = $derived(overview?.repos ?? null);
	const chips = $derived.by(() => {
		const ls = overview?.listeners ?? {};
		const names = [...LISTENER_ORDER.filter((n) => n in ls), ...Object.keys(ls).filter((n) => !(LISTENER_ORDER as readonly string[]).includes(n))];
		const out: { name: string; h: ListenerHealth }[] = names.map((n) => ({ name: n, h: ls[n] }));
		if (overview?.llm) out.push({ name: 'llm', h: overview.llm });
		return out;
	});

	async function loadOverview() {
		try {
			overview = await getListenOverview();
			error = null;
			// a link from a dashboard alert names its ticker (?ticker=): open that panel
			// … else the ticker opened last time, if it is still listened to; else the first
			if (!selected && openable.length)
				selected = typeof window !== 'undefined' ? firstTicker(window.location.search, savedTicker(), openable) : openable[0];
		} catch (e) {
			error = errorMessage(e);
		}
	}

	// A ticker panel that could not be read is told as that — never shown as a ticker
	// with no sources and no story (owner, 2026-12-29: MSTR looked empty during an
	// outage). The last good reading of the SAME ticker stays on screen, marked.
	let detailError = $state<string | null>(null);
	async function loadDetail() {
		if (!selected) return;
		const want = selected;
		try {
			const got = await getListenTicker(want);
			if (want !== selected) return; // another ticker was picked meanwhile
			detail = got;
			detailError = null;
		} catch (e) {
			if (want !== selected) return;
			if (detail?.ticker !== want) detail = null;
			detailError = errorMessage(e);
		}
	}

	async function loadReport() {
		try {
			report = await getListenReport(5);
		} catch {
			report = null;
		}
	}

	async function refresh() {
		if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
		await loadOverview();
		await loadDetail();
	}

	$effect(() => {
		getListenAccess()
			.then((r) => (admin = r.admin))
			.catch(() => (admin = false));
	});

	$effect(() => {
		if (!admin) return;
		void refresh();
		void loadReport();
		const id = setInterval(refresh, 10_000);
		const rid = setInterval(loadReport, 60_000);
		const onVis = () => {
			if (document.visibilityState === 'visible') void refresh();
		};
		document.addEventListener('visibilitychange', onVis);
		return () => {
			clearInterval(id);
			clearInterval(rid);
			document.removeEventListener('visibilitychange', onVis);
		};
	});

	// The last ticker opened is kept in this browser (private mode or a full store: it
	// is simply not remembered).
	function savedTicker(): string | null {
		try {
			return localStorage.getItem(LAST_TICKER_KEY);
		} catch {
			return null;
		}
	}

	function pick(t: string) {
		selected = t;
		try {
			localStorage.setItem(LAST_TICKER_KEY, t);
		} catch {
			/* not remembered */
		}
		detail = null;
		detailError = null;
		// a note half typed for one ticker is never saved to the next one picked
		note = { text: '', date: '', url: '' };
		noteMsg = null;
		void loadDetail();
	}

	function toggleStep(item: FlowItem, name: string) {
		openStep = { ...openStep, [item.id]: openStep[item.id] === name ? '' : name };
	}

	async function loadLlm(item: FlowItem) {
		llmCalls = { ...llmCalls, [item.id]: 'loading' };
		try {
			const r = await getListenLlmCalls(item.id);
			llmCalls = { ...llmCalls, [item.id]: r.calls };
		} catch (e) {
			llmCalls = { ...llmCalls, [item.id]: { error: errorMessage(e) } };
		}
	}

	async function setExcluded(t: string, excluded: boolean) {
		busy = true;
		formMsg = null;
		try {
			await setListenExcluded({ ticker: t, excluded });
			if (excluded && selected === t) {
				selected = null;
				detail = null;
			}
			await loadOverview();
		} catch (e) {
			formMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}

	let btcMsg = $state<string | null>(null);
	async function switchBtc(on: boolean) {
		busy = true;
		btcMsg = null;
		try {
			await setBtcRoundTheClock(on);
			await loadOverview();
		} catch (e) {
			btcMsg = `Not saved: ${errorMessage(e)}`;
		} finally {
			busy = false;
		}
	}

	async function toggleSource(s: ListenSource) {
		busy = true;
		try {
			await setListenSourceEnabled({ ticker: s.ticker, platform: s.platform, handle: s.handle, enabled: !s.enabled });
			await loadDetail();
		} catch (e) {
			formMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}

	async function removeSource(s: ListenSource) {
		if (!confirm(removeConfirm(s))) return;
		busy = true;
		formMsg = null;
		try {
			await removeListenSource({ ticker: s.ticker, platform: s.platform, handle: s.handle });
			formMsg = removedMessage(s);
			await loadDetail();
		} catch (e) {
			formMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}

	async function addSource(ev: SubmitEvent) {
		ev.preventDefault();
		if (!selected || !form.handle.trim()) return;
		busy = true;
		formMsg = null;
		try {
			const res = await addListenSource({
				ticker: selected,
				platform: form.platform,
				handle: form.handle.trim(),
				label: form.label.trim() || undefined
			});
			form = { ...form, handle: '', label: '' };
			formMsg = addedMessage(res?.not_read);
			await loadDetail();
		} catch (e) {
			formMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}

	// ---- what is pending for the ticker: the note box and the engine's own lookup
	let note = $state({ text: '', date: '', url: '' });
	let noteMsg = $state<string | null>(null);
	async function addNote(ev: SubmitEvent) {
		ev.preventDefault();
		if (!selected || !note.text.trim()) return;
		busy = true;
		noteMsg = null;
		try {
			await addPendingNote({
				ticker: selected,
				text: note.text.trim(),
				date: note.date || undefined,
				url: note.url.trim() || undefined
			});
			note = { text: '', date: '', url: '' };
			noteMsg = 'Saved.';
			await loadDetail();
			void refresh();
		} catch (e) {
			noteMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}
	async function removeNote(s: PendingStory) {
		if (!selected) return;
		if (!confirm(s.origin === 'note' ? 'Remove this note?' : 'Remove this found item? The next lookup may find it again.')) return;
		busy = true;
		noteMsg = null;
		try {
			await removePendingStory({ ticker: selected, id: s.id });
			await loadDetail();
			void refresh();
		} catch (e) {
			noteMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}
	// a source the check named: added only when asked (an X account costs per post)
	async function addProposed(p: PendingProposed) {
		if (!selected) return;
		busy = true;
		noteMsg = null;
		try {
			const res = await addListenSource({ ticker: selected, platform: p.platform, handle: p.handle, label: p.label || undefined });
			noteMsg = addedMessage(res?.not_read);
			await loadDetail();
		} catch (e) {
			noteMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}

	// ---- repo watch: its organisations are market-desk sources (ticker '*')
	async function repoAct(fn: () => Promise<unknown>, done: string | null) {
		busy = true;
		repoMsg = null;
		try {
			await fn();
			repoMsg = done;
			await loadOverview();
		} catch (e) {
			repoMsg = errorMessage(e);
		} finally {
			busy = false;
		}
	}

	function toggleRepo(s: RepoSource) {
		return repoAct(
			() => setListenSourceEnabled({ ticker: '*', platform: 'github', handle: s.handle, enabled: !s.enabled }),
			s.enabled ? `Paused ${sourceName(s)}.` : `Resumed ${sourceName(s)}: it is checked within a minute.`
		);
	}

	function removeRepo(s: RepoSource) {
		if (!confirm(removeConfirm(s))) return;
		return repoAct(() => removeListenSource({ ticker: '*', platform: 'github', handle: s.handle }), removedMessage(s));
	}

	function addRepo(ev: SubmitEvent) {
		ev.preventDefault();
		const handle = repoForm.handle.trim();
		if (!handle) return;
		return repoAct(async () => {
			await addListenSource({ ticker: '*', platform: 'github', handle, label: repoForm.label.trim() || undefined });
			repoForm = { handle: '', label: '' };
		}, REPO_ADDED);
	}

	function day(iso?: string | null): string {
		if (!iso) return '—';
		const d = new Date(iso);
		return Number.isNaN(d.getTime())
			? '—'
			: d.toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'America/New_York' });
	}

	function time(iso?: string | null): string {
		if (!iso) return '—';
		const d = new Date(iso);
		return Number.isNaN(d.getTime())
			? '—'
			: d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', second: '2-digit', timeZone: 'America/New_York' });
	}

	function arrow(d?: string | null): string {
		return d === 'up' ? '▲' : d === 'down' ? '▼' : '·';
	}

	function reportRows(r: ListenReport | null): [string, string][] {
		if (!r) return [];
		return Object.entries(r)
			.filter(([k, v]) => k !== 'ok' && (typeof v === 'number' || typeof v === 'string'))
			.map(([k, v]): [string, string] => [
				k.replaceAll('_', ' '),
				typeof v === 'number' ? String(Math.round(v * 100) / 100) : String(v)
			]);
	}
</script>

{#if admin === null}
	<p class="text-sm text-slate-400">Loading…</p>
{:else if !admin}
	<p class="text-sm text-slate-400">This page is for the Simmer admin.</p>
{:else}
	<div class="space-y-4">
		<div class="flex flex-wrap items-baseline gap-2">
			<h2 class="text-lg font-semibold text-slate-100">Listeners</h2>
			<span class="flex gap-1 text-xs" role="tablist">
				{#each [['listen', 'Listening'], ['costs', 'Sources & costs']] as [key, label] (key)}
					<button type="button" role="tab" aria-selected={view === key}
						class="rounded px-2 py-0.5 {view === key ? 'bg-slate-700 text-slate-100' : 'text-slate-400 hover:text-slate-100'}"
						title={key === 'costs' ? 'what each source connects to, how often it is read, and what it has cost' : 'the listeners, the tickers and what was heard'}
						onclick={() => (view = key as 'listen' | 'costs')}>{label}</button>
				{/each}
			</span>
			<span class="text-xs text-slate-400" title="news paper trades are simulated; the counts are since the engine last started">
				{overview ? paperLine(overview.paper) : ''}
				{#if overview?.test_paper}<span title="a volume move that the stock and the options both confirmed, with no news found, is not a signal. It is booked in a separate test ledger — no user's paper account — to show what the 'needs a reason' rule keeps out. Same contract choice and exits as a news paper trade. Totals cover the last 90 days.">{testLine(overview.test_paper)}</span>{/if}
				{#if overview?.trial}<span title="looser rules are tried here before any of them is used for real: each books into its own part of the test ledger — no user's paper account, not a signal — and never changes what an item ended as. Longer window: a headline's stock check goes on past the live window. Own earlier headline: a qualifying volume move takes our own earlier headline as its reason. Options not required: the stock confirmed and the options do not contradict. Same contract choice and exits as a news paper trade. Totals cover the last 90 days. A booked trial trade also shows as a 'trial' alert on your dashboard (yours only), with its own sound; clicking it opens the ticker here.">{trialLine(overview.trial)}</span>{/if}
				{#if promotionLine(overview?.promotion)}
					{@const pr = promotionLine(overview?.promotion)}
					<span class:text-rose-300={pr?.tone === 'bad'} title={pr?.title}>{pr?.text}</span>
				{/if}
				{#if overview && moveLine(overview.move_paper)}<span title="paper trades booked for users while the confirmed-move rule had passed its bar, after the spread and fees. Paper only — never sent to a broker">{moveLine(overview.move_paper)}</span>{/if}
				{#if overview && trialAlertFault(overview.trial)}<span class="text-amber-300" title="A trial trade is still booked and shown on this page; only its dashboard alert is affected">{trialAlertFault(overview.trial)}</span>{/if}
				{#if overview && !overview.enabled}<span class="text-amber-300" title="the listening switch is off (settings row path_a_listen)">Listening is off.</span>{/if}
				{#if overview && overview.enabled && overview.lease_held === false}<span class="text-amber-300" title="only the engine holding the run lock listens; another copy holds it or it is starting">Waiting for the engine lease.</span>{/if}
			</span>
		</div>

		{#if view === 'costs'}
			<ListenCosts />
		{:else}
		{#if error}<p class="text-sm text-rose-300">{error}</p>{/if}
		{#if windowBanner(overview?.window)}
			<p class="rounded border border-slate-700 bg-slate-800/60 px-3 py-2 text-sm text-slate-300"
				title="listening runs 07:00–16:00 ET on trading days; outside it only the repo watch and, when switched on, Bitcoin are listened to">
				{windowBanner(overview?.window, !!btc?.listening)}
			</p>
		{/if}

		<div class="flex flex-wrap gap-2">
			{#each chips as c (c.name)}
				<span class="pill chip chip-{stateTone(c.h?.state)}" title={pillHelp(c.name, c.h)}>
					<span class="dot"></span>
					{LISTENER_LABEL[c.name] ?? c.name}
					<span>{(c.h?.state ?? '?').replace('_', ' ')}</span>
					{#if c.h?.items_today}<span>· {c.h.items_today}</span>{/if}
				</span>
			{/each}
		</div>
		{#if overview?.warnings?.length}
			<ul class="space-y-0.5 text-xs text-amber-300">
				{#each overview.warnings as w, i (i)}<li>{w}</li>{/each}
			</ul>
		{/if}
		{#if overview?.x_checks}
			{@const xc = overview.x_checks}
			<p class="text-xs text-slate-400" title="X bills per post read and per account check; a unit is one of either. The daily cap stops reads, not the listener.">
				X today: {xc.posts_today ?? 0} posts read + {xc.lookups_today ?? 0} account checks
				= {xc.units_today ?? 0}/{xc.daily_cap_units ?? '—'} units (resets at ET midnight)
				{#if xc.last_error}<span class="text-amber-300"> · last check: {xc.last_error}</span>{/if}
			</p>
		{/if}

		<div class="flex flex-wrap gap-1">
			{#each tickers as t (t)}
				<button type="button" class="sub-tab" class:active={t === selected} onclick={() => pick(t)}
					title={tickerChipHelp(t, overview?.tickers[t])}>
					{#if storyMark(overview?.tickers[t]?.story)}
						{@const sm = storyMark(overview?.tickers[t]?.story)}
						<span class="mr-1 text-[0.65rem]" class:text-emerald-300={sm?.confirmed && sm?.direction === 'up'} class:text-rose-300={sm?.confirmed && sm?.direction === 'down'}
							class:text-slate-300={!sm?.confirmed}>{sm?.glyph}</span>
					{/if}
					{#if dueSoon(overview, t)}<span class="mr-1 text-[0.7rem] text-amber-300" title="something is due today or tomorrow — see What's pending">◷</span>{/if}
					{t}
					{#if overview?.tickers[t]?.on_demand}<span class="ml-1 text-sky-300">◆</span>{/if}
					{#if overview?.tickers[t]?.rq}<span class="ml-1 text-[0.6rem] text-slate-400">RQ</span>{/if}
					{#if overview?.tickers[t]?.counts?.would_trade}<span class="ml-1 text-emerald-300">●</span>{/if}
					{#if overview?.tickers[t]?.not_read}<span class="ml-1 font-bold text-amber-300">!</span>{/if}
				</button>
			{:else}
				<p class="text-sm text-slate-400">No watched tickers yet.</p>
			{/each}
			{#if btc}
				<button type="button" class="sub-tab" class:active={selected === BTC} onclick={() => pick(BTC)}
					title="Bitcoin — always listened to in market hours{btc.round_the_clock ? ', and 24/7' : ''}">
					Bitcoin
					{#if btc.signal}<span class="ml-1" class:text-emerald-300={btc.signal.side === 'buy'} class:text-rose-300={btc.signal.side === 'sell'}>{btc.signal.side.toUpperCase()}</span>{/if}
					{#if btcFaults(btc).length}<span class="ml-1 font-bold text-amber-300">!</span>{/if}
				</button>
			{/if}
		</div>
		{#if overview?.excluded?.length}
			<p class="flex flex-wrap items-center gap-1 text-xs text-slate-400"
				title="tickers you stopped listening to — never watched, even on a watchlist or RQ">
				Not listened to:
				{#each overview.excluded as t (t)}
					<span class="pill" title="{t} is not listened to">
						{t}
						<button type="button" class="ml-1 text-sky-300 hover:underline" disabled={busy}
							title="start listening to {t} again (within a minute)"
							onclick={() => setExcluded(t, false)}>listen again</button>
					</span>
				{/each}
			</p>
		{/if}

		{#if selected === BTC && btc}
			<BtcPanel {btc} {detail} {detailError} {busy} message={btcMsg} bind:pane onswitch={switchBtc} />
		{:else if selected}
			{@const d = detail}
			{@const reasons = moveReasons(d?.items)}
			{#if detailError}
				<p class="text-sm text-amber-300">
					! {selected} could not be read ({detailError}) — trying again every few seconds.
					{d ? 'Below is the last reading that worked.' : 'Nothing is shown until it can be read.'}
				</p>
			{/if}
			<div class="grid gap-4 md:grid-cols-3">
				<section class="card space-y-2 p-3 md:col-span-1">
					<h3 class="flex items-baseline gap-2 text-sm font-semibold text-slate-200">
						<span>
							{selected}
							<span class="font-normal text-slate-400">{d?.company && d.company !== selected ? d.company : ''}</span>
						</span>
						<button type="button" class="ml-auto text-xs font-normal text-rose-300 hover:underline" disabled={busy}
							title="never watch this ticker in the listeners, even on a watchlist or RQ"
							onclick={() => selected && setExcluded(selected, true)}>stop listening</button>
					</h3>
					{#if d?.pending}
						{@const pv = d.pending}
						<h4 class="text-xs tracking-wide text-slate-400 uppercase" title="what is expected for this ticker and has not happened yet: your own notes, and what the engine's lookup found scheduled for this week (today to Sunday — nothing later is looked up or listed). Shown here only — it changes no signal.">What's pending</h4>
						{#each pv.stories as s (s.id)}
							{@const pl = pendingLine(s, pv.checks_from)}
							<div class="space-y-0.5 text-xs">
								<div>
									<span class="text-amber-300" title={pl.title}>{pl.when}</span>
									<span class="text-slate-200" title={pl.title}>{pl.what}</span>
									<span class:text-emerald-300={pl.tone === 'ok'} class:text-amber-300={pl.tone === 'warn'} class:text-rose-300={pl.tone === 'bad'}
										class:text-slate-300={pl.tone === 'plain'}>({pl.note})</span>
									<button type="button" class="text-rose-300 hover:underline" disabled={busy} title="remove it from this list" onclick={() => removeNote(s)}>remove</button>
								</div>
								{#each s.sources ?? [] as src (src.url)}
									<div class="pl-3 text-slate-300">
										<a href={src.url} target="_blank" rel="noopener noreferrer" class="hover:text-emerald-300">{src.publisher || src.url}</a>
										{#if src.yours}<span class:text-rose-300={src.read !== 'read'}>— your link, {src.read}</span>{/if}
									</div>
								{/each}
								{#each s.proposed ?? [] as p (p.platform + p.handle)}
									<div class="pl-3 text-slate-300">
										the outcome may be published by <span class="text-slate-200">{p.platform === 'x' ? '@' : ''}{p.handle}</span>{p.label ? ` (${p.label})` : ''} — not on this ticker's source list
										<button type="button" class="text-emerald-300 hover:underline" disabled={busy} title="add it as a source for this ticker (an X account is checked first, and costs per post)" onclick={() => addProposed(p)}>add</button>
									</div>
								{/each}
							</div>
						{/each}
						{#if pendingLookupLine(pv)}
							{@const ll = pendingLookupLine(pv)}
							<p class="text-xs" class:text-rose-300={ll?.tone === 'bad'} class:text-slate-300={ll?.tone !== 'bad'}>{ll?.text}</p>
						{/if}
						{#if pv.enabled && !pv.fault}
							<form class="space-y-1 pt-1" onsubmit={addNote}>
								<textarea class="field w-full text-xs" rows="2" maxlength={NOTE_MAX} bind:value={note.text} aria-label="what I know"
									placeholder="What I know — e.g. FDA decision on the drug is due tomorrow"></textarea>
								<div class="flex flex-wrap items-center gap-1">
									<input class="field text-xs" type="date" bind:value={note.date} aria-label="date, if known" title="the date, if you know it — your date wins over what the search finds" />
									<input class="field min-w-0 flex-1 text-xs" type="url" maxlength="500" bind:value={note.url} placeholder="link, if you have one" aria-label="link" />
									<button type="submit" class="btn btn-primary" disabled={busy || !note.text.trim()}
										title="save the note for this ticker; it is checked by one web search during listening hours">Save note</button>
								</div>
								<p class="text-xs text-slate-300">{NOTE_GOES_TO} {note.text.length}/{NOTE_MAX}</p>
							</form>
						{/if}
						{#if noteMsg}<p class="text-xs text-slate-300">{noteMsg}</p>{/if}
					{/if}
					<h4 class="text-xs tracking-wide text-slate-400 uppercase" title="today's news lines for this ticker; it starts fresh every morning. 'reaction faded' = trading volume went back to normal after that line. 'from earlier today' = heard earlier today and no longer tracked (after an engine restart or the evening's reset); its reaction is no longer measured. Below them: reasons found behind a volume move that did not count as news — what a 'no signal' or a test trade on that move was based on.">Today's story</h4>
					{#each d?.story ?? [] as line, i (i)}
						{@const lm = lineMark(line)}
						<div class="text-xs">
							<span class="text-slate-400">{time(line.at)}</span>
							{#if lm?.confirmed}<span class:text-emerald-300={lm.direction === 'up'} class:text-rose-300={lm.direction === 'down'} title={lm.help}>{lm.glyph}</span>{/if}
							<span class="text-slate-200">{line.gist}</span>
							<span class="text-slate-400" title={lm && !lm.confirmed ? lm.help : undefined}>({line.platform}{lm && !lm.confirmed ? ` · ${lm.text}` : ''}{storyNote(line)})</span>
						</div>
					{:else}
						{#if !reasons.length}<p class="text-xs text-slate-400">{d ? 'Nothing new today.' : detailError ? 'Not loaded.' : 'Loading…'}</p>{/if}
					{/each}
					{#each reasons as r (r.key)}
						<div class="text-xs" title="A reason the engine found when it looked for why the stock moved at {time(r.moveAt)}. It did not count as news ({r.why}), so there was no signal on it. Not part of the news lines above.">
							<span class="text-slate-400">{time(r.at)}</span>
							{#if r.url}<a class="text-slate-200 underline decoration-slate-500" href={r.url} target="_blank" rel="noopener noreferrer">{r.gist}</a>{:else}<span class="text-slate-200">{r.gist}</span>{/if}
							<span class="text-slate-400">({r.note})</span>
						</div>
					{/each}
				</section>

				<section class="card space-y-2 p-3 md:col-span-2">
					<div class="flex flex-wrap items-baseline gap-1 text-sm" role="tablist" aria-label="what to show for {selected}">
						{#each paneTabs(d) as tab (tab.key)}
							<button type="button" role="tab" aria-selected={pane === tab.key} title={tab.title}
								class="rounded px-2 py-0.5 font-semibold {pane === tab.key ? 'bg-slate-700 text-slate-100' : 'text-slate-400 hover:text-slate-100'}"
								onclick={() => (pane = tab.key)}>{#if tab.fault}<span class="text-amber-300">! </span>{/if}{tab.label}</button>
						{/each}
					</div>
					{#if pane === 'sources'}
						<p class="text-xs text-slate-300">Where {selected}'s news is first published. <span class="text-slate-400">auto = found by the source map · manual = added by hand.</span></p>
						{#if coverageSummary(d?.coverage)}
							<p class="text-[0.7rem]" class:text-amber-300={(d?.coverage?.not_read ?? 0) > 0} class:text-slate-400={!d?.coverage?.not_read}
								title="read live = a listener reads it · not read = switched on, but nothing reads it (hover the row for why) · rejected = the automatic X account check switched it off (the reason is under the row; switch it on to follow it anyway) · off = switched off by hand · reference = the company's own pages, kept so its X accounts can be recognised, not read for news">{coverageSummary(d?.coverage)}</p>
						{/if}
						{#each d?.sources ?? [] as s (s.platform + s.handle)}
							<div class="text-xs" title={sourceHelp(s)}>
								<div class="flex items-center gap-2">
									<span class="w-16 shrink-0 text-slate-400">{s.platform}</span>
									<span class="min-w-0 flex-1 break-all" class:text-slate-200={s.enabled} class:text-slate-400={!s.enabled} title={s.note ?? ''}>{sourceName(s)}</span>
									{#if s.label}<span class="text-slate-400">{s.label}</span>{/if}
									<span class="text-slate-400">{s.origin}</span>
									{#if s.coverage}<span class="cov cov-{coverageTone(s.coverage)}" title={s.coverage.text}>{isNotRead(s.coverage) ? '! ' : ''}{coverageLabel(s.coverage)}</span>{/if}
									<button type="button" class="btn" disabled={busy} onclick={() => toggleSource(s)}
										title={s.enabled ? 'switched on — click to switch it off' : 'switched off — click to switch it on'}>{s.enabled ? 'on' : 'off'}</button>
									<button type="button" class="btn" disabled={busy} onclick={() => removeSource(s)} aria-label="remove {sourceName(s)}"
										title="remove this source for good: it is no longer listed, and the automatic list will not bring it back (add it by hand to undo). A wire, SEC filings and the news feed are still read: they are read for every watched ticker.">×</button>
								</div>
								{#if coverageReason(s.coverage)}
									<div class="pl-[4.5rem] text-[0.68rem] text-amber-300/90">{coverageReason(s.coverage)}</div>
								{/if}
								{#if lastDelivery(s.coverage, d?.coverage)}
									<div class="pl-[4.5rem] text-[0.68rem] text-slate-400">{lastDelivery(s.coverage, d?.coverage)}</div>
								{/if}
							</div>
						{:else}
							<p class="text-xs text-slate-400">{d ? 'No sources yet — the source map adds them.' : detailError ? 'Not loaded.' : 'Loading…'}</p>
						{/each}

						{#if d?.coverage?.feeds?.length}
							<h4 class="pt-2 text-xs tracking-wide text-slate-400 uppercase" title="feeds read for every watched ticker; they need no source row">Also read for this ticker</h4>
							{#each d.coverage.feeds as f (f.key)}
								<div class="text-xs" title={f.text}>
									<div class="flex items-center gap-2">
										<span class="min-w-0 flex-1 text-slate-200">{f.name}</span>
										<span class="cov cov-{coverageTone(f)}">{isNotRead(f) ? '! ' : ''}{coverageLabel(f)}</span>
									</div>
									<div class="text-[0.68rem]" class:text-amber-300={isNotRead(f)} class:text-slate-400={!isNotRead(f)}>{f.state === 'live' ? lastDelivery(f, d.coverage) : f.text}</div>
								</div>
							{/each}
						{/if}

						<h4 class="pt-2 text-xs tracking-wide text-slate-400 uppercase">Add a source</h4>
						<form class="flex flex-wrap gap-1" onsubmit={addSource}>
							<select bind:value={form.platform} class="text-xs" title="where the source lives (x = an X account). Kinds marked (not read) have no listener: a source added there is kept on file and flagged, not read (an investor-relations page is kept for reference, not flagged).">
								{#each PLATFORMS as p (p)}<option value={p}>{p}{overview?.unread_platforms?.includes(p) ? ' (not read)' : ''}</option>{/each}
							</select>
							<label class="flex min-w-0 flex-1 items-center gap-1">
								{#if handlePrefix(form.platform)}<span class="text-xs text-slate-400" aria-hidden="true">{handlePrefix(form.platform)}</span>{/if}
								<input class="field min-w-0 flex-1" placeholder={handlePlaceholder(form.platform)} aria-label="source" bind:value={form.handle} maxlength="300" />
							</label>
							<input class="field w-24" placeholder="label" bind:value={form.label} maxlength="60" />
							<button type="submit" class="btn btn-primary" disabled={busy || !form.handle.trim()}
								title="add this source for the selected ticker (manual sources are never changed by the automatic lists)">Add</button>
						</form>
						{#if formMsg}<p class="text-xs text-slate-400">{formMsg}</p>{/if}
						{#if d?.repo_notes?.length}
							<h4 class="pt-2 text-xs tracking-wide text-slate-400 uppercase" title="what an organisation on the repo watch published that was judged to affect this ticker, over the last days. {RECORD_ONLY_HELP}">
								Repo watch <span class="rec" title={RECORD_ONLY_HELP}>{RECORD_ONLY}</span>
							</h4>
							{#each d.repo_notes as it (it.id)}
								{@const n = selected ? repoNoteFor(it, selected) : null}
								<div class="space-y-0.5 text-xs">
									<div>
										<span class="text-slate-400">{day(it.heard_at)}</span>
										{#if n}<span class:text-emerald-300={n.hit.direction === 'up'} class:text-rose-300={n.hit.direction === 'down'} title="the direction judged for {selected}{n.hit.confidence !== undefined ? ` (confidence ${n.hit.confidence.toFixed(2)})` : ''}">{arrow(n.hit.direction)}</span>{/if}
										{#if it.url}<a href={n?.doc.url || it.url} target="_blank" rel="noopener noreferrer" class="text-slate-200 hover:text-emerald-300">{it.headline}</a>{:else}<span class="text-slate-200">{it.headline}</span>{/if}
									</div>
									{#if n}
										<p class="text-slate-400">
											{n.hit.why ?? n.doc.reason}
											<span class="text-slate-400" title="stance on {n.doc.asset || 'the asset'} · sentiment −1 to +1 · materiality 0–1: how much this could move prices">
												· {n.doc.stance} {signed(n.doc.sentiment)} · m {n.doc.materiality?.toFixed(2) ?? '—'} · {it.author}</span>
										</p>
									{/if}
								</div>
							{/each}
						{/if}
					{:else}
					<div class="flex flex-wrap items-center gap-1 text-[0.68rem] text-slate-400" aria-label="Step colours">
						<span>Steps:</span>
						{#each STEP_LEGEND as l (l.tone)}
							<span class="step step-{l.tone}" title={l.help}>{l.label}</span>
						{/each}
						<span class="text-slate-400">· same colours for every step · click a step for its reason</span>
					</div>
					{#each d?.items ?? [] as it (it.id)}
						{@const lag = leadSeconds(it)}
						<div class="item space-y-1 border-t border-slate-700/40 pt-2">
							<div class="flex flex-wrap items-baseline gap-2 text-xs">
								<span class="text-slate-400">{time(it.heard_at)}</span>
								<span class="text-slate-400">{platformLabel(it.platform)}{it.author ? ` · ${it.author}` : ''}</span>
								<span class="text-slate-400" title="heard after published">lag {fmtLag(lag)}</span>
								<span class="outcome outcome-{it.outcome}" title={OUTCOME_HELP[outcomeKey(it)] ?? ''}>{OUTCOME_LABEL[outcomeKey(it)] ?? it.outcome}</span>
								{#if it.outcome === 'would_trade'}
									{@const tr = itemTier(it)}
									{#if tr}<span class="tier tier-{tr.tier}" title={`${TIER_HELP[tr.tier] ?? tr.tier}${tr.confirmS !== null ? ' · confirmed in seconds after heard' : ''}`}>{tr.label}{tr.confirmS !== null ? ` · ${Math.round(tr.confirmS)}s` : ''}</span>{/if}
					{@const pp = itemPaper(it)}
					{#if pp}<span class="paper" class:paper-booked={pp.booked > 0} title="paper trade (simulated): 1 contract at the ask; exits at each user's stop / take-profit or 15:55">{pp.text}{pp.contract ? ` · ${pp.contract}` : ''}</span>{/if}
								{/if}
								{#if itemTest(it)}
									{@const tt = itemTest(it)}
									{#if tt}<span class="paper" class:paper-booked={tt.booked} title="test ledger only: not a signal, in no user's paper account">{tt.text}</span>{/if}
								{/if}
								{#if itemTrial(it)}
									{@const tl = itemTrial(it)}
									{#if tl}<span class="paper" class:paper-booked={tl.booked} title={tl.help}>{tl.text}</span>{/if}
								{/if}
								{#if itemMove(it)}
									{@const mv = itemMove(it)}
									{#if mv}<span class="paper" class:paper-booked={mv.booked} title="the confirmed-move rule has passed its bar: a paper trade for every user who watches the ticker, at the default stop and take profit. Paper only — never sent to a broker. The item's own result does not change">{mv.text}</span>{/if}
								{/if}
								{#if directionMark(it.direction)}
									{@const dm = directionMark(it.direction, itemResult(it), { move: it.platform === 'tape' })}
									{#if dm?.confirmed}<span class:text-emerald-300={dm.direction === 'up'} class:text-rose-300={dm.direction === 'down'} title={dm.help}>{dm.glyph}</span>
									{:else if dm}<span class="text-slate-300" title={dm.help}>{dm.text}</span>{/if}
								{/if}
							</div>
							<div class="text-sm text-slate-200">
								{#if it.url}<a href={it.url} target="_blank" rel="noopener noreferrer" class="hover:text-emerald-300">{it.headline}</a>{:else}{it.headline}{/if}
							</div>
							<div class="flex flex-wrap gap-1">
								{#each orderedSteps(it) as s (s.name)}
									<button type="button" class="step step-{s.tone}" class:open={openStep[it.id] === s.name}
										title={stepTitle(s.name, s.step, s.tone)} onclick={() => toggleStep(it, s.name)}>
										{s.name}
									</button>
								{/each}
								{#if itemLine(it)}<span class="self-center pl-1 text-xs text-slate-400">{itemLine(it)}</span>{/if}
							</div>
							{#if openStep[it.id]}
								{@const st = it.steps.find((x) => x.name === openStep[it.id])}
								<p class="text-xs text-slate-300">
									{st ? st.reason || (st.ok ? 'passed' : 'stopped') : 'not reached'}
									{#if st?.latency_s}<span class="text-slate-400"> · {st.latency_s.toFixed(1)}s</span>{/if}
									{#if st?.cost_usd}<span class="text-slate-400"> · ${st.cost_usd.toFixed(4)}</span>{/if}
								</p>
								{#if st && LLM_STEPS[openStep[it.id]]}
									{@const lc = llmCalls[it.id]}
									{#if lc === undefined}
										<button type="button" class="btn text-xs" onclick={() => loadLlm(it)}
											title="the exact text sent to the model and its raw answer">Show prompt &amp; response</button>
									{:else if lc === 'loading'}
										<p class="text-xs text-slate-400">Loading the LLM calls…</p>
									{:else if !Array.isArray(lc)}
										<p class="text-xs text-rose-300">{lc.error}</p>
									{:else if !lc.length}
										<p class="text-xs text-slate-400">No saved LLM call for this item (calls are saved from 2026-12-22 on).</p>
									{:else}
										{#each callsForStep(lc, openStep[it.id]) as c, i (i)}
											<div class="space-y-1 rounded border border-slate-700/50 p-2 text-xs">
												<p class="text-slate-400">
													{c.stage} · {c.backend} · {c.model}
													{#if c.cost_usd}· ${Number(c.cost_usd).toFixed(4)}{/if}
													{#if c.error}<span class="text-rose-300"> · {c.error}</span>{/if}
												</p>
												<p class="text-slate-400">Prompt</p>
												<pre class="llm-io">{c.prompt ?? '—'}</pre>
												<p class="text-slate-400">Response</p>
												<pre class="llm-io">{c.response ?? '—'}</pre>
											</div>
										{/each}
									{/if}
								{/if}
							{/if}
						</div>
					{:else}
						<p class="text-xs text-slate-400">{d ? 'Nothing heard for this ticker today.' : detailError ? 'Not loaded.' : 'Loading…'}</p>
					{/each}
					{/if}
				</section>
			</div>
		{/if}

		{#if desk}
			<section class="card space-y-2 p-3">
				<div class="flex flex-wrap items-baseline gap-2">
					<h3 class="text-sm font-semibold text-slate-200" title="market-wide accounts (White House, Fed, Elon…): each post is judged once and handed to the tickers it moves">Market desk</h3>
					<span class="text-xs text-slate-400">
						Global accounts → the tickers they move.
						{desk.items_today} heard · {desk.triage_calls_today} judged today
						{#if desk.publish?.state}· publish {desk.publish.state}{/if}
						{#if !desk.enabled}<span class="text-amber-300">Off.</span>{/if}
					</span>
				</div>
				{#if desk.on_demand_tickers.length}
					<p class="text-xs text-slate-400" title="tickers the desk started for today only (◆); they reset tomorrow">
						On demand today
						<span class="text-slate-400">({desk.on_demand_tickers.length}/{desk.on_demand_cap ?? '—'})</span>:
						{#each desk.on_demand_tickers as t (t)}
							<button type="button" class="sub-tab ml-1" onclick={() => pick(t)} title="show {t}">{t}</button>
						{/each}
					</p>
				{/if}
				{#if desk.global_handles?.length}
					<p class="truncate text-xs text-slate-400" title={desk.global_handles.map((h) => '@' + h).join(' ')}>
						Following {desk.global_handles.map((h) => '@' + h).join(' ')}
					</p>
				{/if}
				{#each desk.items ?? [] as it (it.id)}
					{@const r = deskRead(it)}
					<div class="item space-y-1 border-t border-slate-700/40 pt-2">
						<div class="flex flex-wrap items-baseline gap-2 text-xs">
							<span class="text-slate-400">{time(it.heard_at)}</span>
							<span class="text-slate-400">{it.author ? `@${it.author}` : it.platform}</span>
							<span class="outcome outcome-{it.outcome}" title={OUTCOME_HELP[it.outcome] ?? ''}>{OUTCOME_LABEL[it.outcome] ?? it.outcome}</span>
							{#if r.materiality !== null}<span class="text-slate-400" title="materiality 0–1: how much this could move prices">m {r.materiality.toFixed(2)}</span>{/if}
							{#if r.marketWide}<span class="text-amber-200" title="judged to move the whole market, not one company">market-wide</span>{/if}
							{#if r.published}<span class="text-sky-300" title="shared once with other apps (market-movers topic)">published</span>{/if}
						</div>
						<div class="text-sm text-slate-200">
							{#if it.url}<a href={it.url} target="_blank" rel="noopener noreferrer" class="hover:text-emerald-300">{it.headline}</a>{:else}{it.headline}{/if}
						</div>
						{#if r.gist || r.sectors.length}
							<p class="text-xs text-slate-400">{r.gist}{#if r.sectors.length}<span class="text-slate-400"> · {r.sectors.join(', ')}</span>{/if}</p>
						{/if}
						<div class="flex flex-wrap gap-1 text-xs">
							{#each deskTickers(it) as tk (tk.ticker)}
								{@const dm = deskMark(tk)}
								<span class="pill" class:text-emerald-300={dm?.confirmed && dm.direction === 'up'} class:text-rose-300={dm?.confirmed && dm.direction === 'down'}
									class:text-slate-200={!dm?.confirmed && tk.routed} class:text-slate-400={!tk.routed}
									title={`${tk.routed ? 'handed to this ticker' : 'not handed on'}${tk.reason || tk.why ? ' — ' + (tk.reason ?? tk.why) : ''}${tk.on_demand ? ' · ◆ started for today' : ''}${dm ? ' · ' + dm.help : ''}`}>
									{dm?.confirmed ? dm.glyph + ' ' : ''}{tk.ticker}{tk.on_demand ? ' ◆' : ''}{dm?.text ? ` · ${dm.text}` : ''}
								</span>
							{/each}
						</div>
						{#if it.outcome === 'dropped' || it.outcome === 'error'}
							<p class="text-xs text-slate-400">{it.steps.find((x) => x.ok === false)?.reason ?? ''}</p>
						{/if}
					</div>
				{:else}
					<p class="text-xs text-slate-400">Nothing from the global accounts today.</p>
				{/each}
			</section>
		{/if}

		{#if repos}
			{@const fault = repoFault(repos)}
			<section class="card space-y-2 p-3">
				<div class="flex flex-wrap items-baseline gap-2">
					<h3 class="text-sm font-semibold text-slate-200" title="each newly published repository of these GitHub organisations is read: a scan of its names, then a verdict on each document that names something traded. {RECORD_ONLY_HELP}">Repo watch</h3>
					<span class="rec" title={RECORD_ONLY_HELP}>{RECORD_ONLY}</span>
					<span class="text-xs text-slate-400">{repoStatus(repos)}</span>
				</div>
				{#if fault}<p class="text-xs text-amber-300">! {fault}</p>{/if}
				<div class="flex flex-wrap gap-1 text-xs">
					{#each repos.sources ?? [] as s (s.handle)}
						<span class="pill flex items-baseline gap-1"
							title={`${sourceName(s)}${s.enabled ? '' : ' · paused: not checked'}${s.known != null ? ` · ${s.known} repositories remembered` : s.enabled ? ' · not checked yet' : ''}${s.fault ? ` · NOT READ: ${s.fault}` : ''}${s.origin === 'manual' ? ' · added by hand' : ''}`}>
							{#if s.fault}<span class="font-bold text-amber-300">!</span>{/if}
							<span class:text-slate-200={s.enabled} class:text-slate-400={!s.enabled}>{s.label || s.handle}</span>
							{#if !s.enabled}<span class="text-slate-400">paused</span>{/if}
							<button type="button" class="text-slate-400 hover:text-slate-100 hover:underline" disabled={busy}
								title={s.enabled ? 'stop checking this organisation for now (it stays listed)' : 'check this organisation again'}
								onclick={() => toggleRepo(s)}>{s.enabled ? 'pause' : 'resume'}</button>
							<button type="button" class="text-rose-300 hover:underline" disabled={busy}
								title="take this organisation off the repo watch" onclick={() => removeRepo(s)}>remove</button>
						</span>
					{:else}
						<span class="text-slate-400">No organisation is listed.</span>
					{/each}
				</div>
				{#if repos.state !== 'failing'}
					{#each repos.faults ?? [] as f (f.org)}
						<p class="text-xs text-amber-300">! github.com/{f.org} is not read: {f.text}</p>
					{/each}
				{/if}
				{#each repos.notes ?? [] as n (n.org)}
					<p class="text-xs text-slate-400">github.com/{n.org}: {n.text}</p>
				{/each}
				<form class="flex flex-wrap items-center gap-1" onsubmit={addRepo}>
					<span class="text-xs text-slate-400" aria-hidden="true">github.com/</span>
					<input class="field w-44" placeholder={handlePlaceholder('github')} aria-label="GitHub organisation" bind:value={repoForm.handle} maxlength="80" />
					<input class="field w-28" placeholder="label" bind:value={repoForm.label} maxlength="60" />
					<button type="submit" class="btn btn-primary" disabled={busy || !repoForm.handle.trim()}
						title="watch this GitHub organisation: its first check only remembers what it already has; after that each newly published repository is read">Add</button>
					{#if repoMsg}<span class="text-xs text-slate-400">{repoMsg}</span>{/if}
				</form>
				{#each repos.items ?? [] as it (it.id)}
					{@const docs = repoDocs(it)}
					{@const lead = docs.filter((x) => x.passed === true).sort((a, b) => (b.materiality ?? 0) - (a.materiality ?? 0))[0] ?? docs.find((x) => x.passed !== null) ?? null}
					{@const note = repoScanNote(it)}
					<div class="item space-y-1 border-t border-slate-700/40 pt-2">
						<div class="flex flex-wrap items-baseline gap-2 text-xs">
							<span class="text-slate-400">{day(it.heard_at)}</span>
							<a class="text-slate-400 hover:text-emerald-300" href={it.url ?? undefined} target="_blank" rel="noopener noreferrer">{it.url ? it.url.replace('https://github.com/', '') : it.author}</a>
							<span class="outcome outcome-{it.outcome}" title={it.outcome === 'dropped' ? 'nothing in it names something traded (or it came in a burst and was not read)' : it.outcome === 'weak' ? 'judged, but neutral, too small, or naming no ticker' : (OUTCOME_HELP[it.outcome] ?? '')}>{it.outcome === 'dropped' ? 'nothing traded' : (OUTCOME_LABEL[it.outcome] ?? it.outcome)}</span>
							{#if lead?.stance}
								<span class:text-emerald-300={lead.stance === 'bullish'} class:text-rose-300={lead.stance === 'bearish'} class:text-slate-400={lead.stance === 'neutral'}
									title="the verdict's stance{lead.asset ? ` on ${lead.asset}` : ''} · sentiment −1 to +1">{lead.stance}{lead.asset ? ` on ${lead.asset}` : ''} {signed(lead.sentiment)}</span>
								<span class="text-slate-400" title="materiality 0–1: how much this could move prices · confidence 0–1 · how soon it would show">m {lead.materiality?.toFixed(2) ?? '—'} · conf {lead.confidence?.toFixed(2) ?? '—'}{lead.horizon ? ` · ${lead.horizon}` : ''}{lead.isNew === false ? ' · not new' : ''}</span>
							{/if}
							{#if docs.length > 1}
								<button type="button" class="text-slate-400 hover:underline" onclick={() => (repoOpen = { ...repoOpen, [it.id]: !repoOpen[it.id] })}>{repoOpen[it.id] ? 'hide' : 'all'} {docs.length} documents</button>
							{/if}
						</div>
						<div class="text-sm text-slate-200">{it.headline}</div>
						{#if note}<p class="text-xs text-slate-400">{note}</p>{/if}
						{#each repoOpen[it.id] ? docs : lead ? [lead] : [] as doc, di (di)}
							<div class="space-y-1 text-xs">
								{#if repoOpen[it.id]}
									<p class="text-slate-300">
										{#if doc.url}<a href={doc.url} target="_blank" rel="noopener noreferrer" class="hover:text-emerald-300">{doc.document}</a>{:else}{doc.document}{/if}
										{#if doc.stance}<span class="text-slate-400"> · {doc.stance}{doc.asset ? ` on ${doc.asset}` : ''} {signed(doc.sentiment)} · m {doc.materiality?.toFixed(2) ?? '—'}</span>{/if}
										{#if doc.passed === null}<span class="text-amber-300"> · no verdict: {doc.reason}</span>{/if}
									</p>
								{:else if doc.url}
									<p class="text-slate-400">from <a href={doc.url} target="_blank" rel="noopener noreferrer" class="hover:text-emerald-300">{doc.document}</a></p>
								{/if}
								{#if doc.passed !== null}
									<p class="text-slate-400">{doc.reason}</p>
									{#if doc.evidence}
										<p class="text-slate-400" title={doc.evidenceFound ? 'these words are in the document' : 'these words were NOT found in the document: treat the verdict with care'}>
											“{doc.evidence}”{#if !doc.evidenceFound}<span class="text-amber-300"> · quote not found in the document</span>{/if}
										</p>
									{/if}
									<div class="flex flex-wrap gap-1">
										{#each doc.tickers as tk, ti (ti)}
											<span class="pill" class:text-emerald-300={tk.direction === 'up'} class:text-rose-300={tk.direction === 'down'}
												title={`${tk.why ?? ''}${tk.confidence !== undefined ? ` · confidence ${tk.confidence.toFixed(2)}` : ''}`}>
												{arrow(tk.direction)} {tk.ticker}
											</span>
										{/each}
									</div>
									{#if doc.flipsIf}<p class="text-slate-400">Would flip if: {doc.flipsIf}</p>{/if}
								{/if}
							</div>
						{/each}
					</div>
				{:else}
					<p class="text-xs text-slate-400">Nothing newly published has been read yet.</p>
				{/each}
			</section>
		{/if}

		<section class="card p-3">
			<h3 class="mb-1 text-sm font-semibold text-slate-200" title="how fast news was heard and how the would-trades worked out, from the nightly closeouts">Stage 1 report <span class="font-normal text-slate-400">(last 5 days)</span></h3>
			{#if report && report.ok}
				<div class="grid grid-cols-2 gap-x-4 gap-y-1 text-xs md:grid-cols-4">
					{#each reportRows(report) as [k, v] (k)}
						<div class="flex justify-between gap-2"><span class="text-slate-400">{k}</span><span class="text-slate-200">{v}</span></div>
					{/each}
				</div>
			{:else}
				<p class="text-xs text-slate-400">{report?.error ?? 'No report yet.'}</p>
			{/if}
		</section>
		{/if}
	</div>
{/if}

<style>
	.field {
		background: #0f172a;
		border: 1px solid rgba(120, 140, 170, 0.3);
		color: #e2e8f0;
		padding: 0.35rem 0.6rem;
		border-radius: 6px;
		font-size: 0.75rem;
	}
	.sub-tab {
		padding: 0.3rem 0.7rem;
		border-radius: 6px;
		font-size: 0.75rem;
		font-weight: 600;
		color: #94a3b8;
		border: 1px solid rgba(120, 140, 170, 0.25);
		background: transparent;
	}
	.sub-tab.active {
		color: #bbf7d0;
		border-color: rgba(34, 197, 94, 0.45);
		background: rgba(34, 197, 94, 0.12);
	}
	.llm-io {
		max-height: 16rem;
		overflow: auto;
		white-space: pre-wrap;
		word-break: break-word;
		color: rgb(203 213 225);
		background: rgb(15 23 42 / 0.6);
		padding: 0.4rem;
		border-radius: 0.25rem;
	}
	.cov {
		flex: none;
		padding: 0 0.4rem;
		border-radius: 999px;
		font-size: 0.65rem;
		line-height: 1.1rem;
		white-space: nowrap;
		border: 1px solid rgba(120, 140, 170, 0.3);
		color: #94a3b8;
	}
	.cov-good {
		color: #86efac;
		border-color: rgba(34, 197, 94, 0.45);
	}
	.cov-warn {
		color: #fcd34d;
		border-color: rgba(245, 158, 11, 0.5);
	}
	.chip .dot {
		width: 0.45rem;
		height: 0.45rem;
		border-radius: 9999px;
		display: inline-block;
	}
	.chip-good {
		color: #bbf7d0;
		border: 1px solid rgba(34, 197, 94, 0.4);
	}
	.chip-good .dot {
		background: #22c55e;
	}
	.chip-warn {
		color: #fde68a;
		border: 1px solid rgba(245, 158, 11, 0.4);
	}
	.chip-warn .dot {
		background: #f59e0b;
	}
	.chip-bad {
		color: #fda4af;
		border: 1px solid rgba(244, 63, 94, 0.4);
	}
	.chip-bad .dot {
		background: #f43f5e;
	}
	.chip-idle {
		color: #94a3b8;
		border: 1px solid rgba(120, 140, 170, 0.3);
	}
	.chip-idle .dot {
		background: #64748b;
	}
	.step {
		font-size: 0.68rem;
		padding: 0.15rem 0.45rem;
		border-radius: 4px;
		border: 1px solid transparent;
	}
	.step.open {
		outline: 1px solid rgba(226, 232, 240, 0.6);
	}
	.step-pass {
		background: rgba(34, 197, 94, 0.18);
		border-color: rgba(34, 197, 94, 0.45);
		color: #bbf7d0;
	}
	.step-fail {
		background: rgba(244, 63, 94, 0.15);
		border-color: rgba(244, 63, 94, 0.45);
		color: #fda4af;
	}
	.step-neutral {
		background: rgba(234, 179, 8, 0.12);
		border-color: rgba(234, 179, 8, 0.4);
		color: #fde68a;
	}
	.tier {
		border-radius: 0.25rem;
		padding: 0 0.35rem;
		font-size: 0.7rem;
		background: rgba(51, 65, 85, 0.5);
		color: #cbd5e1;
	}
	.paper {
		font-size: 0.7rem;
		color: #94a3b8;
	}
	.paper-booked {
		color: #86efac;
	}
	.tier-strong {
		color: #bbf7d0;
	}
	.tier-flow_lead {
		color: #c4b5fd;
	}
	.step-wait {
		background: rgba(56, 189, 248, 0.12);
		border-color: rgba(56, 189, 248, 0.45);
		color: #bae6fd;
	}
	.step-skip {
		background: rgba(51, 65, 85, 0.35);
		border-color: rgba(100, 116, 139, 0.35);
		color: #94a3b8;
	}
	.outcome {
		font-weight: 600;
		color: #94a3b8;
	}
	.outcome-would_trade {
		color: #4ade80;
	}
	.outcome-noted {
		color: #7dd3fc;
	}
	.rec {
		border: 1px solid rgba(125, 211, 252, 0.4);
		border-radius: 0.25rem;
		padding: 0 0.3rem;
		font-size: 0.62rem;
		font-weight: 500;
		letter-spacing: 0.02em;
		text-transform: none;
		color: #7dd3fc;
	}
	.outcome-error {
		color: #fb7185;
	}
</style>
