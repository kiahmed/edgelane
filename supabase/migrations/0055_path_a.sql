-- ============================================================================
-- Migration 0055 — Simmer Path A v2 (P1 move catcher): the pa_* tables
-- ----------------------------------------------------------------------------
-- docs/simmer_path_a_spec.md §12.2. Path A's own state, separate from Path B
-- (C2, C7): nothing here touches a simmer_* table and no Path A code writes one.
--
--   pa_mover_maps       per-ticker movers map (§6): entries + user edits
--   pa_runs             one row per pipeline run / stage
--   pa_signals          every decision (quiet/watch/go) — trading calls, admin only
--   pa_events           webhook / news intake (§9), idempotent on (source, event_id)
--   pa_paper_accounts   Path A's own paper account(s)
--   pa_paper_trades     Path A paper trades (simulated fills; never a broker order)
--   pa_grades           §10 grades of calls and trades at +15/+30/+60/close
--   pa_llm_calls        LLM/search cost ledger (§11; seeds the daily cap on restart)
--   pa_webhook_sources  webhook sources: on/off, credibility, rate limit
--
-- Webhook HMAC secrets are deliberately NOT stored here (team brief rule 4; the
-- spec's "secret encrypted" column is superseded): they live in the gitignored
-- backend config and reach the webhook through an injected mapping. A source
-- needs a configured secret to authenticate; this table only switches it on/off
-- and tunes it.
--
-- Security: backend-only (service_role). RLS on with ZERO policies on every
-- table, every privilege revoked from anon/authenticated (and PUBLIC), granted to
-- service_role only. RPCs are SECURITY DEFINER with a pinned search_path and
-- EXECUTE for service_role only.
--
-- Retention: rolling 90 days (like Path B) — public.pa_roll_off(keep_days)
-- deletes events, signals, runs, LLM calls, grades and CLOSED paper trades older
-- than keep_days. Mover maps, paper accounts (they carry the running balance)
-- and webhook sources are kept. The loop calls it once a day.
--
-- APPLY: make db-push   (idempotent; safe to re-run). NOT applied by P1 — the
-- owner applies it with the go for wiring Path A in.
-- ============================================================================

-- ── pa_mover_maps ───────────────────────────────────────────────────────────
create table if not exists public.pa_mover_maps (
    ticker      text        primary key check (ticker = upper(ticker)),
    entries     jsonb       not null default '[]'::jsonb,
    built_at    timestamptz,
    user_edits  jsonb       not null default '[]'::jsonb,   -- user edits win over refreshes
    detail      jsonb,
    updated_at  timestamptz not null default now()
);
drop trigger if exists pa_mover_maps_set_updated_at on public.pa_mover_maps;
create trigger pa_mover_maps_set_updated_at
    before update on public.pa_mover_maps
    for each row execute function public.set_updated_at();

-- ── pa_runs ─────────────────────────────────────────────────────────────────
create table if not exists public.pa_runs (
    id           bigint      generated always as identity primary key,
    ticker       text        not null,
    stage        text        not null,
    started_at   timestamptz not null default now(),
    finished_at  timestamptz,
    status       text,
    output       jsonb,
    detail       jsonb
);
create index if not exists pa_runs_ticker_started_idx on public.pa_runs (ticker, started_at desc);
create index if not exists pa_runs_started_idx        on public.pa_runs (started_at);

-- ── pa_signals ──────────────────────────────────────────────────────────────
create table if not exists public.pa_signals (
    id            bigint      generated always as identity primary key,
    ticker        text        not null,
    ts            timestamptz not null,
    state         text        not null check (state in ('quiet', 'watch', 'go')),
    direction     text        not null check (direction in ('up', 'down', 'none')),
    conviction    int         check (conviction between 0 and 100),
    size          numeric,                       -- expected move, %
    horizon_min   int,
    reasons       jsonb       not null default '[]'::jsonb,
    sources       jsonb       not null default '[]'::jsonb,
    shadow        boolean     not null default true,
    rule_version  text,
    detail        jsonb,                         -- breakout / explanation refs
    created_at    timestamptz not null default now()
);
create index if not exists pa_signals_ts_idx        on public.pa_signals (ts desc);
create index if not exists pa_signals_ticker_ts_idx on public.pa_signals (ticker, ts desc);

-- ── pa_events ───────────────────────────────────────────────────────────────
create table if not exists public.pa_events (
    id               bigint      generated always as identity primary key,
    source           text        not null,
    event_id         text        not null,
    received_at      timestamptz not null default now(),
    published_at     timestamptz,                 -- the provider's time (§9)
    headline         text        not null,
    url              text,
    summary          text,
    sentiment        text,
    tickers          text[]      not null default '{}',   -- as sent
    companies        text[]      not null default '{}',
    matched_tickers  text[]      not null default '{}',   -- watched tickers it reached
    match_kinds      jsonb,                                -- {ticker: explicit|alias}
    credibility      numeric,
    -- unmatched | deferred (off-hours / loop off → 04:00 replay) | dispatched |
    -- debounced | evaluated (replayed)
    status           text        not null default 'deferred'
                     check (status in ('unmatched', 'deferred', 'dispatched', 'debounced',
                                       'evaluated')),
    dispatch         jsonb,                                -- {ticker: status}
    origin           text        not null default 'webhook',
    raw              jsonb,
    evaluated_at     timestamptz,
    detail           jsonb,
    constraint pa_events_source_event_key unique (source, event_id)
);
create index if not exists pa_events_status_received_idx on public.pa_events (status, received_at);
create index if not exists pa_events_received_idx        on public.pa_events (received_at desc);

-- ── pa_paper_accounts ───────────────────────────────────────────────────────
create table if not exists public.pa_paper_accounts (
    account_key    text        primary key,               -- e.g. 'path_a'
    starting_cash  numeric     not null default 10000,
    cash           numeric     not null default 10000,
    realised_pnl   numeric     not null default 0,
    open_trades    int         not null default 0,
    detail         jsonb,
    updated_at     timestamptz not null default now()
);
drop trigger if exists pa_paper_accounts_set_updated_at on public.pa_paper_accounts;
create trigger pa_paper_accounts_set_updated_at
    before update on public.pa_paper_accounts
    for each row execute function public.set_updated_at();

-- ── pa_paper_trades ─────────────────────────────────────────────────────────
create table if not exists public.pa_paper_trades (
    trade_id           text        primary key,
    account_key        text        not null,
    ticker             text        not null,
    status             text        not null default 'open',   -- open | closed
    play_type          text,
    legs               jsonb,
    contracts          int,
    entry_premium      numeric,
    entry_mid          numeric,
    opened_at          timestamptz,
    closed_at          timestamptz,
    exit_reason        text,
    fills              jsonb,
    realised_pct       numeric,
    realised_usd       numeric,
    max_gain_pct       numeric,
    max_available_pct  numeric,
    captured_ratio     numeric,
    event_type         text,
    decision           jsonb,
    tca                jsonb,       -- news_at, detected_at, decided_at, filled_at, exited_at, slippage
    premium_path       jsonb,
    exit_state         jsonb,       -- incremental exit-engine state (survives a restart)
    session_close      timestamptz,
    shadow             boolean     not null default true,
    trading_day        date,
    detail             jsonb,
    updated_at         timestamptz not null default now()
);
create index if not exists pa_paper_trades_account_status_idx
    on public.pa_paper_trades (account_key, status);
create index if not exists pa_paper_trades_opened_idx on public.pa_paper_trades (opened_at);
drop trigger if exists pa_paper_trades_set_updated_at on public.pa_paper_trades;
create trigger pa_paper_trades_set_updated_at
    before update on public.pa_paper_trades
    for each row execute function public.set_updated_at();

-- ── pa_grades ───────────────────────────────────────────────────────────────
create table if not exists public.pa_grades (
    subject_kind        text        not null,             -- signal | trade
    subject_id          text        not null,
    horizon             text        not null,             -- 15m | 30m | 60m | close
    ticker              text,
    graded_at           timestamptz not null default now(),
    direction_right     boolean,
    move_pct            numeric,
    predicted_move_pct  numeric,
    size_ratio          numeric,
    mfe_pct             numeric,
    mae_pct             numeric,
    time_to_move_min    numeric,
    realised_pct        numeric,
    captured_ratio      numeric,
    slippage_vs_mid     numeric,
    detail              jsonb,
    primary key (subject_kind, subject_id, horizon)
);
create index if not exists pa_grades_graded_idx        on public.pa_grades (graded_at);
create index if not exists pa_grades_ticker_graded_idx on public.pa_grades (ticker, graded_at desc);

-- ── pa_llm_calls ────────────────────────────────────────────────────────────
create table if not exists public.pa_llm_calls (
    id              bigint      generated always as identity primary key,
    ts              timestamptz not null default now(),
    ticker          text,
    stage           text,
    priority        text,                       -- breaking | normal | probe
    prompt_version  text,
    backend         text,
    model           text,
    tokens          jsonb,
    searches        int,
    cost_usd        numeric     not null default 0,
    latency_s       numeric,
    error           text,
    detail          jsonb
);
create index if not exists pa_llm_calls_ts_idx on public.pa_llm_calls (ts);

-- ── pa_webhook_sources (no secrets — see header) ────────────────────────────
create table if not exists public.pa_webhook_sources (
    name          text        primary key check (name ~ '^[a-z0-9][a-z0-9_-]{0,39}$'),
    enabled       boolean     not null default true,
    credibility   numeric     not null default 0.6 check (credibility between 0 and 1),
    rate_per_min  int         not null default 60 check (rate_per_min > 0),
    notes         text,
    created_at    timestamptz not null default now(),
    updated_at    timestamptz not null default now()
);
drop trigger if exists pa_webhook_sources_set_updated_at on public.pa_webhook_sources;
create trigger pa_webhook_sources_set_updated_at
    before update on public.pa_webhook_sources
    for each row execute function public.set_updated_at();

-- ── Lock down: RLS on, zero policies, service_role only ─────────────────────
do $$
declare
    t   text;
    seq text;
begin
    foreach t in array array['pa_mover_maps', 'pa_runs', 'pa_signals', 'pa_events',
                             'pa_paper_accounts', 'pa_paper_trades', 'pa_grades',
                             'pa_llm_calls', 'pa_webhook_sources']
    loop
        execute format('alter table public.%I enable row level security', t);
        execute format('revoke all on table public.%I from public, anon, authenticated', t);
        execute format('grant all on table public.%I to service_role', t);
    end loop;
    -- identity sequences of the pa_* tables only (never the schema's other sequences)
    foreach t in array array['pa_runs', 'pa_signals', 'pa_events', 'pa_llm_calls']
    loop
        seq := pg_get_serial_sequence(format('public.%I', t), 'id');
        if seq is not null then
            execute format('revoke all on sequence %s from public, anon, authenticated', seq);
            execute format('grant all on sequence %s to service_role', seq);
        end if;
    end loop;
end $$;
-- (no policies — service_role only)

-- ── RPC: LLM spend since a time (seeds the daily cost cap after a restart) ──
create or replace function public.pa_llm_spend_since(p_since timestamptz)
returns numeric
language sql
stable
security definer
set search_path = public
as $$
    select coalesce(sum(cost_usd), 0) from public.pa_llm_calls where ts >= p_since;
$$;
revoke all on function public.pa_llm_spend_since(timestamptz) from public, anon, authenticated;
grant execute on function public.pa_llm_spend_since(timestamptz) to service_role;

-- ── RPC: rolling retention (90 days by default) ────────────────────────────
create or replace function public.pa_roll_off(keep_days int default 90)
returns int
language plpgsql
security definer
set search_path = public
as $$
declare
    cutoff timestamptz := now() - make_interval(days => greatest(coalesce(keep_days, 90), 7));
    n int := 0;
    k int;
begin
    delete from public.pa_events    where received_at < cutoff;          get diagnostics k = row_count; n := n + k;
    delete from public.pa_signals   where ts < cutoff;                   get diagnostics k = row_count; n := n + k;
    delete from public.pa_runs      where started_at < cutoff;           get diagnostics k = row_count; n := n + k;
    delete from public.pa_llm_calls where ts < cutoff;                   get diagnostics k = row_count; n := n + k;
    delete from public.pa_grades    where graded_at < cutoff;            get diagnostics k = row_count; n := n + k;
    delete from public.pa_paper_trades
     where status = 'closed' and coalesce(closed_at, opened_at) < cutoff; get diagnostics k = row_count; n := n + k;
    return n;
end;
$$;
revoke all on function public.pa_roll_off(int) from public, anon, authenticated;
grant execute on function public.pa_roll_off(int) to service_role;

comment on table public.pa_events is
    'Path A webhook/news intake (spec §9). Idempotent on (source, event_id). Kept 90 days (pa_roll_off).';
comment on table public.pa_signals is
    'Path A decisions (quiet/watch/go). Trading calls: service_role only, admin-only API. Kept 90 days.';
comment on table public.pa_webhook_sources is
    'Path A webhook sources: on/off, credibility, rate limit. HMAC secrets are NOT stored here (backend config).';
comment on table public.pa_llm_calls is
    'Path A LLM/search cost ledger (spec §11). Kept 90 days.';
