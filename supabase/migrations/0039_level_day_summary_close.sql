-- ============================================================================
-- 0039 — lvl_day_summary: how the day was watched + the closing premium read
--
-- The level engine now deletes its raw per-day rows itself (retention.py), so
-- the one row per day it keeps carries what tomorrow / the 4:15 email need:
--   coverage  {polls, first_ts, last_ts, max_gap_min} — replaces the email's
--             read of the legacy bias_decisions table (not written in levels mode)
--   premium   the per-strike tracker at the close: per-level pull / fade, put
--             skew + drift, ATM IV, net signed call / put volume
-- Same columns on the replay table. Idempotent; table grants already cover them.
-- ============================================================================

alter table public.lvl_day_summary add column if not exists coverage jsonb;
alter table public.lvl_day_summary add column if not exists premium  jsonb;
alter table lvl_replay.day_summary add column if not exists coverage jsonb;
alter table lvl_replay.day_summary add column if not exists premium  jsonb;
