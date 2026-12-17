"""Alert state machine (hysteresis), per-user fan-out thresholds, and the
settings enforcement path (locked-gate rejection, short-delta clamp)."""
from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import config
from app.config import Settings
from app import simmer_watcher as sw
from app import supabase_admin
from app.routes import simmer as sroute

from .conftest import EXP, readiness_env

KEY = f"NVDA|{EXP}"
THRESHOLD = 70.0


def _drive(scores, threshold=THRESHOLD, t0=1_000_000.0, step=300.0,
           vetoed_at=None):
    """Feed a score sequence through the state machine at 5-minute steps.
    Returns the list of sweep indices that fired."""
    fired = []
    for i, score in enumerate(scores):
        env = readiness_env(score=score, vetoed=(vetoed_at is not None and i in vetoed_at))
        if not env["veto_reasons"]:
            env["score"] = score
        if sw.update_alert_state(KEY, env, threshold, now=t0 + i * step):
            fired.append(i)
    return fired


def test_oscillating_score_fires_exactly_once(monkeypatch):
    monkeypatch.setattr(sw, "HYSTERESIS_MARGIN", 5.0)
    monkeypatch.setattr(sw, "READY_DWELL_SEC", 900.0)
    # Oscillates around the 70 threshold but never below 65 (threshold − margin)
    fired = _drive([72, 68, 73, 69, 71, 66, 74, 68])
    assert fired == [0]
    assert sw.state.alert_states[KEY]["state"] == "ready"


def test_rearm_requires_dwell_below_margin(monkeypatch):
    monkeypatch.setattr(sw, "HYSTERESIS_MARGIN", 5.0)
    monkeypatch.setattr(sw, "READY_DWELL_SEC", 900.0)
    # fire → drop below margin → dwell 4 sweeps (1200s > 900s) → re-arm → fire
    fired = _drive([75, 60, 60, 60, 60, 75])
    assert fired == [0, 5]


def test_bounce_during_dwell_does_not_refire(monkeypatch):
    monkeypatch.setattr(sw, "HYSTERESIS_MARGIN", 5.0)
    monkeypatch.setattr(sw, "READY_DWELL_SEC", 900.0)
    # cooling, then back above threshold BEFORE the dwell elapsed → resumed
    # ready silently; a later dip inside the margin changes nothing.
    fired = _drive([75, 60, 74, 68, 74])
    assert fired == [0]
    assert sw.state.alert_states[KEY]["state"] == "ready"


def test_veto_moves_to_vetoed_and_clearing_can_refire(monkeypatch):
    monkeypatch.setattr(sw, "HYSTERESIS_MARGIN", 5.0)
    monkeypatch.setattr(sw, "READY_DWELL_SEC", 900.0)
    fired = _drive([75, 75, 75, 75], vetoed_at={1, 2})
    # fire at 0; veto at 1-2; veto clears at 3 with score ≥ threshold → fires
    # again (a genuine new transition into ready from an armed state)
    assert fired == [0, 3]
    assert sw.state.alert_states[KEY]["state"] == "ready"


def test_suppressed_envelope_never_fires():
    env = readiness_env(score=90.0)
    env["sector_dispersion_suppressed"] = True
    assert sw.update_alert_state(KEY, env, THRESHOLD, now=1.0) is False
    assert sw.state.alert_states[KEY]["state"] == "cold"


# ── Per-user fan-out ────────────────────────────────────────────────────────
@pytest.fixture()
def supabase_stub(monkeypatch):
    """Two users watch NVDA; their settings differ. Collects alert inserts."""
    inserts: list[dict] = []
    settings_by_uid = {
        "u-low": {"min_score": 60, "structures_enabled": ["bull_put", "bear_call"],
                  "regime_strictness": "balanced"},
        "u-high": {"min_score": 90, "structures_enabled": ["bull_put"],
                   "regime_strictness": "balanced"},
        "u-calls-only": {"min_score": 60, "structures_enabled": ["bear_call"],
                         "regime_strictness": "balanced"},
        "u-strict": {"min_score": 60, "structures_enabled": ["bull_put"],
                     "regime_strictness": "strict"},
    }

    async def fake_select_many(table, select="*", filters=None, **kw):
        if table == "simmer_alerts":
            return []                       # no outstanding alert (dedup probe)
        assert table == "simmer_watchlist"
        return [{"user_id": uid, "expiration": None} for uid in settings_by_uid]

    async def fake_select_one(table, key, value, select):
        assert table == "simmer_settings"
        return settings_by_uid.get(value)

    async def fake_insert(table, row):
        assert table == "simmer_alerts"
        inserts.append(row)
        return True

    monkeypatch.setattr(supabase_admin, "select_many", fake_select_many)
    monkeypatch.setattr(supabase_admin, "_select_one", fake_select_one)
    monkeypatch.setattr(supabase_admin, "insert_unique", fake_insert)
    return inserts


