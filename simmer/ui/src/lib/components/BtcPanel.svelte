<script lang="ts">
	// Bitcoin's panel on the Listeners page: the same two columns as any other ticker
	// (today's story | heard, sources), with its own price, switch and signal.
	import { btcCase, btcEvidence, btcFaults, btcOutcome, btcPlace, btcSide, btcState, btcSteps, btcSwitch, btcTally, usd, type BtcBlock } from '$lib/btc';
	import { fmtLag, leadSeconds, type FlowItem, type PaneKey, type TickerDetail } from '$lib/listen';

	let {
		btc,
		detail,
		detailError = null,
		busy = false,
		message = null,
		pane = $bindable('heard'),
		onswitch
	}: {
		btc: BtcBlock;
		detail: TickerDetail | null;
		detailError?: string | null;
		busy?: boolean;
		message?: string | null;
		pane?: PaneKey;
		onswitch: (on: boolean) => void;
	} = $props();

	let open = $state<Record<string, string>>({}); // item id → the step whose reason is shown
	const items = $derived<FlowItem[]>(detail?.items ?? []);
	const story = $derived([...items].reverse().filter((i) => !['weak', 'error', 'dropped'].includes(i.outcome)));
	const sw = $derived(btcSwitch(btc));
	const faults = $derived(btcFaults(btc));
	const chg = $derived(btc.price?.change_24h_pct ?? null);
	const sourceFault = $derived(btc.listening && ((btc.places ?? []).some((p) => p.fault) || (btc.fed_by ?? []).some((p) => p.fault) || btc.price?.state === 'down' || !!btc.price?.problem));
	const unread = $derived(btc.history_read === false);
	const none = $derived(unread ? 'The last 24 hours could not be read.' : 'Nothing heard about Bitcoin in the last 24 hours.');

	function when(iso?: string | null): string {
		const d = new Date(iso ?? '');
		return Number.isNaN(d.getTime())
			? '—'
			: d.toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'America/New_York' });
	}
	const gist = (it: FlowItem): string => String(it.verdict?.gist || it.headline);
	const toggle = (id: string, name: string) => (open = { ...open, [id]: open[id] === name ? '' : name });
</script>

