-- ============================================================================
-- Migration 0050 — Simmer Path B: call log, market bias, paper variants + debit shadows
-- ----------------------------------------------------------------------------
-- docs/simmer_path_b_spec.md §9. Backend-only tables (RLS on, no browser
-- policies; the service role writes).
--
-- APPLY: make db-push   (idempotent)
-- ============================================================================

-- Every confirmed Path B call change, per name per day (a few rows each). Kept 90 days.
create table if not exists public.simmer_overnight_calls (
    id           uuid        primary key default gen_random_uuid(),
    session_date date        not null,
    symbol       text        not null,
    at           timestamptz not null,
    call         text        not null,
    prev_call    text,
    confidence   numeric,
    source       text,
    grade        text
);
create index if not exists simmer_overnight_calls_day_idx
    on public.simmer_overnight_calls (session_date, symbol, at);
alter table public.simmer_overnight_calls enable row level security;

-- A user's market bias for one trading day. No row = no bias (a new day starts blank).
-- mode auto = read live from the Matrix bias engine (NDX, else SPX); manual = `bias`.
create table if not exists public.simmer_market_bias (
    user_id      uuid        not null references auth.users (id) on delete cascade,
    session_date date        not null,
    enabled      boolean     not null default true,                    -- false = turned off
    mode         text        not null default 'manual' check (mode in ('auto', 'manual')),
    bias         text        check (bias in ('bullish', 'mild_bullish', 'neutral',
                                             'mild_bearish', 'bearish')),
    updated_at   timestamptz not null default now(),
    primary key (user_id, session_date)
);
alter table public.simmer_market_bias enable row level security;

-- Paper trades: credit or debit (the shadow), base (engine) or bias (user's bias) variant.
alter table public.simmer_paper_trades
    add column if not exists kind        text not null default 'credit',
    add column if not exists variant     text not null default 'base',
    add column if not exists entry_grade text,
    add column if not exists exit_grade  text;
alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_structure_check;
-- (2026-12-29: the list is the FINAL one — with 'buy_call' / 'buy_put', which 0056 added.
-- db_push re-runs every file in order and stops at the first failure: with the old four
-- here, the first single-leg row in the table made this statement fail and nothing after
-- it ran. Every copy of a re-added check must hold the final list; a test holds that.)
alter table public.simmer_paper_trades add constraint simmer_paper_trades_structure_check
    check (structure in ('sell_bull_put', 'sell_bear_call', 'buy_bull_call', 'buy_bear_put',
                         'buy_call', 'buy_put'));
alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_kind_check;
alter table public.simmer_paper_trades add constraint simmer_paper_trades_kind_check
    check (kind in ('credit', 'debit'));
alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_variant_check;
alter table public.simmer_paper_trades add constraint simmer_paper_trades_variant_check
    check (variant in ('base', 'bias'));
comment on column public.simmer_paper_trades.entry_credit is
    'Price per share at entry: credit received (kind=credit) or debit paid (kind=debit).';
comment on column public.simmer_paper_trades.exit_debit is
    'Price per share at exit: debit paid to close (credit) or value received (debit).';

-- one open live position per user, ticker, kind and variant
drop index if exists public.simmer_paper_trades_open_uidx;
create unique index if not exists simmer_paper_trades_open_uidx
    on public.simmer_paper_trades (user_id, symbol, kind, variant)
    where status = 'open' and source = 'live';

-- Trades from before this change were taken with no bias set: the "with bias" view is the
-- same trades. Copy each into the bias variant once, so every view is a plain filter.
-- One-shot: once any bias row exists (this ran, or the new code traded) it never reruns.
-- Apply together with the backend deploy (outside market hours) so no base-only trade lands
-- between the two.
insert into public.simmer_paper_trades (
    user_id, symbol, session_date, structure, expiration, short_strike, long_strike, qty,
    entry_credit, entry_at, entry_conf, entry_spot, exit_debit, exit_at, exit_spot,
    exit_reason, exit_call, pnl, status, source, kind, variant)
select user_id, symbol, session_date, structure, expiration, short_strike, long_strike, qty,
       entry_credit, entry_at, entry_conf, entry_spot, exit_debit, exit_at, exit_spot,
       exit_reason, exit_call, pnl, status, source, kind, 'bias'
  from public.simmer_paper_trades b
 where b.variant = 'base'
   and not exists (select 1 from public.simmer_paper_trades x
                    where x.variant = 'bias' and x.user_id = b.user_id and x.symbol = b.symbol
                      and x.entry_at = b.entry_at and x.kind = b.kind and x.source = b.source)
   and not exists (select 1 from public.simmer_paper_trades where variant = 'bias');

-- Rolled-off totals per strategy and variant, so every view's balance stays exact.
create table if not exists public.simmer_paper_carried (
    user_id      uuid    not null references auth.users (id) on delete cascade,
    kind         text    not null,
    variant      text    not null,
    pnl          numeric not null default 0,
    backtest_pnl numeric not null default 0,
    trades       int     not null default 0,
    wins         int     not null default 0,
    primary key (user_id, kind, variant)
);
alter table public.simmer_paper_carried enable row level security;

-- carry anything 0049 already folded (credit trades, the same in both views)
insert into public.simmer_paper_carried (user_id, kind, variant, pnl, backtest_pnl, trades, wins)
select user_id, 'credit', v.variant, carried_pnl, carried_backtest_pnl, carried_trades, carried_wins
  from public.simmer_paper_accounts cross join (values ('base'), ('bias')) as v(variant)
 where carried_trades > 0
on conflict (user_id, kind, variant) do nothing;
update public.simmer_paper_accounts
   set carried_pnl = 0, carried_backtest_pnl = 0, carried_trades = 0, carried_wins = 0
 where carried_trades > 0;

-- One statement: the rows deleted are exactly the rows folded in.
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
    return n;
end $$;

revoke all on function public.simmer_paper_roll_off(int) from public, anon, authenticated;
grant execute on function public.simmer_paper_roll_off(int) to service_role;

notify pgrst, 'reload schema';
