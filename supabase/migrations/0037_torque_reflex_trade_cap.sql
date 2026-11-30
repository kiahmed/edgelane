-- ============================================================================
-- Migration 0037 — max $ per Reflex trade, per Torque broker account.
--
-- A Reflex (news-reactor) entry is refused when its cost (limit × 100 ×
-- quantity) is over the cap. Cap per account: torque_account_settings
-- .reflex_max_trade_usd; null / no row = the global app_config
-- torque_reflex_max_trade_usd (TORQUE_REFLEX_MAX_TRADE_USD, pushed by
-- make db-push; default 500). Page orders are not affected.
--
-- account_key is the same key torque_sl_settings uses (e.g. live:<account>).
-- Backend-only (service_role); RLS on with no policies.
--
-- APPLY: make db-push   (idempotent)
-- ============================================================================

create table if not exists public.torque_account_settings (
    account_key           text        primary key,
    reflex_max_trade_usd  numeric     check (reflex_max_trade_usd is null or reflex_max_trade_usd > 0),
    updated_by            text,
    updated_at            timestamptz not null default now()
);

comment on table public.torque_account_settings is
    'Per-broker-account Torque settings. reflex_max_trade_usd: max cost of one Reflex entry (null = global app_config torque_reflex_max_trade_usd).';

alter table public.torque_account_settings enable row level security;
