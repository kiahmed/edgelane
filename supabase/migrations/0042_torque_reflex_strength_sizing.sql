-- Migration 0042 — Reflex strength sizing (docs/torque.md "Strength sizing and
-- nudge scaling", step 1). Per broker account; NULL = the global default
-- (app_config torque_reflex_qty_strong / torque_reflex_strong_min_conf, pushed
-- by make db-push; contracts for a normal entry default to REFLEX_SIGNAL_QUANTITY).
alter table public.torque_account_settings
    add column if not exists reflex_qty_normal integer
        check (reflex_qty_normal is null or reflex_qty_normal between 1 and 20),
    add column if not exists reflex_qty_strong integer
        check (reflex_qty_strong is null or reflex_qty_strong between 1 and 20),
    add column if not exists reflex_strong_min_conf numeric
        check (reflex_strong_min_conf is null or reflex_strong_min_conf between 0 and 1);

comment on column public.torque_account_settings.reflex_qty_normal is
    'Contracts for a normal Reflex entry (null = REFLEX_SIGNAL_QUANTITY).';
comment on column public.torque_account_settings.reflex_qty_strong is
    'Contracts for a qualifying strong Reflex entry (null = global torque_reflex_qty_strong, else = normal).';
comment on column public.torque_account_settings.reflex_strong_min_conf is
    'Strong needs level=strong, confidence >= this, brains_agree not false (null = global, 0.70).';
