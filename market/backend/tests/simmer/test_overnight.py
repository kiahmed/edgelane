"""Overnight movers: RelativeQs client parsing, the 2%/eligibility filter, the
frozen-baseline capture, and the 09:25 import orchestration (mocked Supabase +
a fake provider) — docs/simmer_path_b_spec.md §C."""
from __future__ import annotations

import pytest

from datetime import date, timedelta

from app import simmer_overnight as ov
from app import simmer_relativeqs as rq
from app import supabase_admin


def _future_expiries(n: int = 2) -> list[str]:
    """The next `n` Fridays STRICTLY AFTER today's session, so the fake provider's
    expiries — and the expected RQ pin (`_next_expiry` takes the nearest future one) —
    track the clock and never rot the way a hardcoded date does."""
    d = date.fromisoformat(ov.session_date())
    cur = d + timedelta(days=((4 - d.weekday()) % 7) or 7)   # next Friday, strictly after
    out = []
    for _ in range(n):
        out.append(cur.isoformat())
        cur += timedelta(days=7)
    return out


_PIN = _future_expiries(1)[0]        # the expiry run_import will pin (nearest future Friday)


# ── RelativeQs client parse ─────────────────────────────────────────────────
_BOARD = {
    "status": "ok",
    "movers": [
        {"symbol": "nvda", "gap": -0.063, "dir": "down", "crowd": "sector_wide", "sector": "semis"},
        {"symbol": "AMD", "gap": 0.041, "dir": "up", "crowd": "lone"},
        {"symbol": "MSFT", "gap": 0.012, "dir": "up", "crowd": "mixed"},      # < 2%
        {"symbol": "SPX", "gap": -0.05, "dir": "down"},                        # blocked
        {"gap": -0.1},                                                          # no symbol → dropped
    ],
}


def test_normalize_movers_parses_and_uppercases():
    out = rq.normalize_movers(_BOARD)
    syms = [m["symbol"] for m in out]
    assert syms == ["NVDA", "AMD", "MSFT", "SPX"]            # the no-symbol row dropped
    nvda = out[0]
    assert nvda["gap"] == -0.063 and nvda["dir"] == "down" and nvda["crowd"] == "sector_wide"


def test_normalize_movers_tolerates_junk():
    assert rq.normalize_movers(None) == []
    assert rq.normalize_movers({"movers": "nope"}) == []
    assert rq.normalize_movers({"movers": [{"symbol": "X", "gap": "bad"}]}) == []


# ── 2% + eligibility filter (uses the seeded ticker setup) ──────────────────
def test_eligible_movers_drops_small_and_ineligible():
    out = ov.eligible_movers(rq.normalize_movers(_BOARD))
    syms = [m["symbol"] for m in out]
    assert "NVDA" in syms and "AMD" in syms      # ≥2% and tradeable
    assert "MSFT" not in syms                     # moved < 2%
    assert "SPX" not in syms                      # blocked index


def test_eligible_movers_imports_movers_dropping_only_blocked_and_small():
    """Import whatever RelativeQs surfaces (we trust it as the universe) — incl.
    names Simmer has no per-ticker row for (they use the base rule). Only drop
    blocked index products and sub-2% moves. The junk/injection defense lives in
    normalize_movers (see below), not here."""
    movers = [
        {"symbol": "SPX", "gap": -0.05, "dir": "down"},       # blocked index → drop
        {"symbol": "MU", "gap": -0.01, "dir": "down"},        # < 2% → drop
        {"symbol": "ADBE", "gap": -0.09, "dir": "down"},      # not configured → imported (base rule)
        {"symbol": "NVDA", "gap": -0.06, "dir": "down"},      # configured → imported
    ]
    assert [m["symbol"] for m in ov.eligible_movers(movers)] == ["ADBE", "NVDA"]


def test_normalize_movers_enforces_symbol_format_finite_and_cap():
    board = {"movers": [
        {"symbol": "<b>x</b>", "gap": -0.1},     # junk/HTML → dropped by regex
        {"symbol": "TOOLONGSYM", "gap": -0.1},    # >6 chars → dropped
        {"symbol": "nan", "gap": float("inf")},   # non-finite gap → dropped
        {"symbol": "NVDA", "gap": -0.06},         # ok
    ]}
    out = rq.normalize_movers(board)
    assert [m["symbol"] for m in out] == ["NVDA"]
    # cap at _MAX_MOVERS
    big = {"movers": [{"symbol": "AAAA", "gap": -0.05} for _ in range(rq._MAX_MOVERS + 50)]}
    assert len(rq.normalize_movers(big)) == rq._MAX_MOVERS


# ── Fake provider for baseline/live ─────────────────────────────────────────
class _FakeProvider:
    def __init__(self, spot=100.0):
        self._spot = spot

    async def chain(self, symbol, expiration):
        rows = []
        for k in (90.0, 92.0, 94.0, 96.0, 98.0):
            rows.append({"side": "put", "strike": k, "bid": 1.0, "ask": 1.2, "volume": 50})
        for k in (102.0, 104.0, 106.0, 108.0):
            rows.append({"side": "call", "strike": k, "bid": 0.8, "ask": 1.0, "volume": 60})
        return rows

    async def quote(self, symbol):
        return {"last": self._spot}

    async def live_chain(self, symbol, expiration):
        return await self.chain(symbol, expiration)

    async def live_quote(self, symbol):
        return await self.quote(symbol)

    async def expirations(self, symbol):
        return _future_expiries(2)       # clock-relative, so _next_expiry's pin is stable


class _NoOptions(_FakeProvider):
    """Reading any option chain fails the test."""
    async def chain(self, symbol, expiration):
        raise AssertionError("an option chain was read before the open")


async def test_capture_baseline_freezes_strikes_and_premiums():
    snap = await ov.capture_baseline(_FakeProvider(100.0), "NVDA", "2026-11-20", "down")
    assert snap["side"] == "put"
    assert snap["strikes"] == [98.0, 96.0, 94.0]              # OTM puts below spot
    assert snap["baseline"] == {"98": 1.1, "96": 1.1, "94": 1.1}
    assert snap["spot_baseline"] == 100.0


async def test_next_expiry_picks_nearest_not_dte_gated():
    """The RQ pin is the NEXT AVAILABLE expiry (nearest future Friday), not the
    engine's DTE-gated pick — so a name isn't pushed out to ~30 DTE past this
    week's weekly (the user pins the near one by hand)."""
    class _P:
        async def expirations(self, sym):
            return ["2099-03-20", "2099-01-16", "2099-02-20"]   # unsorted, all future
    assert await ov._next_expiry(_P(), "ARM") == "2099-01-16"   # nearest, not farthest