async def test_fanout_applies_each_users_min_score(supabase_stub):
    env = readiness_env(score=75.0, structure="bull_put")
    written = await sw.fanout_alert(env, {"state": "contango", "calm": True})
    got = {r["user_id"] for r in supabase_stub}
    # ONLY min_score filters now — structures_enabled / regime_strictness were
    # removed as per-user filters (engine behavior is admin-global). So u-high
    # (min_score 90) is the only one filtered; the rest (60) all pass, including
    # u-calls-only (structure no longer filters).
    assert got == {"u-low", "u-calls-only", "u-strict"}
    assert written == 3
    payload = supabase_stub[0]["payload"]
    assert payload["symbol"] == "NVDA" and "components" in payload  # full envelope


async def test_fanout_regime_strictness_no_longer_filters(supabase_stub):
    # A stressed regime must NOT block a "strict" user any more — that filter was
    # removed and a leftover value must not silently drop alerts.
    env = readiness_env(score=95.0, structure="bull_put")
    await sw.fanout_alert(env, {"state": "backwardation", "calm": False})
    got = {r["user_id"] for r in supabase_stub}
    assert got == {"u-low", "u-high", "u-calls-only", "u-strict"}  # all pass min_score 95


async def test_fanout_respects_pinned_expiration(monkeypatch):
    inserts: list[dict] = []

    async def fake_select_many(table, select="*", filters=None, **kw):
        if table == "simmer_alerts":
            return []                       # no outstanding alert (dedup probe)
        return [{"user_id": "u1", "expiration": "2026-10-16"},   # other expiry
                {"user_id": "u2", "expiration": EXP}]

    async def fake_select_one(table, key, value, select):
        return {"min_score": 0}

    async def fake_insert(table, row):
        inserts.append(row)
        return True

    monkeypatch.setattr(supabase_admin, "select_many", fake_select_many)
    monkeypatch.setattr(supabase_admin, "_select_one", fake_select_one)
    monkeypatch.setattr(supabase_admin, "insert_unique", fake_insert)
    await sw.fanout_alert(readiness_env(score=80.0), {"calm": True, "state": "contango"})
    assert [r["user_id"] for r in inserts] == ["u2"]


