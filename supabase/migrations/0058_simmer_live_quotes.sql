-- 0058: Path B decides on live quotes only; Simmer yields to manual control of a live order.
-- Additive and idempotent. docs/simmer_path_b_spec.md §C, §10.3.

-- When the row's baseline was read from quotes stamped since today's 09:30 ET. NULL = the
-- baseline is still the pre-open one (last night's / pre-market quotes): analysis only,
-- no call is made and nothing is traded from it.
alter table public.simmer_overnight
    add column if not exists live_baseline_at timestamptz;

-- When the user was seen editing or cancelling this order at the broker. From then on
-- Simmer leaves the position alone, except to close it 5 minutes before the session close.
alter table public.simmer_live_orders
    add column if not exists manual_at timestamptz;
