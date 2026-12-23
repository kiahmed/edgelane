-- 0061_minute_data.sql
-- Minute data kept for later analysis (owner, 2026-12-22): for every ticker the
-- listeners watch (watchlists and RQ), one row per ticker per ET day holding
--   bars    — the day's 1-minute price and volume bars, as compact arrays
--             [minutes since ET midnight, open, high, low, close, volume]
--   options — every near-the-money option snapshot the engine took that day
--             (from 09:33 ET; about every 10 minutes, more often around news):
--             {"t": "HH:MM:SS" ET, "s": spot, "e": expiration,
--              "c": [[strike, bid, ask, volume, open interest], …], "p": [… puts]}
-- Written by app/path_a/listen/minute_archive.py from data the engine already has in
-- memory, every ~15 minutes (no extra market-data calls during the day) and at the
-- day's closeout (one bar read per ticker after the close, for the final minutes).
-- Rolling retention: 90 days, deleted by the same module (its own roll-off; not part
-- of pa_roll_off or the paper account's roll-off). Market data only — no user data.
create table if not exists public.pa_minute_data (
    ticker      text        not null check (ticker = upper(ticker)),
    day         date        not null,                 -- ET trading day
    bars        jsonb       not null default '[]'::jsonb,
    options     jsonb       not null default '[]'::jsonb,
    bars_n      int         not null default 0,
    options_n   int         not null default 0,
    updated_at  timestamptz not null default now(),
    primary key (ticker, day)
);
create index if not exists pa_minute_data_day_idx on public.pa_minute_data (day);
drop trigger if exists pa_minute_data_set_updated_at on public.pa_minute_data;
create trigger pa_minute_data_set_updated_at
    before update on public.pa_minute_data
    for each row execute function public.set_updated_at();

-- Lock down: RLS on, zero policies, service_role only.
alter table public.pa_minute_data enable row level security;
revoke all on table public.pa_minute_data from public, anon, authenticated;
grant all on table public.pa_minute_data to service_role;
