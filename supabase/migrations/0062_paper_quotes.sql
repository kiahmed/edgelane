-- 0062: each paper trade keeps the spread's own bid / ask (per share) when it opened and closed,
-- so the page can show what it would have made without a perfect mid fill.
-- NULL = not recorded. Additive and idempotent. docs/simmer_path_b_spec.md §9.6.
alter table public.simmer_paper_trades
    add column if not exists entry_bid numeric,
    add column if not exists entry_ask numeric,
    add column if not exists exit_bid  numeric,
    add column if not exists exit_ask  numeric;

notify pgrst, 'reload schema';
