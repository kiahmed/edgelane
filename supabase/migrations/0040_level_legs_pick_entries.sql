-- ============================================================================
-- 0040 — level legs: one graded entry per engine pick (§12, revised 2026-12-07)
--
-- Every pick_id the level engine shows is one lvl_legs row, tracked to the
-- close on price alone. Its win / loss counts only if the pick was shown long
-- enough (MIN_PICK_SHOWN_MIN) or hit its target while shown; otherwise — and
-- for a pick already at its target when first shown — result 'void' with the
-- reason in ungraded_reason (kept, never counted).
--   shown_min        cumulative minutes the pick was the shown pick
--   last_shown_at    last tick it was shown (a restart resumes the clock)
--   ungraded_reason  why a 'void' entry is not graded (short | at_target |
--                    outside_zone | no_levels)
-- result CHECK gains 'void'. Same on the replay table. Idempotent (db_push
-- re-runs every migration). APPLY BEFORE deploying the engine that writes them.
-- ============================================================================

alter table public.lvl_legs add column if not exists shown_min numeric;
alter table public.lvl_legs add column if not exists last_shown_at timestamptz;
alter table public.lvl_legs add column if not exists ungraded_reason text;
alter table lvl_replay.legs add column if not exists shown_min numeric;
alter table lvl_replay.legs add column if not exists last_shown_at timestamptz;
alter table lvl_replay.legs add column if not exists ungraded_reason text;

do $$
declare
    r record;
begin
    for r in
        select conrelid::regclass as tbl, conname
          from pg_constraint
         where contype = 'c'
           and conrelid in ('public.lvl_legs'::regclass, 'lvl_replay.legs'::regclass)
           and pg_get_constraintdef(oid) ~* '\mresult\M'
    loop
        execute format('alter table %s drop constraint %I', r.tbl, r.conname);
    end loop;
end $$;

alter table public.lvl_legs add constraint lvl_legs_result_check
  check (result in ('win', 'loss', 'void', 'flipped', 'unresolved'));

alter table lvl_replay.legs add constraint legs_result_check
  check (result in ('win', 'loss', 'void', 'flipped', 'unresolved'));
