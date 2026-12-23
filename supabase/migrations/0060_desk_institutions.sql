-- 0060_desk_institutions.sql
-- Market desk: three institutions that are not listed companies, so no watchlist
-- would ever bring them in, yet their announcements move listed stocks (owner,
-- 2026-12-22). Same rules as the 0057 desk seed: auto rows, each checked by an X
-- user lookup before it becomes a stream rule (x_verify.py); lower-case handles;
-- never overwrites a row the owner changed. Idempotent.
insert into public.pa_sources (ticker, platform, handle, label, origin, note)
values
    ('*', 'x', 'nsagov',      'National Security Agency', 'auto', 'desk seed'),
    ('*', 'x', 'openai',      'OpenAI',                   'auto', 'desk seed'),
    ('*', 'x', 'anthropicai', 'Anthropic',                'auto', 'desk seed')
on conflict (ticker, platform, handle) do nothing;
