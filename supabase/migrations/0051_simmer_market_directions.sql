-- ============================================================================
-- Migration 0051 — market direction readings, auto bias source, bias on paper trades
-- ----------------------------------------------------------------------------
-- docs/simmer_overnight_rq_impl_spec.md §9.5. Backend-only tables (RLS on, no browser
-- policies; the service role writes).
--
-- APPLY: make db-push   (idempotent)
-- ============================================================================

-- Every market-direction reading, both sources mixed, kept 90 days:
--   matrix     — one row each time the Matrix bias label changes (NDX, else SPX)
--   rq_breadth — one row every 5 min: RelativeQs's Nasdaq-100 breadth (share of members up)
create table if not exists public.market_directions (
    id           uuid        primary key default gen_random_uuid(),
    session_date date        not null,
    at           timestamptz not null default now(),
    source       text        not null check (source in ('matrix', 'rq_breadth')),
    label        text        check (label in ('bullish', 'mild_bullish', 'neutral',
                                              'mild_bearish', 'bearish')),
    symbol       text,                  -- matrix: NDX / SPX
    score        numeric,               -- matrix: directional score
    equal_pct    numeric,               -- rq_breadth: share of members up (0–1)
    cap_pct      numeric,               -- rq_breadth: share of index weight up (0–1)
    advancers    int,
    decliners    int,
    measured     int,
    state        text                   -- rq_breadth: broad | mixed | narrow
);
create index if not exists market_directions_day_idx
    on public.market_directions (session_date, source, at);
alter table public.market_directions enable row level security;

-- Auto mode reads one source; manual may be on with nothing picked (= no bias applies).
alter table public.simmer_market_bias
    add column if not exists source text not null default 'rq_breadth';
alter table public.simmer_market_bias drop constraint if exists simmer_market_bias_source_check;
alter table public.simmer_market_bias add constraint simmer_market_bias_source_check
    check (source in ('rq_breadth', 'matrix'));

-- The bias in effect when a paper position opened and closed.
alter table public.simmer_paper_trades
    add column if not exists entry_bias   text,
    add column if not exists exit_bias    text,
    add column if not exists bias_mode    text,     -- auto | manual (at entry)
    add column if not exists bias_source  text,     -- rq_breadth | matrix (auto only)
    add column if not exists bias_changes int;      -- auto: bias changes that day before entry

-- Roll-off (0050) also keeps market_directions to 90 days.
create or replace function public.simmer_paper_roll_off(keep_days int default 90)
returns int language plpgsql security definer set search_path = public as $$
declare
    n int;
begin
    with gone as (
        delete from simmer_paper_trades
         where status = 'closed' and pnl is not null
           and exit_at < now() - make_interval(days => keep_days)
           and user_id in (select user_id from simmer_paper_accounts)
        returning user_id, kind, variant, pnl, source
    ), old as (
        select user_id, kind, variant, sum(pnl) as pnl,
               coalesce(sum(pnl) filter (where source = 'backtest'), 0) as bt,
               count(*) as trades, count(*) filter (where pnl > 0) as wins
          from gone group by user_id, kind, variant
    ), ins as (
        insert into simmer_paper_carried as c (user_id, kind, variant, pnl, backtest_pnl, trades, wins)
        select user_id, kind, variant, pnl, bt, trades, wins from old
        on conflict (user_id, kind, variant) do update
           set pnl = c.pnl + excluded.pnl, backtest_pnl = c.backtest_pnl + excluded.backtest_pnl,
               trades = c.trades + excluded.trades, wins = c.wins + excluded.wins
        returning 1
    )
    select coalesce(sum(trades), 0) into n from old;

    delete from simmer_overnight_calls
     where at < now() - make_interval(days => keep_days);
    delete from simmer_market_bias
     where session_date < (now() - make_interval(days => keep_days))::date;
    delete from market_directions
     where session_date < (now() - make_interval(days => keep_days))::date;
    return n;
end $$;

revoke all on function public.simmer_paper_roll_off(int) from public, anon, authenticated;
grant execute on function public.simmer_paper_roll_off(int) to service_role;

notify pgrst, 'reload schema';