async def test_research_thesis_templated_and_injected():
    t = await ov.research_thesis("NVDA", -0.06, "down", "sector_wide")
    assert "NVDA" in t and "6.0%" in t and "sector-wide" in t

    async def _summ(**kw):
        return "Guidance cut; whole semi complex down.\nsecond line ignored"
    t2 = await ov.research_thesis("NVDA", -0.06, "down", "sector_wide", summarize=_summ)
    assert t2 == "Guidance cut; whole semi complex down."


# ── 09:25 import orchestration (mocked Supabase) ────────────────────────────
@pytest.fixture
def mock_supabase(monkeypatch):
    state = {"overnight": {}, "watchlist": [], "config": {"relativeqs_api_base": "http://rq.test"},
             "import_users": ["user-1", "user-2"], "analyze_users": []}

    async def get_app_config(key):
        return state["config"].get(key)

    async def users_with_overnight_import():
        return list(state["import_users"])

    async def users_with_overnight_analyze_all():
        return list(state["analyze_users"])

    async def get_simmer_overnight(sym, exp, session):
        return state["overnight"].get((sym, exp, session))

    async def upsert_simmer_overnight(row):
        # emulate partial upsert/merge on the PK
        key = (row["symbol"], str(row["expiration"])[:10], str(row["session_date"])[:10])
        state["overnight"].setdefault(key, {}).update(row)
        return True

    async def get_watchlist_row(uid, sym):
        for r in state["watchlist"]:
            if r["user_id"] == uid and r["symbol"] == sym:
                return r
        return None

    async def upsert_row(table, row, on_conflict):
        if table == "simmer_watchlist":
            for r in state["watchlist"]:
                if r["user_id"] == row["user_id"] and r["symbol"] == row["symbol"]:
                    r.update(row)      # on-conflict updates ONLY provided columns
                    return True
            state["watchlist"].append(dict(row))
        return True

    async def select_many(table, select="*", filters=None, **kw):
        if table != "simmer_watchlist":
            return None                        # as with no database configured
        want, uid = (filters or {}).get("symbol"), (filters or {}).get("user_id")
        syms = want.replace("eq.", "").replace("in.(", "").rstrip(")").split(",") if want else None
        return [dict(r) for r in state["watchlist"] if (syms is None or r["symbol"] in syms)
                and uid in (None, f"eq.{r['user_id']}")]

    async def delete_rows(table, filters):
        assert table == "simmer_watchlist" and filters["source"] == "eq.rq"
        drop = filters["symbol"][4:-1].split(",")
        state["watchlist"][:] = [r for r in state["watchlist"]
                                 if not (r["source"] == "rq" and r["symbol"] in drop)]
        return True

    for name, fn in [("get_app_config", get_app_config),
                     ("select_many", select_many), ("delete_rows", delete_rows),
                     ("users_with_overnight_import", users_with_overnight_import),
                     ("users_with_overnight_analyze_all", users_with_overnight_analyze_all),
                     ("get_simmer_overnight", get_simmer_overnight),
                     ("upsert_simmer_overnight", upsert_simmer_overnight),
                     ("get_watchlist_row", get_watchlist_row),
                     ("upsert_row", upsert_row)]:
        monkeypatch.setattr(supabase_admin, name, fn)
    monkeypatch.setattr(ov.supabase_admin, "upsert_row", upsert_row)
    return state


async def test_run_import_filters_and_imports_without_reading_options(mock_supabase, monkeypatch):
    async def _fetch(base, token=None, timeout=10.0):
        assert base == "http://rq.test"
        return rq.normalize_movers(_BOARD)
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    res = await ov.run_import(_NoOptions(100.0))
    # NVDA + AMD imported (MSFT<2%, SPX blocked), to 2 users each
    assert res["movers"] == 2 and res["import_users"] == 2 and res["imported"] == 4
    assert res["placed"] == 2 and res["analyzed"] == 0     # no analyze-only users here

    wl = mock_supabase["watchlist"]
    assert len(wl) == 4
    nvda_rows = [r for r in wl if r["symbol"] == "NVDA"]
    assert all(r["source"] == "rq" for r in nvda_rows)
    assert all(r["overrides"]["overnight"]["dir"] == "down" for r in nvda_rows)

    # the analysis row exists, pending: no premium is read before the open
    key = ("NVDA", _PIN, ov.session_date())
    row = mock_supabase["overnight"][key]
    assert not row.get("baseline") and not row.get("verdict") and row["thesis"]


async def test_run_import_is_nondestructive_on_an_existing_user_row(mock_supabase, monkeypatch):
    # a user already watches NVDA with their own pinned expiry + override — the
    # import must ONLY attach the overnight overlay, never touch their choices.
    mock_supabase["watchlist"].append({
        "user_id": "user-1", "symbol": "NVDA", "expiration": "2026-10-16",
        "active": True, "source": "user", "overrides": {"note": "keep me"}})

    async def _fetch(base, token=None, timeout=10.0):
        return [{"symbol": "NVDA", "gap": -0.06, "dir": "down", "crowd": "sector_wide"}]
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    await ov.run_import(_FakeProvider(100.0))
    u1 = next(r for r in mock_supabase["watchlist"] if r["user_id"] == "user-1" and r["symbol"] == "NVDA")
    assert u1["source"] == "user"                    # NOT flipped to rq
    assert u1["active"] is True                       # not re-activated/altered
    assert u1["expiration"] == "2026-10-16"           # user's pinned expiry preserved
    assert u1["overrides"]["note"] == "keep me"        # prior override preserved
    assert u1["overrides"]["overnight"]["gap"] == -0.06   # overlay merged in
    # user-2 did NOT already watch NVDA → inserted fresh as an RQ pick
    u2 = next(r for r in mock_supabase["watchlist"] if r["user_id"] == "user-2" and r["symbol"] == "NVDA")
    assert u2["source"] == "rq" and u2["expiration"] == _PIN


async def test_run_import_leaves_an_unpinned_row_unpinned(mock_supabase, monkeypatch):
    """The overlay is for today only: the user's own row keeps auto-expiry, so when the
    overlay is stripped the row is back exactly as it was."""
    mock_supabase["watchlist"].append({
        "user_id": "user-1", "symbol": "NVDA", "expiration": None,
        "active": True, "source": "user", "overrides": {}})

    async def _fetch(base, token=None, timeout=10.0):
        return [{"symbol": "NVDA", "gap": -0.06, "dir": "down", "crowd": "sector_wide"}]
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    await ov.run_import(_FakeProvider(100.0))
    u1 = next(r for r in mock_supabase["watchlist"] if r["user_id"] == "user-1" and r["symbol"] == "NVDA")
    assert u1["expiration"] is None
    assert u1["source"] == "user"                # still not flipped to rq
    assert u1["overrides"]["overnight"]["gap"] == -0.06


