-- ============================================================================
-- Migration 0059 — Simmer: per-user exits for news (watchlist) paper trades
-- ----------------------------------------------------------------------------
-- Stage 2 of the news listeners (docs/simmer_path_a_spec.md §18.16, owner
-- 2026-12-22): a confirmed news move books a debit paper trade (origin
-- 'watchlist') for every user watching the ticker. Each user picks the stop loss
-- and take profit, as % of the entry premium. NULL = the code defaults (stop 25 %,
-- take profit 40 %). Every news trade is also closed at 15:55 ET (no overnight
-- holds). RQ (overnight) trades are not affected.
--
-- Additive and idempotent. RLS and grants unchanged (backend-only table).
-- APPLY: make db-push
-- ============================================================================

alter table public.simmer_paper_accounts
    add column if not exists watchlist_sl_pct numeric,
    add column if not exists watchlist_tp_pct numeric;

do $$
begin
  if not exists (select 1 from pg_constraint
                 where conname = 'simmer_paper_accounts_watchlist_sl_pct_check') then
    alter table public.simmer_paper_accounts
        add constraint simmer_paper_accounts_watchlist_sl_pct_check
        check (watchlist_sl_pct is null or (watchlist_sl_pct >= 5 and watchlist_sl_pct <= 90));
  end if;
  if not exists (select 1 from pg_constraint
                 where conname = 'simmer_paper_accounts_watchlist_tp_pct_check') then
    alter table public.simmer_paper_accounts
        add constraint simmer_paper_accounts_watchlist_tp_pct_check
        check (watchlist_tp_pct is null or (watchlist_tp_pct >= 5 and watchlist_tp_pct <= 500));
  end if;
end $$;

comment on column public.simmer_paper_accounts.watchlist_sl_pct is
    'News (watchlist) paper trades: stop loss, % of the entry premium (5–90). NULL = 25.';
comment on column public.simmer_paper_accounts.watchlist_tp_pct is
    'News (watchlist) paper trades: take profit, % of the entry premium (5–500). NULL = 40.';
