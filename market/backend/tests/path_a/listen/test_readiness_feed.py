"""Readiness reads the listeners' day signal (spec §18.17): the mapping onto the
research fields the readiness engine already consumes, and the gate effect."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.path_a.listen import readiness_feed as rf

NOW = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)     # 11:00 ET


def row(outcome="pending", direction="up", materiality=0.7, verdict_ok=True,
        heard=None, decided=None, tier=None, gist="gist"):
    heard = heard or (NOW - timedelta(minutes=10))
    steps = [{"name": "verdict", "ok": verdict_ok}]
    if outcome == "would_trade":
        steps.append({"name": "decision", "ok": True,
                      "at": (decided or heard).isoformat(), "data": {"tier": tier}})
    return {"id": f"{outcome}-{direction}-{heard.isoformat()}", "outcome": outcome,
            "direction": direction, "heard_at": heard.isoformat(), "steps": steps,
            "verdict": {"direction": direction, "materiality": materiality, "gist": gist}}


def test_failed_read_is_unknown_not_zero():
    s = rf.day_signal(None, NOW)
    assert s["state"] == "unknown" and s["sentiment"] is None and s["items_n"] is None
    u = rf.research_updates(s)
    assert u["sentiment_score"] is None and u["velocity_tier"] is None
    assert u["sentiment_horizon_days"] == rf.UNDATED


def test_quiet_day_is_a_real_zero():
    s = rf.day_signal([row(outcome="weak", verdict_ok=False),
                       row(outcome="dropped", verdict_ok=False)], NOW)
    assert s["state"] == "none" and s["sentiment"] == 0.0 and s["items_n"] == 0
    assert s["velocity_tier"] == "none" and s["velocity_p"] == 1.0
    assert s["horizon_days"] == rf.UNDATED


def test_confirmed_down_move_weighs_most_and_is_a_fresh_burst():
    rows = [row(outcome="unconfirmed", direction="up", materiality=0.6),
            row(outcome="would_trade", direction="down", materiality=0.8,
                decided=NOW - timedelta(minutes=5), tier="strong")]
    s = rf.day_signal(rows, NOW)
    # (0.5·0.6·+1 + 2.0·0.8·−1) / 2.5 = −0.52
    assert s["sentiment"] == pytest.approx(-0.52)
    assert s["confirmed"] is True and s["tier"] == "strong"
    assert s["state"] == "mixed"
    assert s["velocity_tier"] == "alert" and s["velocity_p"] == 0.0
    assert s["horizon_days"] == 1 and s["items_n"] == 2


def test_old_confirmation_decays_to_warn():
    s = rf.day_signal([row(outcome="would_trade", direction="down",
                           decided=NOW - timedelta(minutes=rf.BURST_MIN + 5))], NOW)
    assert s["confirmed"] and s["velocity_tier"] == "warn" and s["velocity_p"] == rf.WARN_P
    assert s["state"] == "material_down"


def test_material_unconfirmed_only():
    s = rf.day_signal([row(outcome="unconfirmed", direction="down", materiality=0.6)], NOW)
    assert s["state"] == "unconfirmed" and not s["confirmed"]
    assert s["sentiment"] == pytest.approx(-0.6)
    assert s["velocity_tier"] == "warn"


def test_pending_material_up():
    s = rf.day_signal([row(outcome="pending", direction="up", materiality=None)], NOW)
    assert s["state"] == "material_up"
    assert s["sentiment"] == pytest.approx(rf.DEFAULT_MATERIALITY)


async def test_signal_for_reads_today_et_and_never_raises():
    seen = []

    async def reader(sym, day):
        seen.append((sym, day))
        return [row(outcome="would_trade", direction="up",
                    decided=NOW - timedelta(minutes=1))]
    s = await rf.signal_for("nvda", reader=reader, now=NOW)
    assert seen == [("NVDA", date(2026, 12, 22))]
    assert s["state"] == "material_up" and s["velocity_tier"] == "alert"

    async def boom(sym, day):
        raise RuntimeError("down")
    s = await rf.signal_for("NVDA", reader=boom, now=NOW)
    assert s["state"] == "unknown"


def test_engine_gate_effect_of_the_mapping():
    """The readiness engine, unchanged, reacts to the mapped fields: a fresh
    confirmed down move suppresses (burst) and vetoes the put side."""
    from app import simmer_config, simmer_engine as se

    cfg = simmer_config.resolved("NVDA")
    sig = rf.day_signal([row(outcome="would_trade", direction="down", materiality=0.9,
                             decided=NOW - timedelta(minutes=2))], NOW)
    u = rf.research_updates(sig)
    research = {"sentiment": {"score": u["sentiment_score"],
                              "horizon_days": u["sentiment_horizon_days"],
                              "velocity_p": u["velocity_p"]},
                "earnings_inside_tenor": False}
    ctx = {"research": research, "dte": 3, "rule": {}}
    val, detail = se._component_sentiment({"structure": "bull_put"}, ctx, cfg)
    assert detail["adverse"] is True and detail.get("velocity_burst") is True
    assert val < 0.5
    assert u["sentiment_score"] <= float(cfg["sentiment"]["negative_veto"])

    quiet = rf.research_updates(rf.day_signal([], NOW))
    ctx["research"]["sentiment"] = {"score": quiet["sentiment_score"],
                                    "horizon_days": quiet["sentiment_horizon_days"],
                                    "velocity_p": quiet["velocity_p"]}
    val, detail = se._component_sentiment({"structure": "bull_put"}, ctx, cfg)
    assert val == 1.0 and not detail.get("velocity_burst")


def test_public_news_payload_carries_the_readiness_signal_without_text():
    from app.path_a.listen import public_api as pa
    rows = [row(outcome="would_trade", direction="down", materiality=0.8,
                decided=NOW - timedelta(minutes=3), tier="stock_only")]
    for r in rows:
        r["day"] = "2026-12-22"
        r["headline"] = "THIRD-PARTY HEADLINE TEXT"
    body = pa.build_payload("NVDA", date(2026, 12, 22), "listening", None, rows, [])
    sig = body["signal"]
    assert set(sig) == {"state", "sentiment", "materiality", "confirmed", "tier", "items_n"}
    assert sig["state"] == "material_down" and sig["confirmed"] is True
    assert sig["tier"] == "stock_only" and sig["sentiment"] == pytest.approx(-0.8)
    assert "THIRD-PARTY" not in repr(body)


# ───────────────────────── one-shot alert, not listening yet, paper line ──

@pytest.fixture(autouse=True)
def _no_attached_service(monkeypatch):
    monkeypatch.setattr(rf, "_svc", None)
    rf._cache.clear()


def test_alert_is_one_shot_per_confirmed_item():
    rows = [row(outcome="would_trade", direction="down", decided=NOW - timedelta(minutes=2))]
    sig = rf.day_signal(rows, NOW)
    assert sig["velocity_tier"] == "alert" and sig["alert_id"] == rows[0]["id"]
    first = rf.research_updates(sig)                       # nothing fired yet → fires
    assert first["velocity_tier"] == "alert" and first["velocity_p"] == rf.ALERT_P
    assert first["velocity_alert_id"] == rows[0]["id"]
    again = rf.research_updates(sig, fired_id=first["velocity_alert_id"])
    # only the tier (the TTL invalidator) is one-shot: suppression lasts the burst
    assert again["velocity_tier"] == "warn" and again["velocity_p"] == rf.ALERT_P
    assert again["velocity_alert_id"] == rows[0]["id"]     # carried, never re-fires
    # a newer confirmed move fires once
    rows.append(row(outcome="would_trade", direction="down", heard=NOW - timedelta(minutes=1),
                    decided=NOW - timedelta(seconds=20)))
    sig2 = rf.day_signal(rows, NOW)
    new = rf.research_updates(sig2, fired_id=rows[0]["id"])
    assert new["velocity_tier"] == "alert" and new["velocity_alert_id"] == rows[1]["id"]
    # a quiet read keeps the last fired id (so the move can't fire twice later)
    quiet = rf.research_updates(rf.day_signal([], NOW), fired_id=rows[1]["id"])
    assert quiet["velocity_tier"] == "none" and quiet["velocity_alert_id"] == rows[1]["id"]
    assert "velocity_alert_id" not in rf.research_updates(rf.day_signal([], NOW))


class _S:
    def __init__(self, enabled=True, start="07:00", end="16:00"):
        self.enabled, self.listen_start, self.listen_end = enabled, start, end


class _Svc:
    def __init__(self, **kw):
        self.settings = _S(**kw)
        self.parts = None
        self.excluded = frozenset({"TSLA"})
        self.tickers = {"NVDA": "NVIDIA"}
        self.on_demand = {}


def test_not_listening_before_the_window_on_closed_days_and_off():
    tue_0630 = datetime(2026, 12, 22, 11, 30, tzinfo=timezone.utc)    # 06:30 ET
    tue_0700 = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)     # 07:00 ET
    tue_1700 = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)     # 17:00 ET
    sat_1100 = datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc)
    assert rf.listening_started(tue_0630) is False
    assert rf.listening_started(tue_0700) is True
    assert rf.listening_started(tue_1700) is True       # the day was listened to
    assert rf.listening_started(sat_1100) is False
    svc = _Svc()
    assert rf.listening_started(NOW, svc, "NVDA") is True
    assert rf.listening_started(NOW, svc, "TSLA") is False             # excluded
    assert rf.listening_started(NOW, svc, "AMD") is False              # not watched
    assert rf.listening_started(NOW, _Svc(enabled=False), "NVDA") is False
    assert rf.listening_started(datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc),
                                _Svc(start="08:30"), "NVDA") is False  # 08:00 ET
    u = rf.research_updates(rf.not_listening())
    assert u["sentiment_score"] is None and u["sentiment_n"] is None
    assert u["velocity_p"] is None and u["sentiment_horizon_days"] == rf.UNDATED


async def test_signal_for_before_the_window_reads_nothing_and_is_no_data():
    seen = []

    async def reader(sym, day):
        seen.append(sym)
        return []
    early = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)        # 06:00 ET
    s = await rf.signal_for("NVDA", reader=reader, now=early)
    assert s["state"] == "not_listening" and s["sentiment"] is None and seen == []
    s = await rf.signal_for("NVDA", reader=reader, now=NOW)            # after 07:00
    assert s["state"] == "none" and s["sentiment"] == 0.0 and seen == ["NVDA"]
    s = await rf.signal_for("NVDA", reader=reader, now=NOW, listening=lambda now: False)
    assert s["state"] == "not_listening"


def test_engine_counts_no_news_quality_before_the_window():
    """Data quality: "no news data" (None) before 07:00, a real 0.0 after."""
    from app import simmer_engine as se
    import inspect
    src = inspect.getsource(se)
    assert 'news_q = 1.0 if _num(_sent.get("score")) is not None else 0.0' in src
    assert rf.research_updates(rf.not_listening())["sentiment_score"] is None
    assert rf.research_updates(rf.day_signal([], NOW))["sentiment_score"] == 0.0


def _paper_row(data):
    r = row(outcome="would_trade", direction="down", decided=NOW - timedelta(minutes=3))
    r["day"] = "2026-12-22"
    r["steps"].append({"name": "paper", "ok": bool(data.get("booked")), "data": data})
    return r


def test_public_watch_result_paper_line():
    from app.path_a.listen import public_api as pa
    contract = {"symbol": "NVDA261224P00134000", "expiration": "2026-12-24", "strike": 134.0,
                "side": "put", "bid": 1.0, "ask": 1.1}
    booked = _paper_row({"booked": 3, "entry": 1.1, "contract": contract, "trades": ["t1"],
                         "exits": ["SL 25% / TP 40%"]})
    body = pa.build_payload("NVDA", date(2026, 12, 22), "listening", None, [booked], [], now=NOW)
    p = body["watch_result"]["paper"]
    assert p == {"booked": True, "contract": "134P Dec 24", "entry": 1.1, "reason": None}
    assert "t1" not in repr(body) and "SL 25%" not in repr(body)   # no trade ids / user exits

    spread = _paper_row({"booked": 0, "reason": "spread 22.0% > 15%", "contract": contract})
    p = pa.build_payload("NVDA", date(2026, 12, 22), "listening", None, [spread], [],
                         now=NOW)["watch_result"]["paper"]
    assert p == {"booked": False, "contract": "134P Dec 24", "entry": None,
                 "reason": "the option spread was too wide"}
    users = _paper_row({"booked": 0, "reason": "no watchlist user holds NVDA"})
    p = pa.build_payload("NVDA", date(2026, 12, 22), "listening", None, [users], [],
                         now=NOW)["watch_result"]["paper"]
    assert p["reason"] == "not booked" and p["contract"] is None       # no user data
    plain_fire = _paper_row({})
    plain_fire["steps"] = [s for s in plain_fire["steps"] if s["name"] != "paper"]
    body = pa.build_payload("NVDA", date(2026, 12, 22), "listening", None, [plain_fire], [],
                            now=NOW)
    assert body["watch_result"]["paper"] is None
    assert pa.contract_label({"strike": 132.5, "side": "call", "expiration": "2027-01-02"}) \
        == "132.5C Jan 2"


def test_public_signal_not_listening_before_the_window():
    from app.path_a.listen import public_api as pa
    early = datetime(2026, 12, 22, 11, 0, tzinfo=timezone.utc)        # 06:00 ET
    sig = pa.build_payload("NVDA", date(2026, 12, 22), "closed", None, [], [],
                           now=early)["signal"]
    assert sig["state"] == "not_listening" and sig["sentiment"] is None
    late = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)         # 17:00 ET
    sig = pa.build_payload("NVDA", date(2026, 12, 22), "closed", None, [], [],
                           now=late)["signal"]
    assert sig["state"] == "none" and sig["sentiment"] == 0.0
    sig = pa.build_payload("NVDA", date(2026, 12, 22), "not_watched", None, [], [],
                           now=NOW)["signal"]
    assert sig["state"] == "not_listening"


def test_a_move_that_fired_before_the_ids_were_one_spelling_does_not_fire_again():
    # The research cache kept the id as the database spells it (dashes); the day signal
    # now gives it as the app does. The same move must still read "already fired".
    from app.path_a.listen.readiness_feed import research_updates
    sig = {"velocity_p": 0.0, "velocity_tier": "alert", "sentiment": -0.5, "items_n": 1,
           "alert_id": "4169cf407b325356915c788c98ce9e2b"}
    out = research_updates(sig, "4169cf40-7b32-5356-915c-788c98ce9e2b")
    assert out["velocity_tier"] == "warn"
    assert out["velocity_alert_id"] == "4169cf407b325356915c788c98ce9e2b"
    # another move fires once, as before
    out = research_updates(sig, "0658bcc2-133e-54ab-a84b-03120f313666")
    assert out["velocity_tier"] == "alert" and out["velocity_alert_id"] == sig["alert_id"]
