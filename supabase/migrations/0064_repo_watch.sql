-- 0064_repo_watch.sql
-- The repo watch (docs/simmer_path_a_spec.md → "Future listeners" → FL-1; owner,
-- 2026-12-27): what a short list of GitHub organisations newly publish, read round
-- the clock and recorded with a verdict. Record only — no trade, no alert.
--
--   pa_sources        gains the platform 'github': an organisation, listed as a
--                     market-desk source (ticker '*'), so it is added, paused and
--                     removed on the Listeners page like any other source
--   pa_listen_items   gains the outcome 'noted': a repo item whose verdict names an
--                     asset — recorded, handed to nobody
--   pa_repo_seen      NEW: the watch's memory, one row per organisation — every
--                     repository name seen so far. "New" means first seen (a
--                     repository can be created in private and opened weeks later),
--                     so without this row everything would look new. Public names
--                     only; no user data.
--
-- The seed is the first watch list: major AI labs and the Bitcoin / Ethereum / Zcash
-- core organisations, each checked to exist on 2026-12-27. Auto rows: a row the owner
-- changed or removed is never overwritten (on conflict do nothing).
--
-- APPLY: make db-push   (idempotent; safe to re-run).
-- ============================================================================

-- ── pa_sources.platform: + 'github' ─────────────────────────────────────────
-- The check was created inline (0057), so it is found by what it checks, not by a
-- name assumed here.
do $$
declare c record;
begin
    for c in select conname from pg_constraint
             where conrelid = 'public.pa_sources'::regclass and contype = 'c'
               and pg_get_constraintdef(oid) ilike '%platform%'
    loop
        execute format('alter table public.pa_sources drop constraint %I', c.conname);
    end loop;
end $$;
alter table public.pa_sources add constraint pa_sources_platform_check
    check (platform in ('x', 'benzinga', 'edgar', 'wire', 'ir', 'rss', 'stocktwits', 'web',
                        'github'));

-- ── pa_listen_items.outcome: + 'noted' ──────────────────────────────────────
do $$
declare c record;
begin
    for c in select conname from pg_constraint
             where conrelid = 'public.pa_listen_items'::regclass and contype = 'c'
               and pg_get_constraintdef(oid) ilike '%outcome%'
    loop
        execute format('alter table public.pa_listen_items drop constraint %I', c.conname);
    end loop;
end $$;
alter table public.pa_listen_items add constraint pa_listen_items_outcome_check
    check (outcome in ('pending', 'dropped', 'repeat', 'weak', 'unconfirmed',
                       'would_trade', 'routed', 'noted', 'error'));

-- ── pa_repo_seen ────────────────────────────────────────────────────────────
create table if not exists public.pa_repo_seen (
    org         text        primary key check (org = lower(org)),
    owner_id    bigint,                               -- GitHub's id of the organisation, pinned
                                                      -- at first sight: a look-alike or a
                                                      -- re-registered name is never read
    repos       jsonb       not null default '[]'::jsonb,   -- every repository name seen
    created_at  timestamptz not null default now(),   -- when the organisation was first checked
    updated_at  timestamptz not null default now()
);
drop trigger if exists pa_repo_seen_set_updated_at on public.pa_repo_seen;
create trigger pa_repo_seen_set_updated_at
    before update on public.pa_repo_seen
    for each row execute function public.set_updated_at();

alter table public.pa_repo_seen enable row level security;
revoke all on table public.pa_repo_seen from public, anon, authenticated;
grant all on table public.pa_repo_seen to service_role;

-- ── the first watch list ────────────────────────────────────────────────────
insert into public.pa_sources (ticker, platform, handle, label, origin, note)
values
    ('*', 'github', 'anthropics',      'Anthropic',         'auto', 'repo watch seed'),
    ('*', 'github', 'openai',          'OpenAI',            'auto', 'repo watch seed'),
    ('*', 'github', 'google-deepmind', 'Google DeepMind',   'auto', 'repo watch seed'),
    ('*', 'github', 'google-gemini',   'Google Gemini',     'auto', 'repo watch seed'),
    ('*', 'github', 'meta-llama',      'Meta Llama',        'auto', 'repo watch seed'),
    ('*', 'github', 'deepseek-ai',     'DeepSeek',          'auto', 'repo watch seed'),
    ('*', 'github', 'xai-org',         'xAI',               'auto', 'repo watch seed'),
    ('*', 'github', 'mistralai',       'Mistral AI',        'auto', 'repo watch seed'),
    ('*', 'github', 'bitcoin',         'Bitcoin',           'auto', 'repo watch seed'),
    ('*', 'github', 'ethereum',        'Ethereum',          'auto', 'repo watch seed'),
    ('*', 'github', 'zcash',           'Zcash',             'auto', 'repo watch seed')
on conflict (ticker, platform, handle) do nothing;

notify pgrst, 'reload schema';
