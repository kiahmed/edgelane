-- Migration 0043 — per-account Reflex stop-loss / take-profit, all tickers.
-- NULL = the ticker's torque_tickers_setup stop_loss_default / close_target_default
-- (then the code defaults). Regular session only: the extended session keeps the
-- extended exits (ticker ext_* → global TORQUE_EXT_* → ticker defaults).
alter table public.torque_account_settings
    add column if not exists reflex_stop_loss_pct numeric
        check (reflex_stop_loss_pct is null or reflex_stop_loss_pct between 1 and 99),
    add column if not exists reflex_close_target_pct numeric
        check (reflex_close_target_pct is null or reflex_close_target_pct between 1 and 500);

comment on column public.torque_account_settings.reflex_stop_loss_pct is
    'Reflex stop-loss % for this account on every ticker, regular session (null = ticker default).';
comment on column public.torque_account_settings.reflex_close_target_pct is
    'Reflex take-profit % for this account on every ticker, regular session (null = ticker default).';
