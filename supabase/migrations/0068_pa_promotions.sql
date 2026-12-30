-- 0068_pa_promotions.sql
-- The bar a test rule is judged by (docs/simmer_path_a_spec.md §18.35, part a; owner,
-- 2026-12-29): one row per verdict on the "confirmed move, no strong news" test rule —
-- a complete block of counted moves (at least 30, from at least 10 trading days and
-- 8 tickers; more than 30 when moves come fast) that passed or failed, a promotion, a
-- pull-back.
--
--   pa_promotions   NEW. The rows ARE the record: the rule's state (blocks required,
--                   passing blocks in a row, test-only or passed its bar) is read from
--                   the last one. Unique on (rule, block_no), so a count that runs
--                   twice cannot judge twice. Kept for good — pa_roll_off does not
--                   touch it. RLS is on and there is NO policy: only the engine
--                   (service role) reads or writes it; no customer route selects it.
--
-- This part records and shows. Nothing books a trade or sends an alert because of a
-- row here.
--
-- APPLY: make db-push   (idempotent; safe to re-run).
-- ============================================================================

create table if not exists public.pa_promotions (
    rule         text        not null check (length(rule) between 1 and 40),
    block_no     integer     not null check (block_no >= 1),
    day          date        not null,                 -- the trading day it was judged for
    event        text        not null check (event in ('passed', 'failed', 'promoted',
                                                       'pulled_back')),
    cut          boolean     not null default false,   -- ended early by a pull-back
    passed       boolean     not null,
    n            integer     not null check (n >= 0),      -- 30 or more; fewer only when cut
    avg_pct      numeric,                              -- after the spread and fees
    win_share    numeric     check (win_share is null or win_share between 0 and 1),
    days         integer     not null default 0 check (days >= 0),
    tickers      integer     not null default 0 check (tickers >= 0),
    reason       text        not null default '' check (length(reason) <= 300),
    required     integer     not null check (required between 2 and 4),   -- after this row
    streak       integer     not null check (streak >= 0),                -- after this row
    state        text        not null check (state in ('test', 'live')),  -- after this row
    promoted_day date,
    last_key     text        not null default '' check (length(last_key) <= 120),
    mailed_at    timestamptz,
    created_at   timestamptz not null default now(),
    primary key (rule, block_no),
    check ((state = 'live') = (promoted_day is not null)),
    check (not (cut and passed))
);

alter table public.pa_promotions enable row level security;
revoke all on table public.pa_promotions from public, anon, authenticated;
grant all on table public.pa_promotions to service_role;
