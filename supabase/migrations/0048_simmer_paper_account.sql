-- ============================================================================
-- Migration 0048 — Simmer: paper account (Performance tab)
-- ----------------------------------------------------------------------------
-- Every Simmer user gets a $10,000 paper account. Each Path B signal is traded on
-- it as a 1-lot credit vertical, sold when the call fires and bought back when it
-- turns off, flips, or at 15:55 ET (app/simmer_paper.py). One row per position.
--
-- Backend-only, like the rest of the data plane: the browser never talks to
-- Supabase, so RLS is on with no browser policies; the service role writes.
--
-- APPLY: make db-push   (idempotent)
-- ============================================================================

create table if not exists public.simmer_paper_accounts (
    user_id          uuid        primary key references auth.users (id) on delete cascade,
    starting_balance numeric     not null default 10000,
    -- true = trade the paper account; false = the user picked a real brokerage instead
    paper_enabled    boolean     not null default true,
    -- the real brokerage they picked (connection comes in phase 2)
    broker           text        check (broker in ('webull', 'tradier', 'snaptrade')),
    created_at       timestamptz not null default now(),
    updated_at       timestamptz not null default now()
);

drop trigger if exists simmer_paper_accounts_set_updated_at on public.simmer_paper_accounts;
create trigger simmer_paper_accounts_set_updated_at
    before update on public.simmer_paper_accounts
    for each row execute function public.set_updated_at();

create table if not exists public.simmer_paper_trades (
    id            uuid        primary key default gen_random_uuid(),
    user_id       uuid        not null references auth.users (id) on delete cascade,
    symbol        text        not null,
    session_date  date        not null,
    structure     text        not null check (structure in ('sell_bull_put', 'sell_bear_call')),
    expiration    date        not null,
    short_strike  numeric     not null,
    long_strike   numeric     not null,
    qty           int         not null default 1,
    entry_credit  numeric     not null,          -- per share, e.g. 0.85 = $85 per contract
    entry_at      timestamptz not null,
    entry_conf    numeric,
    entry_spot    numeric,
    exit_debit    numeric,
    exit_at       timestamptz,
    exit_spot     numeric,
    exit_reason   text        check (exit_reason in ('exit', 'flip', 'close')),
    exit_call     text,                          -- the engine's call that closed it
    pnl           numeric,                       -- dollars, (credit - debit) x 100 x qty
    status        text        not null default 'open' check (status in ('open', 'closed')),
    source        text        not null default 'live' check (source in ('live', 'backtest')),
    created_at    timestamptz not null default now()
);

-- one open live position per user and ticker: a retried write can never open it twice
create unique index if not exists simmer_paper_trades_open_uidx
    on public.simmer_paper_trades (user_id, symbol) where status = 'open' and source = 'live';

create index if not exists simmer_paper_trades_user_idx
    on public.simmer_paper_trades (user_id, entry_at desc);

create index if not exists simmer_paper_trades_session_idx
    on public.simmer_paper_trades (session_date);

alter table public.simmer_paper_accounts enable row level security;
alter table public.simmer_paper_trades   enable row level security;

-- every current Simmer user starts with the paper account on
insert into public.simmer_paper_accounts (user_id)
select id from public.profiles where 'simmer' = any (tools_enabled)
on conflict (user_id) do nothing;

notify pgrst, 'reload schema';
