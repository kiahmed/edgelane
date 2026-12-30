-- 0069_paper_origin_move.sql
-- A third origin for a paper trade (docs/simmer_path_a_spec.md §18.35, part b; owner,
-- 2026-12-29: paper only): 'move' — a move the stock and the options both confirmed,
-- with no strong news behind it, booked once that test rule has passed its bar.
--
--   simmer_paper_trades.origin   the check gains 'move'. The same list is in 0056
--                                (changed there too): db_push re-runs every file in
--                                order, and 0056 drops and re-adds this check — with a
--                                'move' row in the table the old list would fail there
--                                and nothing after it would run. Same list in both, so
--                                the order of the two files does not matter.
--
--   simmer_live_orders.origin    NEW check: 'rq' or 'watchlist' only. A second lock,
--                                in the database: the engine writes the order's row
--                                BEFORE it sends anything to a broker and sends nothing
--                                when that write is refused — so even an engine image
--                                from before the list in simmer_live._copies cannot
--                                turn a 'move' paper trade into a broker order.
--
-- PAPER ONLY. Nothing here reaches a broker: the live copy (simmer_live._copies) takes
-- 'rq' and 'watchlist' and no other origin, and the table of live orders now refuses
-- any other.
--
-- Nothing books a 'move' trade yet (part c). APPLY: make db-push (idempotent).
-- ============================================================================

alter table public.simmer_paper_trades drop constraint if exists simmer_paper_trades_origin_check;
alter table public.simmer_paper_trades add constraint simmer_paper_trades_origin_check
    check (origin in ('rq', 'watchlist', 'move'));

comment on column public.simmer_paper_trades.origin is
    'Where the trade came from: rq (Path B overnight movers), watchlist (Path A2), move (a confirmed move, paper only). The balance takes every origin.';

alter table public.simmer_live_orders drop constraint if exists simmer_live_orders_origin_check;
alter table public.simmer_live_orders add constraint simmer_live_orders_origin_check
    check (origin in ('rq', 'watchlist'));
