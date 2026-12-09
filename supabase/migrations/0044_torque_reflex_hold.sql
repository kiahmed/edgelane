-- Migration 0044 — Reflex entry hold (facades-news-reactor proposal §D8): when a
-- signal arrives after most of the move and the price is slipping, rest one
-- cheaper limit for a bounded wait before entering as usual.
-- reflex_hold: on/off per ticker (null = the global app_config torque_reflex_hold,
--   REFLEX_HOLD, default off). reflex_hold_mult: N in "chase_bps >= N x threshold_bps"
--   (null = 5). reflex_hold_sec: the longest wait (null = 180).
alter table public.torque_tickers_setup
    add column if not exists reflex_hold boolean,
    add column if not exists reflex_hold_mult numeric
        check (reflex_hold_mult is null or reflex_hold_mult between 1 and 50),
    add column if not exists reflex_hold_sec integer
        check (reflex_hold_sec is null or reflex_hold_sec between 10 and 1800);
