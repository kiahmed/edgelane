-- 0066_keep_test_records.sql
-- The test ledgers' record is kept for good (owner, 2026-12-29: "make sure these
-- records stay in database … so we can come back and reanalyze what happened to those
-- test signals").
--
-- The 90-day clean-up (pa_roll_off, 0057) removed EVERY closed pa_paper_trades row and
-- EVERY pa_listen_items row older than 90 days, and the minute archive removed every
-- pa_minute_data row older than 90 days — so the test trades a rule is judged on, the
-- items that explain them and the prices they are replayed on would all be gone before
-- anyone could look again.
--
-- Kept from now on, everything else is cleaned up as before:
--   pa_paper_trades   the test ledgers: account_key 'listen_test' (confirmed moves with
--                     no news) and 'listen_trial_<label>' (the trial rules). No user's
--                     paper account is one of these.
--   pa_listen_items   an item a test trade or a trial rule looked at: it carries a step
--                     named "test" or "trial" (booked or not — the "not" is part of
--                     the record).
--   pa_minute_data    a ticker-day on which a test-ledger trade was opened (about 50 KB
--                     a row; a few rows a week).
--
--   pa_roll_off              REPLACED: the same deletes, minus the rows above.
--   pa_minute_roll_off       NEW: the minute archive's clean-up, minus the rows above.
--                            The engine calls it instead of a plain delete; if it is
--                            missing the engine deletes nothing and says so.
--
-- APPLY: make db-push   (idempotent; safe to re-run).
-- ============================================================================

create or replace function public.pa_is_test_ledger(p_account_key text)
returns boolean
language sql
immutable
as $$
    select coalesce(p_account_key, '') = 'listen_test'
        or coalesce(p_account_key, '') like 'listen\_trial\_%';
$$;
revoke all on function public.pa_is_test_ledger(text) from public, anon, authenticated;
grant execute on function public.pa_is_test_ledger(text) to service_role;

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
    return n;
end;
$$;
revoke all on function public.pa_roll_off(int) from public, anon, authenticated;
grant execute on function public.pa_roll_off(int) to service_role;

-- The minute archive's clean-up: ticker-days before p_before, except those on which a
-- test-ledger trade was opened. Returns how many rows went.
create or replace function public.pa_minute_roll_off(p_before date)
returns int
language plpgsql
security definer
set search_path = public
as $$
declare
    n int := 0;
begin
    if p_before is null then
        return 0;
    end if;
    delete from public.pa_minute_data m
     where m.day < p_before
       and not exists (
           select 1 from public.pa_paper_trades t
            where public.pa_is_test_ledger(t.account_key)
              and upper(t.ticker) = upper(m.ticker)
              and coalesce(t.trading_day,
                           (t.opened_at at time zone 'America/New_York')::date) = m.day);
    get diagnostics n = row_count;
    return n;
end;
$$;
revoke all on function public.pa_minute_roll_off(date) from public, anon, authenticated;
grant execute on function public.pa_minute_roll_off(date) to service_role;
