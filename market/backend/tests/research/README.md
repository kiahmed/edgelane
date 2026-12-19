# Research scripts (not tests)

One-off analyses kept for re-running. Not collected by pytest (no `test_` prefix), read-only
(Supabase reads + Tradier), prices cached in `.cache/` (gitignored). Run from `market/backend`:

| Script | Question | Spec |
|---|---|---|
| `breadth_filter.py` | Does Nasdaq-100 breadth (RQ's share of members up) help as a direction filter for RQ movers, vs QQQ's price and no filter? Entry from 9:30 / 10:00 / 10:30; 3- vs 5-min samples. | `docs/simmer_overnight_rq_impl_spec.md` §9 |
| `bias_replay.py` | Friday 2026-12-18's Path B trades replayed under market-bias rules and flaky bias sequences. | same |

```bash
.venv/bin/python -m tests.research.breadth_filter
.venv/bin/python -m tests.research.bias_replay
```