async def test_rq_list_matches_relativeqs_on_every_pull_of_the_morning(mock_supabase, monkeypatch):
    """2026-12-17: RQ sends only its top 8, so names slip out and come back. Simmer removed
    them and never took them back: 8 became 3 by the open. After EVERY pull both lists must
    be the same, for names the user already had and for new ones."""
    mock_supabase["import_users"] = ["u1", "u2"]
    for s in ("NVDA", "MRNA", "TER"):                                  # u1's own names
        mock_supabase["watchlist"].append({
            "user_id": "u1", "symbol": s, "expiration": None, "active": True,
            "source": "user", "overrides": {"note": "mine"}})
    pulls = [
        "MRNA ARM MSTR LRCX ALAB TER NBIS CRWV",
        "MRNA ARM MSTR LRCX ALAB NVDA LITE CRWV",                      # TER, NBIS slip out
        "MRNA ARM MSTR LRCX NVDA LITE SNDK TER",                       # ALAB, CRWV out; TER back
        "MRNA ARM LRCX NBIS SNDK MSTR STX TER",                        # NVDA out; NBIS back
        "MRNA NBIS ARM CRWV STX ALAB NVDA LRCX",                       # the final list
    ]
    board: list[str] = []

    async def _fetch(base, token=None, **kw):
        return [{"symbol": s, "gap": 0.09, "dir": "up", "crowd": "lone"} for s in board]
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    def rq_list(uid):
        return sorted(r["symbol"] for r in mock_supabase["watchlist"]
                      if r["user_id"] == uid and supabase_admin.has_rq_overlay(r))
    for pull in pulls:
        board[:] = pull.split()
        await ov.run_import(_FakeProvider(100.0))
        assert rq_list("u1") == rq_list("u2") == sorted(board)
    # the user's own rows survive it all, with nothing of theirs changed
    own = {r["symbol"]: r for r in mock_supabase["watchlist"]
           if r["user_id"] == "u1" and r["source"] == "user"}
    assert set(own) == {"NVDA", "MRNA", "TER"}
    assert all(r["expiration"] is None and r["overrides"]["note"] == "mine" for r in own.values())


async def test_removing_an_rq_name_before_the_open_does_not_take_it_off_the_rq_list(
        mock_supabase, monkeypatch):
    """Watchlist edits are Path A; the RQ list is Path B and follows RQ alone."""
    async def _fetch(base, token=None, **kw):
        return rq.normalize_movers(_BOARD)
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)
    await ov.run_import(_FakeProvider(100.0))
    mock_supabase["watchlist"][:] = [r for r in mock_supabase["watchlist"] if r["symbol"] != "AMD"]
    await ov.run_import(_FakeProvider(100.0))
    assert len([r for r in mock_supabase["watchlist"] if r["symbol"] == "AMD"]) == 2


async def test_failed_read_never_overwrites_a_users_own_row(mock_supabase, monkeypatch):
    own = {"user_id": "user-1", "symbol": "NVDA", "source": "user", "active": False,
           "expiration": "2027-01-15", "overrides": {"note": "mine"}}
    mock_supabase["watchlist"].append(dict(own))
    good = supabase_admin.select_many

    async def _flaky(table, select="*", filters=None, **kw):
        return None if "user_id" in (filters or {}) else await good(table, select, filters, **kw)

    async def _fetch(base, token=None, **kw):
        return rq.normalize_movers(_BOARD)
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)
    monkeypatch.setattr(supabase_admin, "select_many", _flaky)
    res = await ov.run_import(_FakeProvider(100.0))
    assert res["imported"] == 0 and mock_supabase["watchlist"] == [own]
    monkeypatch.setattr(supabase_admin, "select_many", good)
    await ov.run_import(_FakeProvider(100.0))                      # the next ask repairs it
    (nvda,) = [r for r in mock_supabase["watchlist"] if r["symbol"] == "NVDA" and r["user_id"] == "user-1"]
    assert supabase_admin.has_rq_overlay(nvda)
    assert {**nvda, "overrides": {"note": nvda["overrides"]["note"]}} == own


async def test_one_broken_chain_does_not_cost_any_name(mock_supabase, monkeypatch):
    """At the opening read, a name whose chain is odd waits; the others get their baseline."""
    real = ov.pt.pick_strikes

    def _pick(spot, chain, direction):
        if direction == "down":                                    # NVDA; AMD gapped up
            raise ValueError("odd chain")
        return real(spot, chain, direction)

    async def _fetch(base, token=None, **kw):
        return rq.normalize_movers(_BOARD)
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)
    monkeypatch.setattr(ov.pt, "pick_strikes", _pick)
    res = await ov.run_import(_NoOptions(100.0))
    assert res["placed"] == 2
    assert {r["symbol"] for r in mock_supabase["watchlist"]} == {"NVDA", "AMD"}

    async def list_simmer_overnight(session_date):
        return [dict(r) for r in mock_supabase["overnight"].values()]
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight", list_simmer_overnight)
    assert await ov.refresh_analysis(_FakeProvider(100.0)) == 1
    got = {r["symbol"]: bool(r.get("live_baseline_at")) for r in mock_supabase["overnight"].values()}
    assert got == {"NVDA": False, "AMD": True}


async def test_unreadable_user_settings_do_not_half_update_the_list(mock_supabase, monkeypatch):
    async def _fetch(base, token=None, **kw):
        return rq.normalize_movers(_BOARD)

    async def _down(): return None
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)
    monkeypatch.setattr(supabase_admin, "users_with_overnight_import", _down)
    with pytest.raises(RuntimeError):
        await ov.run_import(_FakeProvider(100.0))
    assert not mock_supabase["overnight"]


async def test_import_asks_again_when_the_watchlist_cannot_be_read(mock_supabase, monkeypatch):
    async def _fetch(base, token=None, **kw):
        return rq.normalize_movers(_BOARD)

    async def _down(*a, **k): return None
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)
    monkeypatch.setattr(supabase_admin, "select_many", _down)
    with pytest.raises(RuntimeError):                    # the loop logs it and retries
        await ov.run_import(_FakeProvider(100.0))
    assert not mock_supabase["watchlist"] and not mock_supabase["overnight"]


