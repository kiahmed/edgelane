-- ============================================================================
-- Migration 0041 — per-account Reflex execution on/off.
--
-- torque_account_settings.reflex_enabled: false = Reflex (news-reactor) entry
-- signals are not executed on this broker account. Set from the Torque page's
-- header switch (synced across the user's devices by polling); cancels of
-- orders Reflex already placed still go through. Default true, so nothing
-- changes until someone turns it off. The global ACCEPT_NEWS_REACTOR_SIGNALS
-- still wins.
--
-- APPLY: make db-push   (idempotent)
-- ============================================================================

alter table public.torque_account_settings
    add column if not exists reflex_enabled boolean not null default true;

comment on column public.torque_account_settings.reflex_enabled is
    'false = Reflex entry signals are not executed on this broker account (Torque page switch). Cancels still go through.';
