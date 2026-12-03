-- ============================================================================
-- 0038 — matrix_daily_email_log moves from the backend's DuckDB to Postgres
--
-- The 4:15 PM Matrix daily summary is sent once per session. Its "already sent"
-- record lived in each backend container's own DuckDB, so two backend
-- replicas would each send it. Now every replica claims the day here with an
-- insert-if-absent on session_date; only the replica whose insert created the
-- row sends (app/matrix_daily_summary.py).
--
-- service_role only: RLS on, no policies. Idempotent.
-- ============================================================================

create table if not exists public.matrix_daily_email_log (
  session_date  date primary key,
  status        text not null check (status in ('claimed', 'sent', 'skipped')),
  recipients    integer not null default 0,
  detail        text,
  handled_at    timestamptz not null default now()
);

alter table public.matrix_daily_email_log enable row level security;
revoke all on public.matrix_daily_email_log from public, anon, authenticated;