async def test_run_import_second_pass_writes_nothing_when_the_board_is_unchanged(mock_supabase, monkeypatch):
    async def _fetch(base, token=None, **kw):
        return rq.normalize_movers(_BOARD)
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    r1 = await ov.run_import(_FakeProvider(100.0))
    assert r1["placed"] == 2 and r1["imported"] == 4           # first pass: NVDA+AMD × 2 users
    wl_count = len(mock_supabase["watchlist"])

    r2 = await ov.run_import(_FakeProvider(100.0))
    assert r2["placed"] == 2
    assert r2["imported"] == 0 and r2["analyzed"] == 0       # everyone already tagged → no writes
    assert len(mock_supabase["watchlist"]) == wl_count       # no watchlist rows re-inserted


async def test_toggle2_analyzes_only_intersection_never_imports(mock_supabase, monkeypatch):
    """Toggle 2 (analyze): for a user who did NOT opt into import, attach the
    overnight overlay ONLY to a mover they ALREADY watch — never add a new name,
    and always create the user-agnostic analysis row."""
    mock_supabase["import_users"] = []            # nobody imports
    mock_supabase["analyze_users"] = ["user-9"]   # one analyze-only user
    # user-9 already watches NVDA (their own pick) but NOT AMD
    mock_supabase["watchlist"].append({
        "user_id": "user-9", "symbol": "NVDA", "expiration": "2026-10-16",
        "active": True, "source": "user", "overrides": {}})

    async def _fetch(base, token=None, timeout=10.0):
        return rq.normalize_movers(_BOARD)        # NVDA + AMD eligible
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    res = await ov.run_import(_FakeProvider(100.0))
    assert res["imported"] == 0 and res["analyzed"] == 1 and res["placed"] == 2

    wl = mock_supabase["watchlist"]
    # NVDA (watched) got the overlay, source preserved; AMD (not watched) NOT added
    nvda = next(r for r in wl if r["user_id"] == "user-9" and r["symbol"] == "NVDA")
    assert nvda["source"] == "user" and nvda["expiration"] == "2026-10-16"
    assert nvda["overrides"]["overnight"]["dir"] == "down"
    assert not any(r["user_id"] == "user-9" and r["symbol"] == "AMD" for r in wl)
    # the shared analysis row exists for BOTH movers regardless of users
    assert ("NVDA", _PIN, ov.session_date()) in mock_supabase["overnight"]
    assert ("AMD", _PIN, ov.session_date()) in mock_supabase["overnight"]


async def test_refresh_analysis_updates_verdict_from_live(mock_supabase, monkeypatch):
    session = ov.session_date()
    mock_supabase["overnight"][("NVDA", "2026-11-20", session)] = {
        "symbol": "NVDA", "expiration": "2026-11-20", "session_date": session,
        "dir": "down", "gap": -0.06, "crowd": "sector_wide", "side": "put",
        "strikes": [98.0, 96.0], "baseline": {"98": 1.0, "96": 1.0},
        "spot_baseline": 100.0, "latest": {}, "verdict": {"call": "wait"},
        "live_baseline_at": "2026-12-22T09:31:05-05:00",
    }

    async def list_simmer_overnight(session_date):
        return list(mock_supabase["overnight"].values())
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight", list_simmer_overnight)

    # live chain where put premiums HOLD and spot sits on the level → sell_bear_call
    class _Hold(_FakeProvider):
        async def chain(self, symbol, expiration):
            return [{"side": "put", "strike": 98.0, "bid": 1.0, "ask": 1.1, "volume": 80},
                    {"side": "put", "strike": 96.0, "bid": 1.0, "ask": 1.1, "volume": 80}]
        async def quote(self, symbol):
            return {"last": 99.9}

    n = await ov.refresh_analysis(_Hold(), sentiment_by_symbol={"NVDA": {"score": -0.3}})
    assert n == 1
    v = mock_supabase["overnight"][("NVDA", "2026-11-20", session)]["verdict"]
    assert v["call"] == "sell_bear_call" and v["premium_trend"] == "holding"


async def test_refresh_analysis_captures_a_pending_row_post_open(mock_supabase, monkeypatch):
    """A PENDING row (baseline couldn't capture pre-open) is upgraded in place by the
    post-open refresh once quotes go live — the roster is frozen, so this is how a
    frozen name becomes tradable WITHOUT any re-import or prune."""
    session = ov.session_date()
    mock_supabase["overnight"][("NVDA", "2026-11-20", session)] = {
        "symbol": "NVDA", "expiration": "2026-11-20", "session_date": session,
        "dir": "down", "gap": -0.06, "crowd": "sector_wide",   # pending: no baseline/strikes
    }

    async def list_simmer_overnight(session_date):
        return list(mock_supabase["overnight"].values())
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight", list_simmer_overnight)

    n = await ov.refresh_analysis(_FakeProvider(100.0))   # quotes now live (in-window default)
    assert n == 1
    row = mock_supabase["overnight"][("NVDA", "2026-11-20", session)]
    assert row.get("baseline") and row.get("strikes") and row["side"] == "put"
    assert row["verdict"]["call"]                         # a real verdict now exists


async def test_pre_open_quotes_are_replaced_by_the_first_live_batch(mock_supabase, monkeypatch):
    """Last night's / pre-market premiums never drive a call: until a live batch exists
    nothing is decided; then the baseline is that batch and the analysis runs from it."""
    session = ov.session_date()
    key = ("NVDA", "2026-11-20", session)
    mock_supabase["overnight"][key] = {
        "symbol": "NVDA", "expiration": "2026-11-20", "session_date": session,
        "dir": "down", "gap": -0.06, "crowd": "sector_wide", "side": "put",
        "strikes": [90.0], "baseline": {"90": 9.9}, "spot_baseline": 91.0, "latest": {}, "verdict": {}}

    async def list_simmer_overnight(session_date):
        return [dict(r) for r in mock_supabase["overnight"].values()]
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight", list_simmer_overnight)

    class _NotLiveYet(_FakeProvider):
        async def live_chain(self, symbol, expiration):
            return []
    assert await ov.refresh_analysis(_NotLiveYet(100.0)) == 0
    assert "live" not in mock_supabase["overnight"][key]["verdict"]

    assert await ov.refresh_analysis(_FakeProvider(100.0)) == 1
    row = mock_supabase["overnight"][key]
    assert row["live_baseline_at"] and row["spot_baseline"] == 100.0
    assert row["baseline"] == row["latest"] == {"98": 1.1, "96": 1.1, "94": 1.1}
    live = row["verdict"]["live"]                         # analysed at once, held for the window
    assert live["call"] == "wait" and live["pending"]["call"] == "sell_bear_call"

    row["baseline"] = {"98": 1.0, "96": 1.0, "94": 1.0}
    await ov.refresh_analysis(_FakeProvider(100.0))       # set once: later batches are compared to it
    assert mock_supabase["overnight"][key]["baseline"] == {"98": 1.0, "96": 1.0, "94": 1.0}


