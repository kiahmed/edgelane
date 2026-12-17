-- Simmer alerts keep their history. Every alert has its own id; when the engine's call
-- changes, the new alert records WHICH alert it took over from and the old one is marked
-- replaced, not deleted. The feed shows only alerts that have not been replaced. (The 07:00
-- reset still deletes the previous day's overnight alerts.)
--
-- `replaces` is unique: one alert can be replaced exactly once, so a retry after a
-- half-failed write can never place the same replacement twice.
alter table public.simmer_alerts
    add column if not exists replaces    uuid references public.simmer_alerts (id) on delete set null,
    add column if not exists replaced_at timestamptz;

create unique index if not exists simmer_alerts_replaces_uidx
    on public.simmer_alerts (replaces);

create index if not exists simmer_alerts_current_idx
    on public.simmer_alerts (user_id, created_at desc) where replaced_at is null;

comment on column public.simmer_alerts.replaces is
    'id of the alert this one took over from (null = first alert of its line).';
comment on column public.simmer_alerts.replaced_at is
    'When a newer alert took this one''s place. null = current.';

notify pgrst, 'reload schema';
