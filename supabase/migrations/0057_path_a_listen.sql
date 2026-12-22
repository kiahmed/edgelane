-- ============================================================================
-- Migration 0057 — Simmer Path A2 listeners (Stage 1, listen only)
-- ----------------------------------------------------------------------------
-- docs/simmer_path_a_spec.md §18. News-first listeners: a per-ticker source
-- registry and a log of every item heard, with its path through the flow.
--
--   pa_sources        per-ticker sources (X handle, wire, EDGAR, Benzinga, IR page…),
--                     auto-filled by the LLM source map or added by hand (manual wins)
--   pa_x_usage        X pay-per-use units per ET day (the daily cap survives restarts)
--   pa_listen_items   every item a listener heard for a ticker: heard/published times,
--                     the step trace (filter → judge → verdict → stock → options →
--                     would-trade), the outcome, and the grading follow-ups
--
-- Stage 1 never trades: these tables are research/grading only.
--
-- Security: backend-only (service_role), same as 0055: RLS on with zero policies,
-- every privilege revoked from anon/authenticated/PUBLIC.
--
-- Retention: pa_listen_items rolls off with the other pa_* history in
-- pa_roll_off (90 days default). pa_sources is configuration and is kept.
--
-- APPLY: make db-push   (idempotent; safe to re-run).
-- ============================================================================

-- ── pa_sources ──────────────────────────────────────────────────────────────
create table if not exists public.pa_sources (
    id          bigint      generated always as identity primary key,
    ticker      text        not null check (ticker = upper(ticker)),
    platform    text        not null check (platform in
                    ('x', 'benzinga', 'edgar', 'wire', 'ir', 'rss', 'stocktwits', 'web')),
    handle      text        not null check (length(handle) between 1 and 300),
    label       text,                                   -- "CEO", "company", "IR page" …
    origin      text        not null default 'auto' check (origin in ('auto', 'manual')),
    weight      numeric     not null default 1.0 check (weight >= 0 and weight <= 5),
    enabled     boolean     not null default true,
    note        text,
    hits        int         not null default 0,
    last_hit_at timestamptz,
    built_at    timestamptz,                            -- when the source map last confirmed it
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now(),
    unique (ticker, platform, handle)
);
create index if not exists pa_sources_platform_idx on public.pa_sources (platform, enabled);
drop trigger if exists pa_sources_set_updated_at on public.pa_sources;
create trigger pa_sources_set_updated_at
    before update on public.pa_sources
    for each row execute function public.set_updated_at();

-- ── pa_listen_items ─────────────────────────────────────────────────────────
create table if not exists public.pa_listen_items (
    id            uuid        primary key,
    ticker        text        not null check (ticker = upper(ticker)),
    day           date        not null,                 -- ET trading day the item belongs to
    platform      text        not null,
    item_key      text        not null,                 -- platform-unique id of the item
    author        text,                                 -- X handle, wire, form type …
    headline      text        not null,
    url           text,
    published_at  timestamptz,
    heard_at      timestamptz not null,
    outcome       text        not null default 'pending' check (outcome in
                    ('pending', 'dropped', 'repeat', 'weak', 'unconfirmed',
                     'would_trade', 'routed', 'error')),
    direction     text        check (direction in ('up', 'down', 'none')),
    steps         jsonb       not null default '[]'::jsonb,
    verdict       jsonb,                                -- the LLM's structured read
    grading       jsonb,                                -- price at +1/+3/+5/+10/+15/+20 min, first move
    cost_usd      numeric     not null default 0,
    created_at    timestamptz not null default now(),
    updated_at    timestamptz not null default now(),
    unique (ticker, platform, item_key)
);
create index if not exists pa_listen_items_ticker_day_idx on public.pa_listen_items (ticker, day, heard_at desc);
create index if not exists pa_listen_items_heard_idx      on public.pa_listen_items (heard_at);
drop trigger if exists pa_listen_items_set_updated_at on public.pa_listen_items;
create trigger pa_listen_items_set_updated_at
    before update on public.pa_listen_items
    for each row execute function public.set_updated_at();

-- ── pa_x_usage ──────────────────────────────────────────────────────────────
-- X pay-per-use units per ET day (posts delivered, user lookups), so the daily
-- cap (x_daily_post_cap) survives a restart. Upserted every ~50 posts and at stop.
create table if not exists public.pa_x_usage (
    day         date        primary key,                -- ET day
    posts       int         not null default 0 check (posts >= 0),
    lookups     int         not null default 0 check (lookups >= 0),
    updated_at  timestamptz not null default now()
);

-- ── Lock down: RLS on, zero policies, service_role only ─────────────────────
do $$
declare
    t   text;
    seq text;
begin
    foreach t in array array['pa_sources', 'pa_listen_items', 'pa_x_usage']
    loop
        execute format('alter table public.%I enable row level security', t);
        execute format('revoke all on table public.%I from public, anon, authenticated', t);
        execute format('grant all on table public.%I to service_role', t);
    end loop;
    seq := pg_get_serial_sequence('public.pa_sources', 'id');
    if seq is not null then
        execute format('revoke all on sequence %s from public, anon, authenticated', seq);
        execute format('grant all on sequence %s to service_role', seq);
    end if;
