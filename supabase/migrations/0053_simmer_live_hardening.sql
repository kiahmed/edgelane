-- 0053 — Simmer live trading: security review follow-ups (2026-12-20).
--
-- The two trigger functions from 0052 kept Postgres's default PUBLIC EXECUTE. Trigger
-- functions can't be called through PostgREST, so this isn't reachable — revoked anyway,
-- in line with get_snaptrade_user (service_role only).
--
-- Note (by design): broker_configs_simmer_guard also stops a user's account deletion
-- (auth.users → broker_configs cascade) while that user has an open Simmer live position
-- on one of their keys. Close the position first.

revoke all on function public.snaptrade_users_encrypt() from public, anon, authenticated;
revoke all on function public.broker_configs_simmer_guard() from public, anon, authenticated;
