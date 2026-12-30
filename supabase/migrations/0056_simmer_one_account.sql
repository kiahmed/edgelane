-- 0056 — Simmer as one system (2026-12-21): one paper account per user takes every
-- trade whatever its origin, and the user's one live broker setup copies them.
-- (docs/simmer_path_b_spec.md §10.6)
--
-- simmer_paper_trades
--   origin       'rq' (Path B, RelativeQs overnight movers — every row so far),
--                'watchlist' (Path A2, the redesigned watchlist path),
--                'move' (added 2026-12-29 with 0069: a confirmed move, paper only).
--                The list is changed HERE as well as in 0069 because db_push re-runs
--                every file in order and stops at the first failure: with one 'move'
--                row in the table, re-adding the old two-value check would fail.
--   structures   + single-leg long options buy_call / buy_put: long_strike only.
--   exit_reason  + stop / target / expired (a trade's own exit rules).
--   The one-open-position rule becomes per origin, so a watchlist trade and an RQ
--   trade on the same name never block each other.
-- simmer_live_orders: kind (credit | debit), origin, single-leg (short_strike null).
-- simmer_live_accounts.rq_only: live copies RQ trades only (default ON — the newer
--   paths stay off real money until the user unticks it).
-- Idempotent (db_push re-runs every file).

alter table public.simmer_paper_trades add column if not exists origin text not null default 'rq';
alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_origin_check;
alter table public.simmer_paper_trades add constraint simmer_paper_trades_origin_check
    check (origin in ('rq', 'watchlist', 'move'));

alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_structure_check;
alter table public.simmer_paper_trades add constraint simmer_paper_trades_structure_check
    check (structure in ('sell_bull_put', 'sell_bear_call', 'buy_bull_call', 'buy_bear_put',
                         'buy_call', 'buy_put'));

alter table public.simmer_paper_trades alter column short_strike drop not null;
alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_legs_check;
alter table public.simmer_paper_trades add constraint simmer_paper_trades_legs_check
    check ((structure in ('buy_call', 'buy_put')) = (short_strike is null));

alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_exit_reason_check;
alter table public.simmer_paper_trades add constraint simmer_paper_trades_exit_reason_check
    check (exit_reason in ('exit', 'flip', 'close', 'stop', 'target', 'expired'));

-- rebuilt once (when it still lacks origin), not on every re-run
do $$
begin
    if exists (select 1 from pg_indexes where schemaname = 'public'
               and indexname = 'simmer_paper_trades_open_uidx' and indexdef not ilike '%origin%') then
        drop index public.simmer_paper_trades_open_uidx;
    end if;
end $$;
create unique index if not exists simmer_paper_trades_open_uidx
    on public.simmer_paper_trades (user_id, symbol, kind, variant, origin)
    where status = 'open' and source = 'live';

create index if not exists simmer_paper_trades_origin_idx
    on public.simmer_paper_trades (origin, status);

comment on column public.simmer_paper_trades.origin is
    'Where the trade came from: rq (Path B overnight movers), watchlist (Path A2), move (a confirmed move, paper only). The balance takes every origin.';

-- live orders: the kind and origin of the paper trade they copy; single-leg options
alter table public.simmer_live_orders add column if not exists kind text not null default 'credit';
alter table public.simmer_live_orders drop constraint if exists simmer_live_orders_kind_check;
alter table public.simmer_live_orders add constraint simmer_live_orders_kind_check
    check (kind in ('credit', 'debit'));
alter table public.simmer_live_orders add column if not exists origin text not null default 'rq';
alter table public.simmer_live_orders alter column short_strike drop not null;

-- the user's live setup: copy RQ trades only (on by default)
alter table public.simmer_live_accounts add column if not exists rq_only boolean not null default true;
