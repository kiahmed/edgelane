-- 0063_ticker_state.sql
-- One row per ticker the news listeners have followed (owner, 2026-12-25): its company
-- name and its last known state.
--   description — the company's name as the market-data quote gives it ("Moderna, Inc.
--                 Common Stock"). The watch list keeps only the symbol; the listeners
--                 need the name to match press releases and to check that an X account
--                 belongs to the company. Read from market data once per ticker, the
--                 first time it is followed inside trading hours, and kept here — so
--                 nothing reads it again each day or at each engine start.
--   watched     — the news listeners follow the ticker now for a user's watch list
--                 (admin included) or the RQ list. While true the state below is
--                 rewritten through each trading day; when it turns false the row
--                 stays as it was. A ticker on a watch list that the listeners do not
--                 follow (excluded from the news, or over their ticker limit) is false
--                 here: its row is not being updated.
--   day … story — the last state: the ET trading day it belongs to, the last price and
--                 when, the day's open / high / low / volume, the newest near-the-money
--                 option reading ({"t", "s": spot, "e": expiration, "c": [[strike, bid,
--                 ask, volume, open interest], …], "p": […]}), and the day's story
--                 lines for the ticker ([{"at", "platform", "gist", "direction",
--                 "materiality", "item_id", "live", "weight"}, …]).
-- Written by app/path_a/listen/ticker_state.py (state, watched) and names.py
-- (description) through the listeners' store, from data the engine already holds — no
-- extra market-data calls. The state is a record of where a ticker was left; the
-- listeners still start each day fresh (owner, 2026-12-22), nothing here feeds a trade.
-- NOT part of any roll-off: one small row per ticker is kept for good.
-- To make the engine read a name again (a company was renamed, or a symbol now belongs
-- to another company): set description to null AND restart the engine — a running
-- engine keeps the name in memory.
-- Market data and our own story lines only — no user data. Additive and idempotent.
create table if not exists public.pa_ticker_state (
    ticker      text        primary key check (ticker = upper(ticker)),
    description text,
    watched     boolean     not null default false,
    day         date,
    price       numeric,
    price_at    timestamptz,
    day_open    numeric,
    day_high    numeric,
    day_low     numeric,
    volume      bigint,
    options     jsonb,
    story       jsonb,
    updated_at  timestamptz not null default now()
);
create index if not exists pa_ticker_state_watched_idx on public.pa_ticker_state (watched);
drop trigger if exists pa_ticker_state_set_updated_at on public.pa_ticker_state;
create trigger pa_ticker_state_set_updated_at
    before update on public.pa_ticker_state
    for each row execute function public.set_updated_at();

-- Lock down: RLS on, zero policies, service_role only.
alter table public.pa_ticker_state enable row level security;
revoke all on table public.pa_ticker_state from public, anon, authenticated;
grant all on table public.pa_ticker_state to service_role;

notify pgrst, 'reload schema';
