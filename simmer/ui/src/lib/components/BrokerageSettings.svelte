<script lang="ts">
	// Paper account on (default) or a real brokerage. Connecting a broker is phase 2:
	// for now the choice is saved and shown, nothing is sent to a broker.
	import { postJSON, errorMessage } from '$lib/api';
	import { toast } from '$lib/stores/toast.svelte';
	import type { PaperAccount } from '$lib/paper';

	let { account, onchange }: { account: PaperAccount; onchange: (a: PaperAccount) => void } = $props();
	let saving = $state(false);

	const BROKERS = [
		{ id: 'webull', name: 'Webull', kind: 'Brokerage' },
		{ id: 'tradier', name: 'Tradier', kind: 'Brokerage' },
		{ id: 'snaptrade', name: 'SnapTrade', kind: 'Connects many brokers' }
	] as const;

	async function save(patch: Partial<PaperAccount>, msg: string): Promise<boolean> {
		saving = true;
		try {
			await postJSON('/simmer/paper/account', patch);
			onchange({ ...account, ...patch });
			toast(msg);
			return true;
		} catch (e) {
			toast(errorMessage(e));
			return false;
		} finally {
			saving = false;
		}
	}
</script>

<div class="space-y-4">
	<div class="card p-4">
		<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">Account</h2>
		<p class="mb-3 text-[0.72rem] text-slate-500">
			The paper account trades every overnight-mover signal with $10,000 of play money. Turn it off to
			trade through a real brokerage account instead.
		</p>
		<label class="toggle-row cursor-pointer">
			<span>Use the paper account</span>
			<input
				type="checkbox"
				checked={account.paper_enabled}
				disabled={saving}
				onchange={async (e) => {
					const box = e.currentTarget as HTMLInputElement;
					const on = box.checked;
					// not saved → put the box back to what is actually saved
					if (!(await save({ paper_enabled: on }, on ? 'Paper account on' : 'Paper account off')))
						box.checked = account.paper_enabled;
				}}
			/>
		</label>
	</div>

	{#if !account.paper_enabled}
		<div class="card p-4">
			<h2 class="mb-1 text-[0.7rem] font-bold tracking-wider text-slate-400 uppercase">
				Brokerage account
			</h2>
			<p class="mb-3 text-[0.72rem] text-slate-500">
				Pick the brokerage to connect. Connecting and placing real orders is coming next; until then no
				orders are sent anywhere.
			</p>
			<div class="grid gap-3 sm:grid-cols-3">
				{#each BROKERS as b (b.id)}
					<button
						type="button"
						class="rounded-xl border p-3 text-left transition-colors {account.broker === b.id
							? 'border-emerald-500/50 bg-emerald-500/10'
							: 'border-slate-700/50 hover:border-slate-500/60'}"
						disabled={saving}
						onclick={() => save({ broker: b.id }, `${b.name} selected`)}
					>
						<div class="mb-1 font-bold text-slate-100">{b.name}</div>
						<div class="text-[0.72rem] text-slate-400">{b.kind}</div>
						<div class="mt-2 text-[0.65rem] text-slate-500">
							{account.broker === b.id ? 'Selected · connection coming soon' : 'Coming soon'}
						</div>
					</button>
				{/each}
			</div>
		</div>
	{/if}
</div>