async def test_refresh_analysis_leaves_pending_outside_capture_window(mock_supabase, monkeypatch):
    """Past the opening window (capture_live=False) a still-pending name is NOT
    captured — a mid-session baseline would misrepresent an overnight play, so it stays
    pending rather than getting a bogus 14:00 'overnight' reference."""
    session = ov.session_date()
    mock_supabase["overnight"][("NVDA", "2026-11-20", session)] = {
        "symbol": "NVDA", "expiration": "2026-11-20", "session_date": session,
        "dir": "down", "gap": -0.06, "crowd": "sector_wide",   # pending
    }

    async def list_simmer_overnight(session_date):
        return list(mock_supabase["overnight"].values())
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight", list_simmer_overnight)

    n = await ov.refresh_analysis(_FakeProvider(100.0), capture_live=False)
    assert n == 0
    assert not mock_supabase["overnight"][("NVDA", "2026-11-20", session)].get("baseline")


async def test_resync_rq_roster_rebuilds_from_snapshot(mock_supabase, monkeypatch):
    """One-shot recovery: today's preserved overnight snapshot is re-materialised onto
    the watchlist. Import users get the rq row re-created; an analyze-only user gets the
    overlay only on a name they still hold (never a fresh row). No RelativeQs fetch."""
    session = ov.session_date()
    for sym in ("MRVL", "NBIS"):
        mock_supabase["overnight"][(sym, "2026-11-20", session)] = {
            "symbol": sym, "expiration": "2026-11-20", "session_date": session,
            "dir": "up", "gap": 0.041, "crowd": "sector_wide",
            "baseline": {"x": 1}, "strikes": {"k": 1},        # captured history, preserved
        }
    mock_supabase["import_users"] = ["user-1"]
    mock_supabase["analyze_users"] = ["user-1", "user-2"]     # user-2 is analyze-only
    # user-2 still holds MRVL (their own row) but not NBIS.
    mock_supabase["watchlist"].append({"user_id": "user-2", "symbol": "MRVL",
                                       "source": "user", "expiration": "2026-12-19",
                                       "overrides": {}})

    async def list_simmer_overnight(sd):
        return [r for (s, e, d), r in mock_supabase["overnight"].items() if d == sd]
    monkeypatch.setattr(ov.supabase_admin, "list_simmer_overnight", list_simmer_overnight)

    res = await ov.resync_rq_roster()

    assert res["snapshot"] == 2
    assert res["import_rows"] == 2            # user-1 gets both names re-created
    assert res["analyze_overlays"] == 1       # user-2 only MRVL (the name they kept)
    u1 = {r["symbol"]: r for r in mock_supabase["watchlist"] if r["user_id"] == "user-1"}
    assert set(u1) == {"MRVL", "NBIS"} and all(r["source"] == "rq" for r in u1.values())
    u2 = {r["symbol"]: r for r in mock_supabase["watchlist"] if r["user_id"] == "user-2"}
    assert set(u2) == {"MRVL"} and u2["MRVL"]["source"] == "user"   # NBIS NOT added
    assert u2["MRVL"]["overrides"]["overnight"]["gap"] == 0.041     # overlay re-attached


# ── toggle-2 opt-in resolver (default ON, fail-closed) ──────────────────────
async def test_analyze_all_default_on_excludes_optouts_and_fails_closed(monkeypatch):
    """Default ON = watchlist universe minus explicit opt-outs; a failed opt-out
    read must fail CLOSED (None → caller skips toggle 2), never write the overlay
    to a user who may have turned it off."""
    async def sm_normal(table, **kw):
        if table == "simmer_watchlist":
            return [{"user_id": "a"}, {"user_id": "b"}, {"user_id": "a"}]  # a,b (deduped)
        if table == "simmer_settings":
            return [{"user_id": "b"}]                                       # b opted out
        return []
    monkeypatch.setattr(supabase_admin, "select_many", sm_normal)
    assert await supabase_admin.users_with_overnight_analyze_all() == ["a"]

    async def sm_optout_err(table, **kw):
        return [{"user_id": "a"}] if table == "simmer_watchlist" else None  # opt-out read fails
    monkeypatch.setattr(supabase_admin, "select_many", sm_optout_err)
    assert await supabase_admin.users_with_overnight_analyze_all() is None

    async def sm_wl_err(table, **kw):
        return None                                                         # watchlist read fails
    monkeypatch.setattr(supabase_admin, "select_many", sm_wl_err)
    assert await supabase_admin.users_with_overnight_analyze_all() is None


# ── RelativeQs fetch: synchronous retry until a COMPLETE board ───────────────
class _Resp:
    def __init__(self, status, body: bytes):
        self.status_code = status; self.content = body; self.headers = {}
    def json(self):
        import json as _j; return _j.loads(self.content)


def _fake_client(script):
    calls = {"n": 0}

    class _Client:
        def __init__(self, timeout=None): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, headers=None):
            r = script[min(calls["n"], len(script) - 1)]; calls["n"] += 1
            if isinstance(r, Exception):
                raise r
            return r
    return _Client, calls


async def test_fetch_movers_retries_until_complete(monkeypatch):
    from app import simmer_relativeqs as rq
    # attempt 1: network error; 2: 200 but INCOMPLETE (no movers list); 3: complete
    script = [RuntimeError("drop"),
              _Resp(200, b'{"status":"ok"}'),
              _Resp(200, b'{"movers":[{"symbol":"MU","gap":-0.05,"dir":"down"}]}')]
    Client, calls = _fake_client(script)
    monkeypatch.setattr(rq.httpx, "AsyncClient", Client)
    async def _nosleep(_): return None
    monkeypatch.setattr(rq.asyncio, "sleep", _nosleep)
    out = await rq.fetch_movers("http://rq.test", "tok")
    assert calls["n"] == 3 and [m["symbol"] for m in out] == ["MU"]


