-- ============================================================================
-- Migration 0054 — Simmer: single-runner lease
-- ----------------------------------------------------------------------------
-- Only one backend process may run Simmer's loops per environment — the
-- regular sweep, Path B's overnight loop and live trading (real orders). A
-- second process (a second container, a manual `docker compose up`, a local
-- `make run` against the production config) finds the lease held and stands
-- by, so two processes can never send the same live exit twice. A lease that
-- isn't renewed expires (a crashed holder) and the next process takes over.
-- Same shape as torque_guardian_lease (0025), but take-or-renew is ONE atomic
-- statement judged by the DATABASE clock (simmer_take_lease below), so a host
-- with a wrong clock can never steal a live lease.
-- One row, name "simmer", for EVERY environment: DEVMODE shares this Supabase
-- project and live trading acts on the same rows, so sandbox must stand by too.
-- ("simmer:probe" is the deploy-time check.) A clean shutdown deletes its row.
--
-- Backend-only (service_role); RLS on with zero policies.
-- APPLY: make db-setup   (idempotent)
-- ============================================================================

create table if not exists public.simmer_runner_lease (
    name        text        primary key,
    holder      text        not null,
    expires_at  timestamptz not null,
    updated_at  timestamptz not null default now()
);

comment on table public.simmer_runner_lease is
    'Simmer single-runner lease, one row per environment. Only the holder runs Simmer''s loops; expired leases are taken over.';

drop trigger if exists simmer_runner_lease_set_updated_at on public.simmer_runner_lease;
create trigger simmer_runner_lease_set_updated_at
    before update on public.simmer_runner_lease
    for each row execute function public.set_updated_at();

alter table public.simmer_runner_lease enable row level security;
-- Backend-only: no table privileges for the browser roles at all.
revoke all on table public.simmer_runner_lease from anon, authenticated;

-- Take or renew `p_name` for `p_holder` for `p_ttl_sec` seconds. True only if
-- p_holder now holds it: a new row, its own row, or an expired one. Expiry is
-- judged by now() here, never by the caller's clock.
create or replace function public.simmer_take_lease(p_name text, p_holder text, p_ttl_sec double precision)
returns boolean
language sql
security definer
set search_path = public
as $$
    with t as (
        insert into public.simmer_runner_lease as l (name, holder, expires_at)
        values (p_name, p_holder, now() + make_interval(secs => p_ttl_sec))
        on conflict (name) do update
            set holder = excluded.holder, expires_at = excluded.expires_at
            where l.holder = excluded.holder or l.expires_at < now()
        returning 1
    )
    select exists (select 1 from t);
$$;

revoke all on function public.simmer_take_lease(text, text, double precision) from public, anon, authenticated;
grant execute on function public.simmer_take_lease(text, text, double precision) to service_role;
