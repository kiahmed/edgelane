<script lang="ts">
	// The News tab's decision path: seven steps from "heard" to "trade" (spec §18.15).
	// Full: 34 px circles joined by bars, each with its label, value and a tooltip.
	// Compact: a strip of seven 10 px dots (the "Earlier today" rows). Plain text only.
	import { nodeGlyph, nodeTitle, STATE_WORD, type NodeState, type PathNode } from '$lib/news';

	let { path, compact = false }: { path: PathNode[]; compact?: boolean } = $props();

	const BG: Record<NodeState, string> = {
		passed: 'bg-[#22c55e] text-[#0b1220]',
		stopped: 'bg-[#ef4444] text-white',
		neutral: 'bg-[#f59e0b] text-[#0b1220]',
		checking: 'bg-[#3b82f6] text-white news-pulse',
		not_reached: 'bg-[#334155] text-[#94a3b8]'
	};
	const BAR: Record<NodeState, string> = {
		passed: 'bg-[#22c55e]',
		stopped: 'bg-[#ef4444]',
		neutral: 'bg-[#f59e0b]',
		checking: 'bg-[#3b82f6]',
		not_reached: 'bg-[#334155]'
	};
	const bg = (s: NodeState) => BG[s] ?? BG.not_reached;
	const bar = (s: NodeState) => BAR[s] ?? BAR.not_reached;
	const summaryLabel = $derived(
		path.map((n) => `${n.label} ${STATE_WORD[n.state] ?? ''}`.trim()).join(', ')
	);
</script>

{#if compact}
	<span class="flex shrink-0 gap-[3px]" role="img" aria-label={summaryLabel}>
		{#each path as n (n.key)}
			<span class="inline-block h-2.5 w-2.5 rounded-full {bg(n.state)}" title={nodeTitle(n)}></span>
		{/each}
	</span>
{:else}
	<div class="-mx-1 overflow-x-auto px-1 pb-1">
		<ol class="flex min-w-[20rem] items-start sm:min-w-[29rem]" aria-label="Decision path: {summaryLabel}">
			{#each path as n, i (n.key)}
				{#if i > 0}
					<li aria-hidden="true" class="mt-[13px] h-[3px] min-w-1 flex-1 rounded-sm sm:mt-4 sm:min-w-2 {bar(n.state)}"></li>
				{/if}
				<li class="flex w-11 shrink-0 flex-col items-center gap-1 sm:w-[66px] sm:gap-1.5" title={nodeTitle(n)}>
					<span
						class="flex h-7 w-7 items-center justify-center rounded-full text-sm font-bold sm:h-[34px] sm:w-[34px] sm:text-base {bg(n.state)}"
						aria-hidden="true">{nodeGlyph(n.state)}</span
					>
					<span class="text-center text-[10px] leading-tight text-[#cbd5e1] sm:text-[11px]">{n.label}</span>
					<span class="text-center text-[10px] leading-tight break-words text-[#94a3b8] sm:text-[11px]">{n.value || '—'}</span>
					<span class="sr-only">{STATE_WORD[n.state]}. {n.why}</span>
				</li>
			{/each}
		</ol>
	</div>
{/if}

<style>
	@media (prefers-reduced-motion: no-preference) {
		:global(.news-pulse) {
			animation: news-pulse 1.4s ease-in-out infinite;
		}
	}
	@keyframes news-pulse {
		0%,
		100% {
			box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.6);
		}
		50% {
			box-shadow: 0 0 0 6px rgba(59, 130, 246, 0);
		}
	}
</style>
