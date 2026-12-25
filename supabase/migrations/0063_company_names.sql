-- 0063_company_names.sql
-- The company name of each ticker the news listeners have watched (owner, 2026-12-25).
-- The listeners need a name ("Moderna") to match press releases and to check that an X
-- account belongs to the company; the watch list keeps only the symbol. The name comes
-- from one market-data quote read, made once per ticker the first time it is watched
-- inside trading hours, and kept here — so nothing reads it again each day or at each
-- engine start. Written and read by app/path_a/listen/names.py through the listeners'
-- store. To make the engine read a name again (a company was renamed, or a symbol now
-- belongs to another company): delete its row AND restart the engine — a running engine
-- keeps the name in memory.
-- Market data only — no user data. Additive and idempotent.
create table if not exists public.pa_company_names (
    ticker      text        primary key check (ticker = upper(ticker)),
    description text        not null,
    updated_at  timestamptz not null default now()
);
drop trigger if exists pa_company_names_set_updated_at on public.pa_company_names;
create trigger pa_company_names_set_updated_at
    before update on public.pa_company_names
    for each row execute function public.set_updated_at();

-- Lock down: RLS on, zero policies, service_role only.
alter table public.pa_company_names enable row level security;
revoke all on table public.pa_company_names from public, anon, authenticated;
grant all on table public.pa_company_names to service_role;

notify pgrst, 'reload schema';
