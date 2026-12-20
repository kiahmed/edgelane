-- ============================================================================
-- Migration 0052 — Simmer live trading (docs/simmer_overnight_rq_impl_spec.md §10)
-- ----------------------------------------------------------------------------
-- 1. snaptrade_users: a user's SnapTrade user (id + secret) — the SAME SnapTrade user
--    Reflex created, so a broker linked in Reflex (E*TRADE) shows up here with no new
--    connection. The secret is encrypted at rest with the Vault key edgelane_broker_key
--    (the broker_configs pattern, 0004/0006): plaintext arrives in user_secret, the
--    trigger encrypts it into user_secret_enc and NULLs the plaintext. The backend reads
--    it only through the service_role RPC get_snaptrade_user(). No RLS policies: no
--    browser access at all. Simmer never deletes the SnapTrade user, removes a
--    connection or resets the secret (Reflex trades through the same user).
-- 2. simmer_live_accounts: the ONE account a user trades live through (or none), and
--    its connection test. Orders go out only after a green test.
-- 3. simmer_live_orders: every real order Simmer places — one row per mirrored paper
--    trade, kept (not rolled off with paper trades).
-- APPLY: `make db-push` (idempotent).
-- ============================================================================

create extension if not exists pgcrypto;

-- 1. SnapTrade users ----------------------------------------------------------
create table if not exists public.snaptrade_users (
    user_id          uuid        primary key references auth.users (id) on delete cascade,
    provider_user_id text        not null,
    user_secret      text,                 -- inbound plaintext only; always NULL at rest
    user_secret_enc  bytea,
    source           text        not null default 'reflex' check (source in ('reflex', 'simmer')),
    created_at       timestamptz not null default now(),
    updated_at       timestamptz not null default now()
);
alter table public.snaptrade_users enable row level security;
revoke all on public.snaptrade_users from anon, authenticated;

create or replace function public.snaptrade_users_encrypt()
returns trigger
language plpgsql
security definer
set search_path = public, vault, extensions
as $$
declare
  v_key text;
begin
  if NEW.user_secret is not null and length(trim(NEW.user_secret)) > 0 then
    select decrypted_secret into v_key from vault.decrypted_secrets where name = 'edgelane_broker_key';
    if v_key is null then raise exception 'edgelane_broker_key not found in Vault'; end if;
    NEW.user_secret_enc := pgp_sym_encrypt(NEW.user_secret, v_key);
  elsif TG_OP = 'UPDATE' then
    NEW.user_secret_enc := OLD.user_secret_enc;
  end if;
  NEW.user_secret := null;
  if NEW.user_secret_enc is null then raise exception 'snaptrade_users needs a user secret'; end if;
  NEW.updated_at := now();
  return NEW;
end;
$$;

drop trigger if exists snaptrade_users_encrypt on public.snaptrade_users;
create trigger snaptrade_users_encrypt
    before insert or update on public.snaptrade_users
    for each row execute function public.snaptrade_users_encrypt();

create or replace function public.get_snaptrade_user(p_user_id uuid)
returns table (provider_user_id text, user_secret text)
language plpgsql
security definer
set search_path = public, vault, extensions
as $$
declare
  v_key text;
begin
  select decrypted_secret into v_key from vault.decrypted_secrets where name = 'edgelane_broker_key';
  if v_key is null then raise exception 'edgelane_broker_key not found in Vault'; end if;
  return query
    select s.provider_user_id, pgp_sym_decrypt(s.user_secret_enc, v_key)
      from public.snaptrade_users s
     where s.user_id = p_user_id;
end;
$$;
revoke all on function public.get_snaptrade_user(uuid) from public, anon, authenticated;
grant execute on function public.get_snaptrade_user(uuid) to service_role;

-- 2. The live account a user trades through -----------------------------------
create table if not exists public.simmer_live_accounts (
    user_id              uuid        primary key references auth.users (id) on delete cascade,
    target               text        check (target in ('house', 'tradier', 'webull', 'snaptrade')),
    broker_config_id     uuid        references public.broker_configs (id) on delete set null,
    snaptrade_account_id text,
    label                text        not null default '',
    test_status          text        not null default 'untested'
                         check (test_status in ('untested', 'ok', 'waiting', 'failed')),
    test_detail          text        not null default '',
    tested_at            timestamptz,
    updated_at           timestamptz not null default now()
);
alter table public.simmer_live_accounts enable row level security;
revoke all on public.simmer_live_accounts from anon, authenticated;

