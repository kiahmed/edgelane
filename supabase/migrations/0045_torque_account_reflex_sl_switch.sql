-- Migration 0045 — per-account Reflex stop-loss on/off (the Torque page's
-- REFLEX SL switch, synced across devices like REFLEX EXEC).
-- false = Reflex orders on this account carry NO stop: new entries are placed
--   as entry + take-profit only (OTO), and the stop guardian doesn't stop out
--   this account's Reflex positions (regular or extended session).
-- true (default) = as before: reflex_stop_loss_pct → the ticker's stop → 30%.
-- The stop % values are kept untouched while off and apply again when on.
alter table public.torque_account_settings
    add column if not exists reflex_sl_enabled boolean not null default true;
comment on column public.torque_account_settings.reflex_sl_enabled is
    'false = no stop-loss on this account''s Reflex orders (no broker stop leg, guardian skips them); true = normal.';
