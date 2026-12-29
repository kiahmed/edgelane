-- 0065_cost_days.sql
-- Daily cost totals, kept for good (owner, 2026-12-29: the Listeners page's
-- "Sources & costs" view shows what each paid source has cost today and since the
-- first record).
--
-- X usage already has a table that is never cleaned up (pa_x_usage, one row per day).
-- A model call's cost is stored with the call (pa_llm_calls.cost_usd), and those rows
-- are removed after 90 days (pa_roll_off) — so a model's "since the first record"
-- total would silently start 90 days ago. This table keeps one row per day and model
-- provider; the engine writes a finished day's totals before the clean-up can reach it.
--
--   pa_cost_days   NEW: (day, source) → usd, calls, searches. `source` is the model
--                  provider as stored on the call ('gemini', 'openrouter', …). `day`
--                  is the New York calendar day. Not in pa_roll_off: never cleaned up.
--                  Totals only — no prompt, no ticker, no user data.
--
-- APPLY: make db-push   (idempotent; safe to re-run).
-- ============================================================================

create table if not exists public.pa_cost_days (
    day         date        not null,
    source      text        not null check (source = lower(source)
                                            and length(source) between 1 and 40),
    usd         numeric(14,6) not null default 0 check (usd >= 0),
    calls       integer     not null default 0 check (calls >= 0),
    searches    integer     not null default 0 check (searches >= 0),
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now(),
    primary key (day, source)
);
drop trigger if exists pa_cost_days_set_updated_at on public.pa_cost_days;
create trigger pa_cost_days_set_updated_at
    before update on public.pa_cost_days
    for each row execute function public.set_updated_at();

alter table public.pa_cost_days enable row level security;
revoke all on table public.pa_cost_days from public, anon, authenticated;
grant all on table public.pa_cost_days to service_role;

notify pgrst, 'reload schema';