# ── Settings enforcement (server-side, authoritative) ───────────────────────
def _client() -> TestClient:
    app = FastAPI()
    app.include_router(sroute.router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def auth_off(monkeypatch):
    monkeypatch.setattr(config, "_cached", Settings(auth_enabled=False))
    yield
    monkeypatch.setattr(config, "_cached", None)


def test_locked_gate_override_rejected_422(auth_off):
    c = _client()
    r = c.post("/simmer/settings",
               json={"gate_overrides": {"catalyst_lockout": False}})
    assert r.status_code == 422
    assert "locked" in r.json()["detail"]


def test_unknown_gate_override_rejected_422(auth_off):
    c = _client()
    r = c.post("/simmer/settings", json={"gate_overrides": {"made_up_gate": False}})
    assert r.status_code == 422


def test_toggleable_gate_override_accepted(auth_off):
    c = _client()
    r = c.post("/simmer/settings", json={"gate_overrides": {"squeeze_veto": False}})
    assert r.status_code == 200
    assert r.json()["settings"]["gate_overrides"] == {"squeeze_veto": False}


def test_short_delta_band_clamped_to_research_bounds(auth_off):
    c = _client()
    r = c.post("/simmer/settings",
               json={"short_delta_min": 0.05, "short_delta_max": 0.90})
    assert r.status_code == 200
    s = r.json()["settings"]
    assert s["short_delta_min"] == 0.15      # 0.05 is the measurably −EV region
    assert s["short_delta_max"] == 0.40


def test_invalid_structures_rejected(auth_off):
    c = _client()
    r = c.post("/simmer/settings", json={"structures_enabled": ["naked_put"]})
    assert r.status_code == 422


def test_sanitize_is_pure_and_reusable():
    out = sroute.sanitize_settings({"min_score": 150.0})
    assert out["min_score"] == 100.0
    with pytest.raises(HTTPException):
        sroute.sanitize_settings({"gate_overrides": {"liquidity": False}})


async def test_earnings_window_ready_names_do_alert(monkeypatch):
    # Product decision: an earnings-window name that genuinely reaches "ready"
    # (a consider+go run-up play) DOES fire an alert — the email/payload carry the
    # close-before-the-print label. A no-go read can't reach here (the engine caps
    # it below the ready band), so update_alert_state gates the safety.
    fired = {"n": 0}

    async def _fake_fanout(env, regime, done=None):
        fired["n"] += 1
        return 1

    monkeypatch.setattr(sw, "fanout_alert", _fake_fanout)
    monkeypatch.setattr(sw, "update_alert_state", lambda k, e, t: True)  # ready transition

    in_window = {"NVDA|X": {"symbol": "NVDA", "decision": "ready", "score": 85.0,
                            "earnings": {"in_window": True, "go": True}}}
    await sw.process_alerts(in_window, {"state": "contango"})
    assert fired["n"] == 1                      # earnings run-up play alerts

    no_window = {"MU|X": {"symbol": "MU", "decision": "ready", "score": 85.0}}
    await sw.process_alerts(no_window, {"state": "contango"})
    assert fired["n"] == 2                      # non-earnings name alerts too


async def test_outage_mid_fanout_stops_and_resumes_without_repeats(supabase_stub, monkeypatch):
    """The connection drops after the first user: stop there, then serve only the rest."""
    tried, sent, up = [], [], {"n": 1}

    async def _insert(table, row):
        tried.append(row["user_id"])
        if up["n"] <= 0:
            return None
        up["n"] -= 1
        sent.append(row["user_id"])
        return True
    monkeypatch.setattr(supabase_admin, "insert_unique", _insert)
    ready = {KEY: readiness_env(score=80.0, structure="bull_put")}
    await sw.process_alerts(ready, {})
    assert len(sent) == 1 and len(tried) == 2                                 # stopped at once
    await sw.process_alerts({KEY: readiness_env(score=68.0)}, {})             # not ready now
    assert len(tried) == 2
    up["n"] = 99
    for _ in range(3):
        await sw.process_alerts(ready, {})
    assert sorted(sent) == ["u-calls-only", "u-low", "u-strict"] and not sw._unsent_ready


async def test_one_refused_row_does_not_block_the_other_users(supabase_stub, monkeypatch):
    sent = []

    async def _insert(table, row):
        if row["user_id"] == "u-low":
            raise supabase_admin.RowRefused("bad row")
        sent.append(row["user_id"])
        return True
    monkeypatch.setattr(supabase_admin, "insert_unique", _insert)
    await sw.process_alerts({KEY: readiness_env(score=80.0, structure="bull_put")}, {})
    assert sorted(sent) == ["u-calls-only", "u-strict"] and not sw._unsent_ready


async def test_refused_row_email_does_not_promise_a_retry(monkeypatch):
    from app import emailer
    sent = []

    async def _refuse(table, row):
        supabase_admin.last_write_error = "insert simmer_alerts failed (409)"
        raise supabase_admin.RowRefused("bad row")

    async def _notify(subject, detail, **kw): sent.append(detail)
    monkeypatch.setattr(supabase_admin, "insert_unique", _refuse)
    monkeypatch.setattr(emailer, "notify_admin", _notify)
    assert await sw._place_alert({"symbol": "NVDA"}) is False
    assert "refused this one alert" in sent[0] and "Retried" not in sent[0]


async def test_outage_stops_the_whole_sweep_and_every_pick_still_alerts(supabase_stub, monkeypatch):
    monkeypatch.setattr(config, "_cached", Settings(supabase_url="https://x", supabase_service_key="k"))
    good, reads = supabase_admin.select_many, []

    async def _down(table, *a, **k): reads.append(table)
    results = {f"{s}|{EXP}": readiness_env(symbol=s, score=80.0) for s in ("AAA", "BBB", "CCC")}
    monkeypatch.setattr(supabase_admin, "select_many", _down)
    await sw.process_alerts(results, {})
    assert len(reads) == 1
    monkeypatch.setattr(supabase_admin, "select_many", good)
    await sw.process_alerts(results, {})
    assert len(supabase_stub) == 9 and not sw._unsent_ready                   # 3 picks x 3 users


@pytest.mark.parametrize("status,body,want", [
    (201, "", True), (409, '{"code":"23505"}', False), (503, "down", None), (401, "", None),
    (409, '{"code":"23503"}', "refused"), (400, "bad", "refused")])
async def test_insert_unique_tells_an_outage_from_a_bad_row(monkeypatch, status, body, want):
    import httpx
    monkeypatch.setattr(supabase_admin, "get_settings",
                        lambda: Settings(supabase_url="https://x.test", supabase_service_key="k"))
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(status, text=body))
    monkeypatch.setattr(supabase_admin.httpx, "AsyncClient", lambda **k: real(transport=transport))
    if want == "refused":
        with pytest.raises(supabase_admin.RowRefused):
            await supabase_admin.insert_unique("simmer_alerts", {})
    else:
        assert await supabase_admin.insert_unique("simmer_alerts", {}) is want