end $$;
-- (no policies — service_role only)

-- ── RPC: rolling retention now also covers pa_listen_items ──────────────────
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
    delete from public.pa_events       where received_at < cutoff;       get diagnostics k = row_count; n := n + k;
    delete from public.pa_signals      where ts < cutoff;                get diagnostics k = row_count; n := n + k;
    delete from public.pa_runs         where started_at < cutoff;        get diagnostics k = row_count; n := n + k;
    delete from public.pa_llm_calls    where ts < cutoff;                get diagnostics k = row_count; n := n + k;
    delete from public.pa_grades       where graded_at < cutoff;         get diagnostics k = row_count; n := n + k;
    delete from public.pa_listen_items where heard_at < cutoff;          get diagnostics k = row_count; n := n + k;
    delete from public.pa_paper_trades
     where status = 'closed' and coalesce(closed_at, opened_at) < cutoff; get diagnostics k = row_count; n := n + k;
    return n;
end;
$$;
revoke all on function public.pa_roll_off(int) from public, anon, authenticated;
grant execute on function public.pa_roll_off(int) to service_role;

-- ── RPC: listen LLM spend since a time (seeds the listen cost cap on start) ─
-- Same shape as 0055's pa_llm_spend_since, filtered to one stage pattern
-- (the listeners pass 'listen\_%'), so Path A1's spend never eats A2's cap.
create or replace function public.pa_llm_spend_since_stage(p_since timestamptz,
                                                           p_stage_like text)
returns numeric
language sql
stable
security definer
set search_path = public
as $$
    select coalesce(sum(cost_usd), 0) from public.pa_llm_calls
    where ts >= p_since and stage like p_stage_like;
$$;
revoke all on function public.pa_llm_spend_since_stage(timestamptz, text)
    from public, anon, authenticated;
grant execute on function public.pa_llm_spend_since_stage(timestamptz, text) to service_role;

-- Path A1's cap seed: every stage EXCEPT the listeners' (so A2's spend never eats
-- A1's cap either). A null stage counts toward A1.
create or replace function public.pa_llm_spend_since_excluding(p_since timestamptz,
                                                               p_stage_like text)
returns numeric
language sql
stable
security definer
set search_path = public
as $$
    select coalesce(sum(cost_usd), 0) from public.pa_llm_calls
    where ts >= p_since and (stage is null or stage not like p_stage_like);
$$;
revoke all on function public.pa_llm_spend_since_excluding(timestamptz, text)
    from public, anon, authenticated;
grant execute on function public.pa_llm_spend_since_excluding(timestamptz, text)
    to service_role;

-- ── Market desk: global X accounts (ticker '*', spec §18.11) ────────────────
-- Accounts whose posts can move a stock or the market whether or not anyone
-- watches the ticker. Their posts go to the market desk, which works out which
-- tickers they touch. Auto rows: each is checked by an X user lookup before it
-- becomes a stream rule (x_verify.py). Lower-case handles. Never overwrites a
-- row the owner changed.
insert into public.pa_sources (ticker, platform, handle, label, origin, note)
values
    ('*', 'x', 'elonmusk',        'CEO Tesla / SpaceX / xAI',   'auto', 'desk seed'),
    ('*', 'x', 'realdonaldtrump', 'US President',               'auto', 'desk seed'),
    ('*', 'x', 'potus',           'US President (office)',      'auto', 'desk seed'),
    ('*', 'x', 'whitehouse',      'White House',                'auto', 'desk seed'),
    ('*', 'x', 'federalreserve',  'Federal Reserve',            'auto', 'desk seed'),
    ('*', 'x', 'ustreasury',      'US Treasury',                'auto', 'desk seed'),
    ('*', 'x', 'secgov',          'SEC',                        'auto', 'desk seed'),
    ('*', 'x', 'ftc',             'FTC',                        'auto', 'desk seed'),
    ('*', 'x', 'commercegov',     'Commerce Department',        'auto', 'desk seed'),
    ('*', 'x', 'ustraderep',      'US Trade Representative',    'auto', 'desk seed'),
    ('*', 'x', 'nicktimiraos',    'WSJ Fed reporter',           'auto', 'desk seed'),
    ('*', 'x', 'deitaone',        'market headlines (Walter Bloomberg)', 'auto', 'desk seed')
on conflict (ticker, platform, handle) do nothing;

-- ── Settings row: listeners off until the owner's go ────────────────────────
insert into public.simmer_engine_settings (section, settings)
values ('path_a_listen', '{"enabled": false}'::jsonb)
on conflict (section) do nothing;

comment on table public.pa_sources is
    'Path A2 per-ticker news sources (spec §18.3). Auto (LLM source map) or manual; manual wins. Kept.';
comment on table public.pa_listen_items is
    'Path A2 Stage 1: every item heard, its flow trace and grading (spec §18.5, §18.8). Kept 90 days.';
