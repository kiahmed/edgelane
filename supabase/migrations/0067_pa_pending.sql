-- 0067_pa_pending.sql
-- What is pending for a ticker (docs/simmer_path_a_spec.md §18.32, stage 1; owner,
-- 2026-12-29): the owner's notes ("FDA decision due Dec 30") and what the engine's own
-- morning lookup found scheduled. Stage 1 knows it and shows it on the admin's
-- Listeners page; no signal and no read of the live path uses it.
--
--   pa_pending    NEW: one row per pending story, plus the record of each ticker's
--                 last lookup (status 'nothing' / 'failed') so a restart does not
--                 search again. A found story the owner removed is kept as
--                 'dismissed' (hidden): it is still the record that the lookup ran. `text` is the owner's note exactly as typed — the
--                 only free text of a person in these tables: RLS is on and there is
--                 NO policy, so only the engine (service role) can read or write it.
--                 No customer route selects from it.
--   pa_roll_off   REPLACED: 0066's function plus one delete — a pending row 90 days
--                 after it expired.
--
-- APPLY: make db-push   (idempotent; safe to re-run).
-- ============================================================================

create table if not exists public.pa_pending (
    id          text        primary key check (id ~ '^[0-9a-f]{32}$'),
    ticker      text        not null check (ticker = upper(ticker)
                                            and length(ticker) between 1 and 12),
    origin      text        not null check (origin in ('note', 'lookup')),
    text        text        not null default '' check (length(text) <= 500),
    url         text        check (url is null or length(url) <= 500),
    written_by  text        check (written_by is null or length(written_by) <= 64),
    summary     text        not null default '' check (length(summary) <= 300),
    owner_date  date,                              -- the date the owner typed: it wins
    found_date  date,                              -- what the check found
    found_time  text        check (found_time is null or found_time ~ '^[0-2][0-9]:[0-5][0-9]$'),
    kind        text        not null default 'other'
                            check (kind in ('earnings', 'regulatory', 'legal',
                                            'corporate action', 'product', 'other')),
    status      text        not null default 'unchecked'
                            check (status in ('unchecked', 'confirmed', 'not found',
                                              'nothing', 'failed', 'dismissed')),
    fail_reason text        check (fail_reason is null or length(fail_reason) <= 120),
    sources     jsonb       not null default '[]'::jsonb,
    proposed    jsonb       not null default '[]'::jsonb,
    tries       integer     not null default 0 check (tries >= 0),
    checked_at  timestamptz,
    created_at  timestamptz not null default now(),
    expires     timestamptz not null,
    updated_at  timestamptz not null default now()
);
create index if not exists pa_pending_ticker_idx on public.pa_pending (ticker);
create index if not exists pa_pending_expires_idx on public.pa_pending (expires);
drop trigger if exists pa_pending_set_updated_at on public.pa_pending;
create trigger pa_pending_set_updated_at
    before update on public.pa_pending
    for each row execute function public.set_updated_at();

-- service role only: RLS on, no policy (anon / authenticated can read nothing)
alter table public.pa_pending enable row level security;
revoke all on table public.pa_pending from public, anon, authenticated;
grant all on table public.pa_pending to service_role;

-- ── pa_roll_off: 0066's function + the expired pending rows ─────────────────
create or replace function public.pa_roll_off(keep_days int default 90)
returns int
language plpgsql
security definer
set search_path = public
as $$
declare
    cutoff timestamptz := now() - make_interval(days => greatest(coalesce(keep_days, 90), 7));
    n int := 0;
    k int;
begin
    delete from public.pa_events       where received_at < cutoff;       get diagnostics k = row_count; n := n + k;
    delete from public.pa_signals      where ts < cutoff;                get diagnostics k = row_count; n := n + k;
    delete from public.pa_runs         where started_at < cutoff;        get diagnostics k = row_count; n := n + k;
    delete from public.pa_llm_calls    where ts < cutoff;                get diagnostics k = row_count; n := n + k;
    delete from public.pa_grades       where graded_at < cutoff;         get diagnostics k = row_count; n := n + k;
    -- kept: an item a test trade or a trial rule looked at
    delete from public.pa_listen_items
     where heard_at < cutoff
       and not (steps @> '[{"name": "test"}]'::jsonb or steps @> '[{"name": "trial"}]'::jsonb);
    get diagnostics k = row_count; n := n + k;
    -- kept: the test ledgers' trades
    delete from public.pa_paper_trades
     where status = 'closed' and coalesce(closed_at, opened_at) < cutoff
       and not public.pa_is_test_ledger(account_key);
    get diagnostics k = row_count; n := n + k;
    -- a pending story, 90 days after it stopped being pending (0067)
    delete from public.pa_pending where expires < cutoff;
    get diagnostics k = row_count; n := n + k;
    return n;
end;
$$;
revoke all on function public.pa_roll_off(int) from public, anon, authenticated;
grant execute on function public.pa_roll_off(int) to service_role;