@pytest.mark.parametrize("how", ["read", "raise"])
@pytest.mark.parametrize("insert_fails_first", [True, False])
async def test_new_alert_survives_a_failed_watchlist_read(supabase_stub, monkeypatch, how,
                                                         insert_fails_first):
    """A short database outage, whichever call it hits, only delays the alert."""
    monkeypatch.setattr(config, "_cached", Settings(supabase_url="https://x", supabase_service_key="k"))
    good_read, good_insert = supabase_admin.select_many, supabase_admin.insert_unique

    async def _bad_read(table, *a, **k):
        if how == "raise":
            raise RuntimeError("down")

    async def _bad_insert(table, row): return None
    ready = {KEY: readiness_env(score=80.0, structure="bull_put")}
    if insert_fails_first:
        monkeypatch.setattr(supabase_admin, "insert_unique", _bad_insert)
        await sw.process_alerts(ready, {})
        monkeypatch.setattr(supabase_admin, "insert_unique", good_insert)
    monkeypatch.setattr(supabase_admin, "select_many", _bad_read)
    await sw.process_alerts(ready, {})
    monkeypatch.setattr(supabase_admin, "select_many", good_read)
    for _ in range(3):
        await sw.process_alerts(ready, {})
    assert sorted(r["user_id"] for r in supabase_stub) == ["u-calls-only", "u-low", "u-strict"]


async def test_no_endless_retry_without_a_database(supabase_stub, monkeypatch):
    monkeypatch.setattr(config, "_cached", Settings(supabase_url="", supabase_service_key=""))

    async def _none(*a, **k): return None
    monkeypatch.setattr(supabase_admin, "select_many", _none)
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})
    assert not sw._unsent_ready


async def test_failed_new_alert_is_dropped_once_the_pick_is_gone(supabase_stub, monkeypatch):
    async def _insert(table, row): return None
    monkeypatch.setattr(supabase_admin, "insert_unique", _insert)
    await sw.process_alerts({KEY: readiness_env(score=80.0)}, {})
    assert sw._unsent_ready
    await sw.process_alerts({KEY: readiness_env(score=80.0, vetoed=True)}, {})
    assert not sw._unsent_ready


# ── Feature A: exit alert (downgrade + replace) ─────────────────────────────
EXIT_BAND = THRESHOLD - 5.0     # ready − exit_margin


@pytest.fixture()
def exit_stub(monkeypatch):
    """One user holds a READY bull_put alert on NVDA. Collects deletes + inserts."""
    deletes: list[dict] = []
    inserts: list[dict] = []
    watch = monkeypatch.exit_watch = {"overrides": {}}

    async def fake_select_many(table, select="*", filters=None, **kw):
        if table == "simmer_watchlist":
            return [{"user_id": "u1", "overrides": watch["overrides"]}]
        assert table == "simmer_alerts"
        assert (filters or {}).get("state") == "eq.ready"
        return [{"id": "r1", "user_id": "u1", "structure": "bull_put"}]

    async def fake_update(table, filters, values):      # marked replaced, never deleted
        assert values.keys() == {"replaced_at"}
        deletes.append(filters["id"])
        return True

    async def fake_insert(table, row):
        inserts.append(row)
        return True

    async def fake_owner_check(rows):
        return lambda r: supabase_admin.has_rq_overlay(r) and watch.get("served", True)

    monkeypatch.setattr(sw.overnight, "owner_check", fake_owner_check)
    monkeypatch.setattr(supabase_admin, "select_many", fake_select_many)
    monkeypatch.setattr(supabase_admin, "update_rows", fake_update)
    monkeypatch.setattr(supabase_admin, "insert_unique", fake_insert)
    return deletes, inserts