async def test_fetch_movers_does_not_retry_on_401(monkeypatch):
    from app import simmer_relativeqs as rq
    Client, calls = _fake_client([_Resp(401, b'{"detail":"no"}')])
    monkeypatch.setattr(rq.httpx, "AsyncClient", Client)
    assert await rq.fetch_movers("http://rq.test", "tok") == [] and calls["n"] == 1


# ── sweep carve-out + EOD RQ reset ──────────────────────────────────────────
async def test_rq_symbols_active_reads_overlay(monkeypatch):
    async def _sm(table, select="*", filters=None, **kw):
        return [{"symbol": "mu", "overrides": {"overnight": {"gap": -0.05}}},
                {"symbol": "AAPL", "overrides": {"note": "x"}},   # no overnight → not RQ
                {"symbol": "stx", "overrides": {"overnight": {"gap": -0.03}}}]
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    assert await supabase_admin.rq_symbols_active() == {"MU", "STX"}


async def test_reset_rq_end_of_day_deletes_rq_strips_overlay(monkeypatch):
    rows = [
        {"id": 1, "user_id": "u1", "symbol": "MU", "source": "rq",
         "overrides": {"overnight": {"gap": -0.05}}},                     # purely-RQ → delete
        {"id": 2, "user_id": "u2", "symbol": "NVDA", "source": "user",
         "overrides": {"note": "keep", "overnight": {"gap": 0.04}}},       # user row → strip overlay
        {"id": 3, "user_id": "u3", "symbol": "AMD", "source": "user", "overrides": {}},  # untouched
    ]
    deleted_filters = []
    stripped = []

    async def _sm(table, select="*", filters=None, **kw):
        return rows

    async def _del(table, filters):
        deleted_filters.append(filters); return True

    async def _up(table, row, on_conflict):
        stripped.append(row); return True
    monkeypatch.setattr(supabase_admin, "select_many", _sm)
    monkeypatch.setattr(ov.supabase_admin, "delete_rows", _del)
    monkeypatch.setattr(ov.supabase_admin, "upsert_row", _up)

    res = await ov.reset_rq_end_of_day()
    assert res == {"deleted": 1, "stripped": 1}
    assert deleted_filters == [{"source": "eq.rq"}]          # rq rows deleted in one shot
    assert stripped[0]["symbol"] == "NVDA"                    # user row stripped
    assert "overnight" not in stripped[0]["overrides"] and stripped[0]["overrides"]["note"] == "keep"


async def test_a_direction_flip_counts_until_the_live_baseline_exists(mock_supabase):
    """Before the open RQ's new direction is taken over; once the live baseline is taken for
    a direction the row keeps it, so it can never sit on the wrong side of its strikes."""
    session = ov.session_date()
    row = mock_supabase["overnight"][("TSLA", _PIN, session)] = {
        "symbol": "TSLA", "expiration": _PIN, "session_date": session, "dir": "up", "gap": 0.05}
    mover = {"symbol": "TSLA", "gap": -0.05, "dir": "down", "crowd": "lone"}
    await ov._refresh_overnight_mover(_NoOptions(100.0), mover, _PIN, session)
    row = mock_supabase["overnight"][("TSLA", _PIN, session)]
    assert row["dir"] == "down" and float(row["gap"]) == -0.05
    row.update(baseline={"98": 1.0}, live_baseline_at="2026-12-22T09:33:00-05:00")
    await ov._refresh_overnight_mover(_NoOptions(100.0), {**mover, "dir": "up", "gap": 0.04}, _PIN, session)
    assert mock_supabase["overnight"][("TSLA", _PIN, session)]["dir"] == "down"


async def test_refresh_mover_same_dir_updates_gap_only(mock_supabase):
    """Same direction → just refresh gap/crowd; the frozen baseline/strikes/side stay."""
    session = ov.session_date()
    exp = _PIN
    mock_supabase["overnight"][("MU", exp, session)] = {
        "symbol": "MU", "expiration": exp, "session_date": session,
        "dir": "down", "side": "put", "strikes": [98.0, 96.0, 94.0],
        "baseline": {"98": 1.1}, "spot_baseline": 100.0, "gap": -0.05, "crowd": "lone"}
    await ov._refresh_overnight_mover(_FakeProvider(100.0),
                                      {"symbol": "MU", "gap": -0.08, "dir": "down", "crowd": "sector_wide"},
                                      exp, session)
    row = mock_supabase["overnight"][("MU", exp, session)]
    assert float(row["gap"]) == -0.08 and row["crowd"] == "sector_wide"     # refreshed
    assert row["side"] == "put" and row["strikes"] == [98.0, 96.0, 94.0]    # baseline untouched


# (the overnight alert lifecycle is covered in test_overnight_memory.py)


# ── /simmer/overnight route ─────────────────────────────────────────────────
def _route_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app import config
    from app.config import Settings
    from app.routes import simmer as sroute
    config._cached = Settings(auth_enabled=False)
    app = FastAPI()
    app.include_router(sroute.router)
    return TestClient(app, raise_server_exceptions=False), sroute


def test_overnight_route_active(monkeypatch):
    client, sroute = _route_client()

    async def _row(sym, session):
        return {"symbol": sym, "expiration": "2026-11-13", "dir": "down", "gap": -0.06,
                "crowd": "sector_wide", "thesis": "guidance cut", "side": "put",
                "strikes": [98.0], "baseline": {"98.0": 1.0}, "latest": {"98.0": 1.05},
                "verdict": {"call": "sell_bear_call", "confidence": 70,
                            "premium_trend": "building", "underlying_trend": "extending"},
                "updated_at": "2026-10-12T14:00:00Z"}
    monkeypatch.setattr(sroute.supabase_admin, "get_simmer_overnight_by_symbol", _row)

    async def _an(sym, session):      # the catalyst analysis row (Phase 2 surfacing)
        return {"symbol": sym, "outcome": None,
                "llm": {"provider": "openai", "call": "sell_bear_call", "sustain": "extend",
                        "deserved": "overreaction", "web_social_sentiment": "doubt",
                        "why_moved": "CXMT DRAM competition fears", "confidence": 74},
                "combiner": {"llm_only": {"call": "sell_bear_call"},
                             "combiner_blended": {"call": "wait"}, "decided_at": None}}
    monkeypatch.setattr(sroute.supabase_admin, "get_simmer_overnight_analysis", _an)

    r = client.get("/simmer/overnight/NVDA")
    assert r.status_code == 200
    data = r.json()["data"]
    # ONE reconciled verdict (premium + catalyst + intraday folded in sequence)
    assert data["active"] is True and data["verdict"]["call"] == "sell_bear_call"
    assert data["thesis"] == "guidance cut"
    # the sequential steps that produced the single call
    steps = data["verdict"]["steps"]
    kinds = [s["step"] for s in steps]
    assert kinds == ["setup", "premium", "catalyst", "intraday"]
    # catalyst is REASONING only now — no competing call, no toggle
    cat = data["catalyst"]
    assert cat["sustain"] == "extend" and cat["why_moved"] == "CXMT DRAM competition fears"
    assert "llm_only_call" not in cat and "combiner_call" not in cat
    assert cat["deserved"] == "overreaction" and cat["sentiment"] == "doubt"


