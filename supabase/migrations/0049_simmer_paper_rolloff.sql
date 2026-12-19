-- ============================================================================
-- Migration 0049 — Simmer paper account: keep 90 days of trades, keep the balance
-- ----------------------------------------------------------------------------
-- The 07:00 new-day reset (simmer_watcher.overnight_loop) calls
-- simmer_paper_roll_off(): closed paper trades older than 90 days are deleted and
-- their P&L, trade count and wins are folded into the account first, in the same
-- transaction, so the balance and win rate stay exact. Open trades are never touched.
--
-- APPLY: make db-push   (idempotent)
-- ============================================================================

alter table public.simmer_paper_accounts
    add column if not exists carried_pnl          numeric not null default 0,
    add column if not exists carried_backtest_pnl numeric not null default 0,
    add column if not exists carried_trades       int     not null default 0,
    add column if not exists carried_wins         int     not null default 0;

comment on column public.simmer_paper_accounts.carried_pnl is
    'Realized P&L of closed trades already rolled off (older than 90 days). Balance = starting_balance + carried_pnl + P&L of the trades kept.';

-- One statement: the rows a call deletes are exactly the rows it folds in, so two
-- callers at once can never count the same trade twice (the second deletes nothing).
-- Only trades with a P&L roll off — the same rule the page uses to count a trade.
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
        returning user_id, pnl, source
    ), old as (
        select user_id, sum(pnl) as pnl,
               coalesce(sum(pnl) filter (where source = 'backtest'), 0) as bt,
               count(*) as trades, count(*) filter (where pnl > 0) as wins
          from gone group by user_id
    ), upd as (
        update simmer_paper_accounts a
           set carried_pnl          = a.carried_pnl + old.pnl,
               carried_backtest_pnl = a.carried_backtest_pnl + old.bt,
               carried_trades       = a.carried_trades + old.trades,
               carried_wins         = a.carried_wins + old.wins
          from old
         where a.user_id = old.user_id
        returning 1
    )
    select coalesce(sum(trades), 0) into n from old;
    return n;
end $$;

revoke all on function public.simmer_paper_roll_off(int) from public, anon, authenticated;
grant execute on function public.simmer_paper_roll_off(int) to service_role;

notify pgrst, 'reload schema';