async def test_exit_fires_on_score_drop_and_replaces(exit_stub):
    deletes, inserts = exit_stub
    env = readiness_env(score=60.0, structure="bull_put")   # decision=watch, below exit band
    n = await sw.fanout_exit_alert(env, EXIT_BAND)
    assert n == 1
    assert deletes == ["in.(r1)"] and inserts[0]["replaces"] == "r1"
    assert inserts[0]["state"] == "exit" and inserts[0]["user_id"] == "u1"
    assert "Dropped from ready" in inserts[0]["payload"]["exit"]["reason"]


async def test_exit_left_to_rq_when_the_user_has_the_overlay(exit_stub, monkeypatch):
    deletes, inserts = exit_stub
    monkeypatch.exit_watch["overrides"] = {"overnight": {"gap": -0.05}}
    env = readiness_env(score=60.0, structure="bull_put")
    assert await sw.fanout_exit_alert(env, EXIT_BAND) == 0
    assert deletes == [] and inserts == []
    # tagged RQ, but the overnight engine can't read it → the regular exit must fire
    monkeypatch.exit_watch["served"] = False
    assert await sw.fanout_exit_alert(env, EXIT_BAND) == 1


async def test_exit_waits_a_sweep_when_the_watchlist_read_fails(exit_stub, monkeypatch):
    deletes, inserts = exit_stub
    real = supabase_admin.select_many

    async def flaky(table, *a, **k):
        return None if table == "simmer_watchlist" else await real(table, *a, **k)
    monkeypatch.setattr(supabase_admin, "select_many", flaky)
    env = readiness_env(score=60.0, structure="bull_put")
    assert await sw.fanout_exit_alert(env, EXIT_BAND) is None and deletes == []


async def test_exit_fires_on_direction_reversal_even_while_ready(exit_stub):
    deletes, inserts = exit_stub
    env = readiness_env(score=80.0, structure="bear_call")   # still ready, but REVERSED
    n = await sw.fanout_exit_alert(env, EXIT_BAND)
    assert n == 1 and inserts[0]["state"] == "exit"
    assert "reversed" in inserts[0]["payload"]["exit"]["reason"].lower()


async def test_exit_noop_on_benign_same_side_repick(exit_stub):
    # bull_put → iron_condor while STILL ready is not wrong-way (the condor keeps
    # the put side). No exit — nagging a close here would be a false positive.
    deletes, inserts = exit_stub
    env = readiness_env(score=80.0, structure="iron_condor")
    n = await sw.fanout_exit_alert(env, EXIT_BAND)
    assert n == 0 and not deletes and not inserts


async def test_exit_noop_when_still_ready_same_structure(exit_stub):
    deletes, inserts = exit_stub
    env = readiness_env(score=80.0, structure="bull_put")    # unchanged ready pick
    n = await sw.fanout_exit_alert(env, EXIT_BAND)
    assert n == 0 and not deletes and not inserts


async def test_exit_noop_on_small_dip_inside_band(exit_stub):
    deletes, inserts = exit_stub
    env = readiness_env(score=67.0, structure="bull_put")    # 67 ∈ [65,70): anti-flap
    n = await sw.fanout_exit_alert(env, EXIT_BAND)
    assert n == 0 and not deletes and not inserts


async def test_exit_fires_on_veto(exit_stub):
    deletes, inserts = exit_stub
    env = readiness_env(vetoed=True)                          # structure None, score 0
    n = await sw.fanout_exit_alert(env, EXIT_BAND)
    assert n == 1 and inserts[0]["state"] == "exit"
    assert inserts[0]["payload"]["exit"]["reason"].startswith("Vetoed")


# ── Feature B: erosion repricer + chip confirm-window ───────────────────────
def _put_chain(short_mid: float, long_mid: float) -> list[dict]:
    """A two-leg put book at the fixture's strikes (94/90). Package credit_mid =
    short.mid − long.mid, so the caller dials the cost-to-close directly."""
    return [
        {"option_type": "put", "strike": 94.0, "bid": short_mid - 0.02, "ask": short_mid + 0.02},
        {"option_type": "put", "strike": 90.0, "bid": long_mid - 0.02, "ask": long_mid + 0.02},
    ]


def test_reprice_close_cost_vertical():
    cost = sw._reprice_close_cost(_put_chain(1.30, 0.26), "bull_put",
                                  {"short": 94.0, "long": 90.0})
    assert cost == pytest.approx(1.04)