{#if detailError}
	<p class="text-sm text-amber-300">
		! Bitcoin could not be read ({detailError}) — trying again every few seconds.
		{detail ? 'Below is the last reading that worked.' : 'Nothing is shown until it can be read.'}
	</p>
{/if}
<div class="grid gap-4 md:grid-cols-3">
	<section class="card space-y-2 p-3 md:col-span-1">
		<h3 class="flex items-baseline gap-2 text-sm font-semibold text-slate-200">
			<span>Bitcoin</span>
			<button type="button" class="ml-auto text-xs font-normal hover:underline" class:text-rose-300={!sw.next} class:text-emerald-300={sw.next}
				disabled={busy} title={sw.title} onclick={() => onswitch(sw.next)}>{sw.label}</button>
		</h3>
		<p class="text-xs text-slate-300">{btcState(btc)}</p>
		{#if message}<p class="text-xs text-rose-300">{message}</p>{/if}
		{#each faults as f (f)}<p class="text-xs text-amber-300">! {f}</p>{/each}
		<div title={btc.price?.detail}>
			<span class="text-lg font-semibold text-slate-100">{btc.price?.state === 'up' ? usd(btc.price.price) : '—'}</span>
			{#if btc.price?.state === 'up'}
				{#if chg !== null}<span class="text-xs" class:text-emerald-300={chg > 0} class:text-rose-300={chg < 0} class:text-slate-300={chg === 0}>{chg > 0 ? '+' : ''}{chg.toFixed(2)}% in 24 h</span>{/if}
				<span class="block text-xs text-slate-400">live from {btc.price.source}{btc.price.volume_24h ? ` · ${Math.round(btc.price.volume_24h).toLocaleString('en-US')} BTC traded there in the last 24 full hours` : ''}</span>
			{:else}<span class="text-xs text-slate-300">{btc.price?.detail ?? ''}</span>{/if}
		</div>
		{#if btc.signal}
			<p class="text-sm" title="the newest signal of the last 24 hours. It is also an alert on the dashboard (emailed when your settings say so), and booked as a test trade unless one that way is open. No order">
				<span class="font-semibold" class:text-emerald-300={btc.signal.side === 'buy'} class:text-rose-300={btc.signal.side === 'sell'}>{btc.signal.side.toUpperCase()}</span>
				<span class="text-slate-300">at {usd(btc.signal.price)} · {when(btc.signal.at)} ET</span>
				{#if btc.signal.late}<span class="text-amber-300" title="the volume burst was a while ago, or half of what such news is worth had happened">may be late</span>{/if}
			</p>
		{/if}
		{#if btc.alarm}
			<p class="text-xs text-amber-300" title="a warning, not a signal: over a year such moves went on and turned back about equally often">
				Sharp move {btc.alarm.move_pct > 0 ? '+' : ''}{btc.alarm.move_pct.toFixed(1)}% at {when(btc.alarm.at)} ET
			</p>
		{/if}
		{#if btc.case}
			{@const c = btc.case}
			<div class="space-y-1 text-xs">
				<h4 class="tracking-wide text-slate-400 uppercase" title="everything heard in a day and a search for other news, for and against. A signal also needs price and volume to follow">The case, {when(c.at)} ET</h4>
				<p class="font-semibold" class:text-emerald-300={c.passed && c.direction === 'up'} class:text-rose-300={c.passed && c.direction === 'down'} class:text-slate-200={!c.passed}>{btcCase(c, btc.case_min)}</p>
				<p class="text-slate-200">{c.thesis}</p>
				{#if c.voices.length}<p class="text-slate-300">For: {c.voices.join(', ')}</p>{/if}
				{#if c.against.length}<p class="text-slate-300">Against: {c.against.join(', ')}</p>{/if}
				{#if c.limits.length}<p class="text-slate-300">Held down: {c.limits.join('; ')}</p>{/if}
				{#if c.expected_pct && c.direction !== 'none'}<p class="text-slate-300" title="the AI's estimate from similar news">Worth about {c.expected_pct}% in all{c.priced_in ? '. The market may know it already' : ''}</p>{/if}
				{#if c.wrong_if}<p class="text-slate-300">Wrong if: {c.wrong_if}</p>{/if}
				{#each c.evidence as e, i (i)}<p><a href={e.url} target="_blank" rel="noopener noreferrer" class="text-slate-300 hover:text-emerald-300">{btcEvidence(e, c)}</a></p>{/each}
			</div>
		{/if}
		{#if btc.book}
			<p class="text-xs text-slate-300" title="each signal is booked as if $1,000 of Bitcoin were traded; closed at a stop, after its time, or by the opposite signal. No order is sent">
				Test trades: {btcTally(btc.book)}{#if btc.book.open}<br />Open: {btc.book.open.side.toUpperCase()} at {usd(btc.book.open.entry)}{btc.book.open.now_pct === null ? '' : `, now ${btc.book.open.now_pct > 0 ? '+' : ''}${btc.book.open.now_pct.toFixed(2)}%`}{/if}
			</p>
		{/if}
		{#if btc.crowd}<p class="text-xs text-slate-300" title="how the crowd is placed: context for the case, never a signal">{btc.crowd}</p>{/if}
		<h4 class="text-xs tracking-wide text-slate-400 uppercase" title="what was heard about Bitcoin in the last 24 hours and had a direction">Today's story</h4>
		{#each story as it (it.id)}
			{@const side = btcSide(it)}
			<div class="text-xs">
				<span class="text-slate-400">{when(it.heard_at)}</span>
				{#if side}<span class="font-semibold" class:text-emerald-300={side === 'buy'} class:text-rose-300={side === 'sell'}>{side.toUpperCase()}</span>{/if}
				<span class="text-slate-200">{gist(it)}</span>
				<span class="text-slate-400">({btcPlace(it.platform)}{side ? '' : ` · news ${it.direction}, ${btcOutcome(it).label}`})</span>
			</div>
		{:else}
			<p class="text-xs text-slate-400">{detail ? none : detailError ? 'Not loaded.' : 'Loading…'}</p>
		{/each}
	</section>

	<section class="card space-y-2 p-3 md:col-span-2">
		<div class="flex flex-wrap items-baseline gap-1 text-sm" role="tablist" aria-label="what to show for Bitcoin">
			{#each [['heard', items.length ? `Heard in 24 h (${items.length})` : 'Heard in 24 h'], ['sources', 'Sources']] as [key, label] (key)}
				<button type="button" role="tab" aria-selected={pane === key}
					class="rounded px-2 py-0.5 font-semibold {pane === key ? 'bg-slate-700 text-slate-100' : 'text-slate-400 hover:text-slate-100'}"
					onclick={() => (pane = key as PaneKey)}>{#if key === 'sources' && sourceFault}<span class="text-amber-300">! </span>{/if}{label}</button>
			{/each}
		</div>
		{#if pane === 'sources'}
			<div class="space-y-1 text-xs">
				<p class="text-slate-200">Price and volume <span class="text-slate-400">— {btc.price?.detail ?? 'not known'}</span></p>
				{#each btc.places ?? [] as p (p.key)}
					<p class="text-slate-200">{p.name}
						{#if p.fault}<span class="text-amber-300">! {p.fault}</span>
						{:else}<span class="text-slate-400">— {p.ok_at ? `last read ${when(p.ok_at)} ET` : 'not read yet'}</span>{/if}</p>
				{/each}
				{#each btc.fed_by ?? [] as p (p.key)}
					<p class="text-slate-200" title={p.key === 'x' || p.key === 'benzinga' ? 'the same one connection the stocks use; outside their hours it is kept open for Bitcoin alone' : 'already read there; what it says about Bitcoin is passed on, not listened to again'}>{p.name}
						{#if p.fault}<span class="text-amber-300">! {p.fault}</span>{:else}<span class={p.state === 'failing' ? 'text-amber-300' : 'text-slate-400'}>— {p.state === 'off' ? 'off, so nothing comes from it' : p.state === 'failing' ? 'failing' : p.state === 'closed' ? 'not listening now' : p.key === 'x' || p.key === 'benzinga' ? p.state : `${p.state}, passed on to Bitcoin`}</span>{/if}</p>
				{/each}
				{#if btc.accounts?.length}<p class="text-slate-300">X accounts read for Bitcoin: {btc.accounts.map((a) => `@${a}`).join(', ')}</p>{/if}
				{#if btc.background?.text}
					{#if btc.background.used}<p class="text-slate-300">What the AI is told Bitcoin has been moving on (written {btc.background.on}): {btc.background.text}</p>
					{:else}<p class="text-amber-300">! The note telling the AI what Bitcoin has been moving on is from {btc.background.on}: too old, so it is not used. It needs a new one.</p>{/if}
				{/if}
				{#if btc.rule}
					<p class="pt-1 text-slate-300">A signal needs a case that is {Math.round((btc.case_min ?? 0) * 100)}% sure, built from more than one source, then a move of {btc.rule.move_pct}% the same way on {btc.rule.volume_x}× normal volume within {btc.rule.confirm_min} minutes, seen on the live trade stream. A signal says "may be late" when the volume burst was a while ago and little is traded now, or when half of what such news is worth has happened; it is given all the same. News published more than {btc.rule.fresh_min} minutes before it was heard never gives one. These numbers are first guesses: with no news at all, Bitcoin's price passes them about 1 time in 5 (one week measured), so a signal is a hint, not proof. Over the last year a sharp move alone went on and turned back about equally often.</p>
				{/if}
				{#if btc.reads_left !== null && btc.reads_left !== undefined}<p class="text-slate-400">AI reads left today: {btc.reads_left} of {btc.reads_daily} threads{#if btc.posts}, {btc.posts.left ?? '?'} of {btc.posts.daily} calls for posts{/if}{#if btc.cases}, {btc.cases.left ?? '?'} of {btc.cases.daily} cases{/if}</p>{/if}
			</div>
		{:else}
			{#each items as it (it.id)}
				{@const o = btcOutcome(it)}
				{@const side = btcSide(it)}
				<div class="space-y-1 border-t border-slate-700/40 pt-2">
					<div class="flex flex-wrap items-baseline gap-2 text-xs">
						<span class="text-slate-400">{when(it.heard_at)}</span>
						<span class="text-slate-400">{btcPlace(it.platform)}{it.author ? ` · ${it.author}` : ''}</span>
						<span class="text-slate-400" title="heard after published">lag {fmtLag(leadSeconds(it))}</span>
						<span class="font-semibold" class:text-emerald-300={side === 'buy'} class:text-rose-300={side === 'sell'} class:text-slate-300={!side} title={o.help}>{o.label}</span>
					</div>
					<div class="text-sm text-slate-200">
						{#if it.url}<a href={it.url} target="_blank" rel="noopener noreferrer" class="hover:text-emerald-300">{it.headline}</a>{:else}{it.headline}{/if}
					</div>
					<div class="flex flex-wrap gap-1">
						{#each btcSteps(it) as s (s.name)}
							<button type="button" class="step step-{s.tone}" class:open={open[it.id] === s.name} title={s.title} onclick={() => toggle(it.id, s.name)}>{s.label}</button>
						{/each}
					</div>
					{#if open[it.id]}
						<p class="text-xs text-slate-300">{it.steps.find((x) => x.name === open[it.id])?.reason || 'Not reached.'}</p>
					{/if}
				</div>
			{:else}
				<p class="text-xs text-slate-400">{detail ? none : detailError ? 'Not loaded.' : 'Loading…'}</p>
			{/each}
		{/if}
	</section>
</div>

<style>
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
</style>