def test_overnight_route_active_regardless_of_readiness_expiry(monkeypatch):
    """The tab follows the name, not the card's expiry: a row captured on
    2026-11-13 must still surface even when the sweep settled the readiness card
    on a different (near-dated) expiration — the panel-visibility bug."""
    client, sroute = _route_client()
    # readiness card sits on a near-dated 0DTE expiry, unlike the import's row
    monkeypatch.setattr(sroute, "_readiness_for",
                        lambda sym, exp: {"symbol": sym, "expiration": "2026-10-12"})

    async def _row(sym, session):
        return {"symbol": sym, "expiration": "2026-11-13", "dir": "up", "gap": 0.05,
                "baseline": {"100": 1.0},          # captured (not a pending RQ row)
                "verdict": {"call": "sell_bull_put", "confidence": 66},
                "updated_at": "2026-10-12T14:00:00Z"}
    monkeypatch.setattr(sroute.supabase_admin, "get_simmer_overnight_by_symbol", _row)

    async def _an(sym, session):
        return None                   # analyzer hasn't run → tab shows premium only
    monkeypatch.setattr(sroute.supabase_admin, "get_simmer_overnight_analysis", _an)

    data = client.get("/simmer/overnight/MU").json()["data"]
    assert data["active"] is True and data["verdict"]["call"] == "sell_bull_put"
    assert "catalyst" not in data


def test_overnight_route_pending_when_no_baseline(monkeypatch):
    """A PENDING RQ row (imported pre-open, baseline not captured yet) surfaces as
    active+pending with its gap/dir/thesis but NO verdict — so the card shows the
    pre-market state, never a fabricated 'wait 0%'."""
    client, sroute = _route_client()

    async def _row(sym, session):
        return {"symbol": sym, "expiration": "2026-11-13", "dir": "up", "gap": 0.05,
                "crowd": "sector_wide", "thesis": "gapped up", "updated_at": "2026-10-12T14:00:00Z"}
    monkeypatch.setattr(sroute.supabase_admin, "get_simmer_overnight_by_symbol", _row)

    data = client.get("/simmer/overnight/CMCSA").json()["data"]
    assert data["active"] is True and data["pending"] is True
    assert data["dir"] == "up" and data["gap"] == 0.05 and data["thesis"] == "gapped up"
    assert "verdict" not in data


def test_overnight_route_inactive_when_no_row(monkeypatch):
    client, sroute = _route_client()

    async def _none(sym, session):
        return None
    monkeypatch.setattr(sroute.supabase_admin, "get_simmer_overnight_by_symbol", _none)
    r = client.get("/simmer/overnight/AMD")
    assert r.status_code == 200 and r.json()["data"]["active"] is False


def test_overnight_route_rejects_bad_symbol():
    client, _ = _route_client()
    assert client.get("/simmer/overnight/nope$bad").status_code in (404, 422)


class _NoChain(_FakeProvider):
    async def chain(self, symbol, expiration):
        return []                          # no strikes → capture_baseline returns {}


async def test_run_import_imports_name_as_pending_without_baseline(mock_supabase, monkeypatch):
    """Roster follows RelativeQs, NOT the option feed: a mover whose baseline can't be
    captured yet (pre-open the front-weekly chain has no quotes) is STILL imported — as a
    PENDING overnight row (dir/gap/crowd/thesis, no baseline) — so the name shows on the
    list. It's imported exactly once; the baseline fills in on a later pass."""
    async def _fetch(base, token=None, timeout=10.0):
        return [{"symbol": "NVDA", "gap": -0.06, "dir": "down", "crowd": "sector_wide"}]
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    res = await ov.run_import(_NoChain(100.0))
    assert res["imported"] == 2 and res["rows"] == 0     # imported for both users; nothing captured
    # `placed` counts the pending row too, so the loop can mark the snapshot complete
    # and FREEZE the roster at the open even though no baseline captured pre-open.
    assert res["placed"] == 1
    # a PENDING overnight row exists: dir/gap/crowd/thesis, but NO baseline
    row = mock_supabase["overnight"][("NVDA", _PIN, ov.session_date())]
    assert row["dir"] == "down" and row["thesis"] and not row.get("baseline")
    nvda = [r for r in mock_supabase["watchlist"] if r["symbol"] == "NVDA"]
    assert len(nvda) == 2 and all(r["source"] == "rq" for r in nvda)


async def test_a_later_import_never_reads_options_or_reimports(mock_supabase, monkeypatch):
    async def _fetch(base, token=None, **kw):
        return [{"symbol": "NVDA", "gap": -0.06, "dir": "down", "crowd": "sector_wide"}]
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)
    assert (await ov.run_import(_NoOptions(100.0)))["imported"] == 2
    r2 = await ov.run_import(_NoOptions(100.0))
    assert r2["placed"] == 1 and r2["imported"] == 0
    assert not mock_supabase["overnight"][("NVDA", _PIN, ov.session_date())].get("baseline")


