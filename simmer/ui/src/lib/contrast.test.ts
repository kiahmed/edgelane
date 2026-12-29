// Owner, 2026-12-29: "We don't need that styling class at all. Make sure to get rid of it
// from the whole site so that it doesn't appear anywhere." — the dim grey text
// (slate-500 / slate-600) and faded text that was hard to read on the dark background.
// Text is slate-400 or brighter, and nothing readable is shown faded. This test fails on
// the ways it was written so far; the faded style-block uses that remain (disabled
// buttons, the paywall blur, chart bars) are counted per file below.
import { describe, expect, it } from 'vitest';

// every source file of the site, as text (Vite reads them; tests are left out below)
const SOURCES = import.meta.glob('/src/**/*.{svelte,ts,css,html}', {
	query: '?raw',
	import: 'default',
	eager: true
}) as Record<string, string>;

/** The test runner hands a stylesheet back EMPTY (it does not process CSS), which would
 *  leave app.css unchecked — so stylesheets are read from disk instead. */
async function sources(): Promise<Record<string, string>> {
	const mod = 'node:fs'; // by name, so the page's type check needs no Node types
	const fs = await import(/* @vite-ignore */ mod);
	const out: Record<string, string> = {};
	for (const [f, text] of Object.entries(SOURCES)) {
		if (/\.test\.ts$/.test(f)) continue;
		out[f] = f.endsWith('.css') ? String(fs.readFileSync(`.${f}`, 'utf8')) : text;
	}
	return out;
}

const BANNED: [RegExp, string][] = [
	[/text-(slate|gray|zinc|neutral|stone)-(500|600|700|800|900)\b/, 'dim text class'],
	[/text-(slate|gray|zinc|neutral|stone)-\d+\/\d+/, 'text class made see-through'],
	[/text-\[#(64748b|475569|334155)\]/i, 'dim text colour'],
	// #334155 is left out on purpose: ReadinessCard uses it as dark text on a light box
	[/(?<![-\w])color:\s*#(64748b|475569)\b/i, 'dim text colour in a style'],
	// any opacity class below 90, also behind `class:` or `hover:`; `disabled:` is allowed
	[/(?<!disabled:)\bopacity-(?:[1-8]\d?\b(?!\d)|\[)/, 'faded element']
];

/** what is wrong with one line of source, or [] */
function dim(line: string): string[] {
	return BANNED.filter(([re]) => re.test(line)).map(([, what]) => what);
}

// `opacity: 0.x` in a style block: only these, none of them readable text —
// disabled buttons and the gate button's hover, the paywall blur, the vetoed history
// bar and its legend swatch. A new one fails until it is judged and counted here.
const STYLE_FADE = /(?<![-\w])opacity:\s*0?\.\d/;
const STYLE_FADE_ALLOWED: Record<string, number> = {
	'/src/app.css': 4,
	'/src/lib/components/SocialShare.svelte': 1,
	'/src/lib/components/ReadinessHistory.svelte': 2
};

describe('readable text everywhere', () => {
	it('the rules catch the ways dim or faded text was written', () => {
		for (const bad of [
			'<div class="text-xs" class:opacity-50={line.live === false}>', // the line the owner saw
			'<span class="opacity-70">up</span>',
			'<span class="hover:opacity-50">x</span>',
			'<span class="opacity-[0.5]">x</span>',
			'<p class="text-xs text-slate-500">Nothing new today.</p>',
			'<span class="text-gray-600">x</span>',
			'<span class="text-slate-400/50">x</span>',
			'<p class="text-[#64748b]">x</p>',
			'		color: #64748b;',
			'<span style="color: #475569">x</span>'
		])
			expect(dim(bad), bad).not.toEqual([]);
		for (const fine of [
			'<p class="text-xs text-slate-400">ok</p>',
			'<svg class="h-4 w-4 opacity-90">',
			'<button class="disabled:opacity-50">',
			'		border-color: #64748b;',
			'		background-color: #475569;',
			'		color: #334155; /* dark text on a light box */'
		])
			expect(dim(fine), fine).toEqual([]);
		expect(STYLE_FADE.test('		opacity: 0.7;')).toBe(true);
		expect(STYLE_FADE.test('		opacity: .5;')).toBe(true);
		expect(STYLE_FADE.test('		opacity: 1;')).toBe(false);
		expect(STYLE_FADE.test('		opacity: 0;')).toBe(false);
		expect(STYLE_FADE.test('		fill-opacity: 0.4;')).toBe(false);
	});

	it('no dim grey text and no faded text anywhere on the site', async () => {
		const hits: string[] = [];
		const fades: Record<string, number> = {};
		const all = await sources();
		const names = Object.keys(all);
		expect(names.length).toBeGreaterThan(50); // the glob really found the site
		for (const f of names) {
			expect(all[f].length, `${f} was read empty`).toBeGreaterThan(0);
			all[f].split('\n').forEach((line: string, i: number) => {
				for (const what of dim(line)) hits.push(`${f}:${i + 1} ${what}: ${line.trim().slice(0, 90)}`);
				if (STYLE_FADE.test(line)) fades[f] = (fades[f] ?? 0) + 1;
			});
		}
		expect(hits).toEqual([]);
		expect(fades).toEqual(STYLE_FADE_ALLOWED);
	});
});
