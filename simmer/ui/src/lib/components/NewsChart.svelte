<script lang="ts">
	// "Price around the news": % vs the price when it was heard, from the listeners'
	// cached 1-minute bars (spec §18.15). Markers: heard (dashed blue), the move's
	// start (dotted grey), confirmed (green). Plain SVG, no library.
	import { chartGeo, type NewsChart } from '$lib/news';

	let { chart, symbol }: { chart: NewsChart; symbol: string } = $props();

	const W = 660;
	const H = 80;
	const g = $derived(chartGeo(chart, symbol, W, H));
	const anchorEnd = (x: number) => x > W - 110;
</script>

{#if g}
	<div class="flex flex-col gap-1.5">
		<div class="text-xs text-[#94a3b8]">
			Price around the news{#if chart.source === 'follow_ups'}<span class="text-[#64748b]"> · from the follow-up checks</span>{/if}
		</div>
		<svg class="h-auto w-full" viewBox="0 0 {W} {H}" role="img" aria-label={g.aria}>
			<line x1="0" y1={g.zeroY} x2={W} y2={g.zeroY} stroke="#1f2937" stroke-width="1" />
			<polyline fill="none" stroke="#94a3b8" stroke-width="2" points={g.line} />
			{#if g.moveX != null}
				<line x1={g.moveX} y1="4" x2={g.moveX} y2={H - 4} stroke="#475569" stroke-width="1" stroke-dasharray="2 3" />
				{#if g.moveLabel}
					<text
						x={g.moveX < g.heardX ? g.moveX - 4 : g.moveX + 4}
						y={H - 4}
						text-anchor={g.moveX < g.heardX ? 'end' : 'start'}
						fill="#94a3b8"
						font-size="11">{g.moveLabel}</text
					>
				{/if}
			{/if}
			{#if g.confirmX != null}
				<line x1={g.confirmX} y1="4" x2={g.confirmX} y2={H - 4} stroke="#22c55e" stroke-width="2" />
			{/if}
			<line x1={g.heardX} y1="4" x2={g.heardX} y2={H - 4} stroke="#3b82f6" stroke-width="2" stroke-dasharray="4 3" />
			<text
				x={anchorEnd(g.heardX) ? g.heardX - 6 : g.heardX + 6}
				y="12"
				text-anchor={anchorEnd(g.heardX) ? 'end' : 'start'}
				fill="#93c5fd"
				font-size="11">{g.heardLabel}</text
			>
		</svg>
	</div>
{/if}