async def test_prune_dropped_movers_removes_rq_rows_and_strips_overlays(monkeypatch):
    """A name no longer on today's RQ board is removed from the roster: its source='rq'
    rows are DELETED and the overnight overlay is STRIPPED from a user-owned row. A name
    still on the board, and a user's own non-mover name, are untouched."""
    rows = [
        {"user_id": "u1", "symbol": "AMD",  "source": "rq",   "overrides": {"overnight": {"gap": 0.03}}},
        {"user_id": "u2", "symbol": "AMD",  "source": "rq",   "overrides": {"overnight": {"gap": 0.03}}},
        {"user_id": "u1", "symbol": "NVDA", "source": "user", "overrides": {"overnight": {"gap": 0.04}, "note": "mine"}},
        {"user_id": "u1", "symbol": "TSLA", "source": "user", "overrides": {"note": "keep"}},     # no overlay
        {"user_id": "u1", "symbol": "MELI", "source": "rq",   "overrides": {"overnight": {"gap": -0.03}}},  # still a mover
    ]
    deleted: dict = {}
    stripped: list = []

    async def _select_many(table, select="*", filters=None, **kw):
        return list(rows)

    async def _delete_rows(table, filters):
        deleted.update(filters); return True

    async def _upsert_row(table, row, on_conflict):
        stripped.append(row); return True

    monkeypatch.setattr(ov.supabase_admin, "select_many", _select_many)
    monkeypatch.setattr(ov.supabase_admin, "delete_rows", _delete_rows)
    monkeypatch.setattr(ov.supabase_admin, "upsert_row", _upsert_row)

    res = await ov.prune_dropped_movers({"MELI"})            # only MELI still on the board
    assert res["pruned_rq"] == 1                              # AMD (one symbol, both users)
    assert deleted["source"] == "eq.rq" and deleted["symbol"] == "in.(AMD)"
    assert res["pruned_overlays"] == 1                        # NVDA overlay stripped
    assert stripped[0]["symbol"] == "NVDA"
    assert "overnight" not in stripped[0]["overrides"] and stripped[0]["overrides"]["note"] == "mine"


async def test_prune_dropped_movers_never_wipes_when_nothing_dropped(monkeypatch):
    """Defence: when every rq row is still eligible, nothing is deleted or stripped."""
    rows = [{"user_id": "u1", "symbol": "MELI", "source": "rq", "overrides": {"overnight": {"gap": -0.03}}}]
    called = {"del": 0, "up": 0}

    async def _select_many(table, select="*", filters=None, **kw):
        return list(rows)

    async def _delete_rows(table, filters):
        called["del"] += 1; return True

    async def _upsert_row(table, row, on_conflict):
        called["up"] += 1; return True

    monkeypatch.setattr(ov.supabase_admin, "select_many", _select_many)
    monkeypatch.setattr(ov.supabase_admin, "delete_rows", _delete_rows)
    monkeypatch.setattr(ov.supabase_admin, "upsert_row", _upsert_row)

    res = await ov.prune_dropped_movers({"MELI"})
    assert res == {"pruned_rq": 0, "pruned_overlays": 0}
    assert called == {"del": 0, "up": 0}


async def test_run_import_keeps_name_that_dips_under_2pct_but_stays_on_rq_board(mock_supabase, monkeypatch):
    """A name whose pre-open gap merely DIPS under 2% on one pass is NOT pruned while it's
    still on RQ's RAW board — prune compares against the raw board, not the ≥2% subset, so
    it doesn't flicker off the list."""
    board = {"NVDA": -0.025, "AMD": 0.030}            # both ≥2% on pass 1

    async def _fetch(base, token=None, **kw):
        return [{"symbol": s, "gap": g, "dir": "down" if g < 0 else "up", "crowd": "lone"}
                for s, g in board.items()]
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    await ov.run_import(_FakeProvider(100.0))         # pass 1 — both imported
    assert any(r["symbol"] == "NVDA" and r["source"] == "rq" for r in mock_supabase["watchlist"])

    board["NVDA"] = -0.018                             # pass 2 — NVDA dips <2% but stays on RQ's board
    await ov.run_import(_FakeProvider(100.0))          # AMD still ≥2% → prune runs (no early return)
    # NVDA is on the RAW board, so it is NOT pruned — the name survives the dip.
    assert any(r["symbol"] == "NVDA" and r["source"] == "rq" for r in mock_supabase["watchlist"])
    assert any(r["symbol"] == "AMD" and r["source"] == "rq" for r in mock_supabase["watchlist"])


async def test_run_import_prunes_a_name_that_fully_left_the_rq_board(mock_supabase, monkeypatch):
    """A name RQ ITSELF dropped (gone from the raw board entirely) IS pruned, so the
    roster mirrors RQ."""
    board = {"NVDA": -0.025, "AMD": 0.030}

    async def _fetch(base, token=None, **kw):
        return [{"symbol": s, "gap": g, "dir": "down" if g < 0 else "up", "crowd": "lone"}
                for s, g in board.items()]
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)

    await ov.run_import(_FakeProvider(100.0))
    board.pop("NVDA")                                  # RQ dropped NVDA off the board entirely
    await ov.run_import(_FakeProvider(100.0))
    assert not any(r["symbol"] == "NVDA" and r["source"] == "rq" for r in mock_supabase["watchlist"])
    assert any(r["symbol"] == "AMD" and r["source"] == "rq" for r in mock_supabase["watchlist"])


def test_simmer_version_endpoint_is_public():
    """The footer version endpoint needs no auth and returns the DB-held version
    (the pre-seed default when engine settings aren't loaded)."""
    client, _ = _route_client()
    r = client.get("/simmer/version")
    assert r.status_code == 200
    v = r.json()["version"]
    assert isinstance(v, str) and v.count(".") == 2       # semver-ish, e.g. 1.0.0


def test_app_version_accessor_reads_the_section(monkeypatch):
    from app import simmer_config
    monkeypatch.setitem(simmer_config._ENGINE, "version", {"version": "2.3.4"})
    assert simmer_config.app_version() == "2.3.4"
    monkeypatch.delitem(simmer_config._ENGINE, "version", raising=False)
    assert simmer_config.app_version() == simmer_config.VERSION["version"]   # falls back to default


async def test_the_page_can_say_why_there_are_no_rq_tickers(mock_supabase, monkeypatch):
    from datetime import datetime, timedelta
    board = [{"symbol": "GEHC", "gap": 0.0168, "dir": "up"}, {"symbol": "AMAT", "gap": -0.0183, "dir": "down"}]

    async def _fetch(base, token=None, timeout=10.0):
        return board
    monkeypatch.setattr(ov.simmer_relativeqs, "fetch_movers", _fetch)
    monkeypatch.setattr(ov, "_last_board", {})
    day = datetime.now(ov._ET)
    assert ov.board_view(day) is None                              # not read yet
    await ov.run_import(_NoOptions(100.0))
    early = ov.board_view(day.replace(hour=8, minute=0))
    assert early == {"min_gap": 0.02, "eligible": 0, "final": False,
                     "biggest": {"symbol": "AMAT", "gap": -0.0183}}
    assert ov.board_view(day.replace(hour=10, minute=30))["final"] is True
    assert ov.board_view(day + timedelta(days=1)) is None          # yesterday's list says nothing
    board = []                                                     # a failed read keeps the last one
    await ov.run_import(_NoOptions(100.0))
    assert ov.board_view(day.replace(hour=8, minute=0)) == early