def test_short_strike_breached_bull_put():
    assert sw._short_strike_breached("bull_put", {"short": 94.0, "long": 90.0}, 93.0) is True
    assert sw._short_strike_breached("bull_put", {"short": 94.0, "long": 90.0}, 95.0) is False


@pytest.fixture()
def erosion_stub(monkeypatch):
    """One open ready alert (entry credit 0.80). Drives the erosion pass with a
    controllable clock and a settable live book; collects payload updates."""
    sw.state.erosion_by_alert.clear()
    sw.state.chain_by_key.clear()
    updates: list[dict] = []
    clock = {"t": 1_000_000.0}
    book = {"chain": _put_chain(0.52, 0.26)}        # cost 0.26 (healthy, ratio 0.325)

    monkeypatch.setattr(sw.time, "time", lambda: clock["t"])

    async def fake_select_many(table, select="*", filters=None, **kw):
        assert table == "simmer_alerts"
        return [{"id": "a1", "payload": {"structure": "bull_put",
                                         "strikes": {"short": 94.0, "long": 90.0},
                                         "credit_mid": 0.80}}]

    async def fake_update(table, filters, patch):
        updates.append(patch["payload"].get("erosion"))
        return True

    monkeypatch.setattr(supabase_admin, "select_many", fake_select_many)
    monkeypatch.setattr(supabase_admin, "update_rows", fake_update)
    return clock, book, updates


async def _run_erosion(book, spot=100.0):
    key = f"NVDA|{EXP}"
    sw.state.chain_by_key[key] = book["chain"]
    env = {"symbol": "NVDA", "expiration": EXP, "spot": spot}
    await sw.update_erosion_chips({key: env})


async def test_erosion_flags_only_after_sustained_window(erosion_stub):
    clock, book, updates = erosion_stub
    book["chain"] = _put_chain(1.30, 0.26)          # cost 1.04 = 1.30× credit ≥ warn
    await _run_erosion(book)                          # t0: clock starts, not yet eroding
    assert updates == []                              # 0s < window → no chip
    clock["t"] += 601                                 # past the ~10-min window
    await _run_erosion(book)
    assert updates and updates[-1]["level"] == "eroding"
    assert updates[-1]["ratio"] == pytest.approx(1.3, abs=0.01)


async def test_erosion_clears_on_recovery(erosion_stub):
    clock, book, updates = erosion_stub
    book["chain"] = _put_chain(1.30, 0.26)            # eroding
    await _run_erosion(book)
    clock["t"] += 601
    await _run_erosion(book)
    assert updates[-1]["level"] == "eroding"
    book["chain"] = _put_chain(0.46, 0.26)            # cost 0.20 = 0.25× < clear → recovered
    clock["t"] += 601
    await _run_erosion(book)
    assert updates[-1] is None                        # chip cleared


async def test_erosion_deep_itm_immediate_regardless_of_window(erosion_stub):
    clock, book, updates = erosion_stub
    book["chain"] = _put_chain(0.52, 0.26)            # cost healthy, but...
    await _run_erosion(book, spot=93.0)               # spot breached the 94 short strike
    assert updates[-1]["level"] == "deep_itm" and updates[-1]["breached"] is True


async def test_erosion_stale_chip_cleared_after_restart(monkeypatch):
    # After a restart (erosion_by_alert empty) an alert whose payload still says
    # "deep_itm" but is now healthy must be WRITTEN back to clear — not left stale
    # because "none" happened to equal the in-memory default.
    sw.state.erosion_by_alert.clear()
    sw.state.chain_by_key.clear()
    updates: list = []

    async def fake_select_many(table, select="*", filters=None, **kw):
        return [{"id": "a1", "payload": {"structure": "bull_put",
                                         "strikes": {"short": 94.0, "long": 90.0},
                                         "credit_mid": 0.80,
                                         "erosion": {"level": "deep_itm"}}}]

    async def fake_update(table, filters, patch):
        updates.append(patch["payload"].get("erosion"))
        return True

    monkeypatch.setattr(supabase_admin, "select_many", fake_select_many)
    monkeypatch.setattr(supabase_admin, "update_rows", fake_update)
    key = f"NVDA|{EXP}"
    sw.state.chain_by_key[key] = _put_chain(0.52, 0.26)   # healthy, spot clear of strike
    await sw.update_erosion_chips({key: {"symbol": "NVDA", "expiration": EXP, "spot": 100.0}})
    assert updates and updates[-1] is None                # stale deep_itm cleared