-- 3. Real orders ---------------------------------------------------------------
create table if not exists public.simmer_live_orders (
    id                   uuid        primary key default gen_random_uuid(),
    user_id              uuid        not null references auth.users (id) on delete cascade,
    paper_trade_id       uuid        unique references public.simmer_paper_trades (id) on delete set null,
    session_date         date        not null,
    symbol               text        not null,
    structure            text        not null,
    expiration           date        not null,
    short_strike         numeric     not null,
    long_strike          numeric     not null,
    qty                  int         not null default 1 check (qty > 0),
    target               text        not null check (target in ('house', 'tradier', 'snaptrade')),
    broker_config_id     uuid,
    snaptrade_account_id text,
    label                text        not null default '',
    status               text        not null
                         check (status in ('opening', 'open', 'closing', 'closed', 'not_filled', 'failed')),
    open_order_id        text,
    open_limit           numeric,
    open_fill            numeric,
    open_sent_at         timestamptz,
    opened_at            timestamptz,
    close_order_id       text,
    close_limit          numeric,
    close_fill           numeric,
    close_sent_at        timestamptz,
    close_steps          int         not null default 0,   -- re-pricing steps of the exit
    send_failures        int         not null default 0,   -- exit sends the broker never took
    exit_started_at      timestamptz,
    alerted              boolean     not null default false, -- the operator was emailed (once)
    -- the send in flight: saved BEFORE the order goes out, cleared once the broker's
    -- answer (an order id, or a refusal) is saved. While set, nothing is re-sent: the
    -- order is looked up by this id (Tradier tag / SnapTrade client_order_id) first.
    send_id              text,
    send_kind            text        check (send_kind in ('open', 'close')),
    send_at              timestamptz,
    cancel_at            timestamptz,
    close_reason         text,
    closed_at            timestamptz,
    pnl                  numeric,
    error                text,
    created_at           timestamptz not null default now(),
    updated_at           timestamptz not null default now()
);
create index if not exists simmer_live_orders_active_idx
    on public.simmer_live_orders (status) where status in ('opening', 'open', 'closing');
create index if not exists simmer_live_orders_user_day_idx
    on public.simmer_live_orders (user_id, session_date);
alter table public.simmer_live_orders enable row level security;
revoke all on public.simmer_live_orders from anon, authenticated;

-- 4. Brokers added from Simmer never become Matrix/Torque's default --------------
-- get_broker_secret(uid) with no id falls back to the user's NEWEST row when none is
-- active; a key added in Simmer for live trading must not be picked up that way.
-- Identical to 0007 except the `simmer_only` filter on the default lookup: a Simmer-only
-- key is used as the default only if the user explicitly made it active in Matrix.
alter table public.broker_configs add column if not exists simmer_only boolean not null default false;

create or replace function public.get_broker_secret(p_user_id uuid, p_id uuid default null)
returns table (
  id                 uuid,
  broker             text,
  tradier_token      text,
  tradier_account_id text,
  tradier_env        text,
  webull_app_key     text,
  webull_app_secret  text,
  webull_region      text,
  webull_env         text,
  webull_account_id  text
)
language plpgsql
security definer
set search_path = public, vault, extensions
as $$
declare
  v_key text;
begin
  select decrypted_secret into v_key
    from vault.decrypted_secrets where name = 'edgelane_broker_key';
  return query
    select bc.id, bc.broker,
           pgp_sym_decrypt(bc.tradier_token_enc, v_key)     as tradier_token,
           bc.tradier_account_id, bc.tradier_env,
           pgp_sym_decrypt(bc.webull_app_key_enc, v_key)    as webull_app_key,
           pgp_sym_decrypt(bc.webull_app_secret_enc, v_key) as webull_app_secret,
           bc.webull_region, bc.webull_env, bc.webull_account_id
      from public.broker_configs bc
     where bc.user_id = p_user_id
       and (bc.tradier_token_enc is not null or bc.webull_app_key_enc is not null)
       and (p_id is null or bc.id = p_id)          -- specific row, else any
       -- the default never falls back to a Simmer-only key (one the user made active in Matrix still counts)
       and (p_id is not null or bc.is_active or not bc.simmer_only)
     order by bc.is_active desc, bc.updated_at desc -- active default wins, else newest
     limit 1;
end;
$$;

revoke all on function public.get_broker_secret(uuid, uuid) from public, anon, authenticated;
grant execute on function public.get_broker_secret(uuid, uuid) to service_role;

grant select, insert, update, delete on public.snaptrade_users, public.simmer_live_accounts,
    public.simmer_live_orders to service_role;


-- ── A broker removed elsewhere (e.g. Matrix's list) ─────────────────────────────────
-- A key carrying an open Simmer live position can't be deleted (Simmer needs it to close
-- that position); otherwise deleting it turns off any Simmer live pick on it.
create or replace function public.broker_configs_simmer_guard()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  if exists (select 1 from public.simmer_live_orders o
              where o.broker_config_id = OLD.id and o.status in ('opening', 'open', 'closing')) then
    raise exception 'This broker has an open Simmer live position. Close it in Simmer first.'
      using errcode = 'P0001';
  end if;
  update public.simmer_live_accounts
     set target = null, broker_config_id = null, label = '',
         test_status = 'untested', test_detail = 'The broker was removed.', updated_at = now()
   where broker_config_id = OLD.id;
  return OLD;
end;
$$;

drop trigger if exists broker_configs_simmer_guard on public.broker_configs;
create trigger broker_configs_simmer_guard
    before delete on public.broker_configs
    for each row execute function public.broker_configs_simmer_guard();
