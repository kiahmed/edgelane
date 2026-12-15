-- Migration 0046 — Reflex entry fast fill (per ticker).
-- reflex_fast_fill = true: a Reflex entry goes in at the LIVE ask and each
-- step-up re-chases the live ask (penny-wide, very liquid ETFs, where stepping
-- a tick at a time only loses the fill). null/false = step up from mid toward
-- the live ask, capped at first price + REFLEX_MAX_CHASE_PCT (default 25%).
-- Both are always capped by the account's $ max per Reflex contract.
-- Seeded on for SPY and QQQ (2026-12-14: a QQQ put missed for one cent).
-- Seeded once, when the column is first added — a later db-push never turns it
-- back on after you've cleared it.
do $$
begin
    if not exists (select 1 from information_schema.columns
                   where table_schema = 'public' and table_name = 'torque_tickers_setup'
                     and column_name = 'reflex_fast_fill') then
        alter table public.torque_tickers_setup add column reflex_fast_fill boolean;
        update public.torque_tickers_setup set reflex_fast_fill = true where ticker in ('SPY', 'QQQ');
    end if;
end $$;
