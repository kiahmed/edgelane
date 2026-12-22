"""listen/source_map.py: validation, free-first + grounded supplement, scheduler."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.path_a.listen import source_map as SM
from app.path_a.listen.models import SourceRow

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)

FREE = {"sources": [
    {"platform": "x", "handle": "@RocketLab", "label": "company", "confidence": 0.95},
    {"platform": "x", "handle": "https://x.com/Peter_J_Beck", "label": "CEO", "confidence": 0.9},
    {"platform": "x", "handle": "thesheetztweetz", "label": "reporter", "confidence": 0.8},
    {"platform": "x", "handle": "bad handle!", "confidence": 0.9},
    {"platform": "x", "handle": "averyveryverylonghandle", "confidence": 0.9},
    {"platform": "x", "handle": "lowconf", "confidence": 0.3},
    {"platform": "twitter", "handle": "rocketlab", "confidence": 0.6},
    {"platform": "wire", "handle": "businesswire", "confidence": 0.9},
    {"platform": "ir", "handle": "https://investors.rocketlabcorp.com/news", "confidence": 0.9},
    {"platform": "ir", "handle": "http://insecure.example.com/news", "confidence": 0.9},
    {"platform": "linkedin", "handle": "rocket-lab", "confidence": 0.9},
]}


def test_clean_sources_validates_dedupes_orders():
    rows = SM.clean_sources(FREE, "rklb", origin_note="t", now=NOW)
    keys = [(r["platform"], r["handle"]) for r in rows]
    assert keys == [("x", "rocketlab"), ("x", "peter_j_beck"), ("x", "thesheetztweetz"),
                    ("wire", "Business Wire"), ("ir", "https://investors.rocketlabcorp.com/news")]
    assert all(r["ticker"] == "RKLB" and r["built_at"] == NOW.isoformat() for r in rows)
    assert rows[0]["note"] == "t conf=0.95" and rows[0]["label"] == "company"


def test_clean_sources_caps_and_bad_shapes():
    many = {"sources": [{"platform": "x", "handle": f"h{i}", "confidence": 0.9}
                        for i in range(30)]}
    assert len(SM.clean_sources(many, "T", origin_note="t")) == SM.MAX_ROWS
    assert SM.clean_sources("nope", "T", origin_note="t") == []
    assert SM.clean_sources({"sources": [1, None]}, "T", origin_note="t") == []
    # missing confidence counts as 0.5 (kept)
    assert SM.clean_sources([{"platform": "x", "handle": "a"}], "T", origin_note="t")


def test_clean_helpers():
    assert SM.clean_x_handle("https://twitter.com/ElonMusk?lang=en") == "elonmusk"
    assert SM.clean_x_handle("x.com/home") is None
    assert SM.clean_wire("PR Newswire (Cision)") == "PR Newswire"
    assert SM.clean_wire("Some Regional Wire") == "Some Regional Wire"
    assert SM.clean_url("https://a.com/" + "x" * 400) is None


class FakeLLM:
    def __init__(self, free=None, free_err=None, grounded=None):
        self.free, self.free_err, self.grounded = free, free_err, grounded
        self.calls = []

    async def free_json(self, ticker, system, user, *, stage, priority="low", max_tokens=1200):
        self.calls.append(("free", ticker))
        return self.free, self.free_err, "nvidia/nemotron:free"

    async def grounded_json(self, ticker, prompt, extract_of, schema, *, stage, priority="low"):
        self.calls.append(("grounded", ticker))
        return self.grounded, None if self.grounded else "gemini error: x", 0.05, []


async def test_free_good_answer_no_supplement():
    llm = FakeLLM(free=FREE)
    res = await SM.build_source_map("RKLB", "Rocket Lab", llm, NOW)
    assert res.used == ["free"] and [c[0] for c in llm.calls] == ["free"]
    assert res.rows and res.cost_usd == 0


async def test_empty_free_answer_supplemented_by_grounded():
    g = {"sources": [{"platform": "x", "handle": "RocketLab", "confidence": 0.9},
                     {"platform": "wire", "handle": "Business Wire", "confidence": 0.8}]}
    llm = FakeLLM(free={"sources": []}, grounded=g)
    res = await SM.build_source_map("RKLB", "Rocket Lab", llm, NOW)
    assert res.used == ["free", "grounded"] and len(res.rows) == 2 and res.cost_usd == 0.05


async def test_low_confidence_free_merged_with_grounded():
    free = {"sources": [{"platform": "x", "handle": "rocketlab", "confidence": 0.6}]}
    g = {"sources": [{"platform": "x", "handle": "rocketlab", "confidence": 0.9},
                     {"platform": "x", "handle": "peter_j_beck", "confidence": 0.9}]}
    res = await SM.build_source_map("RKLB", "Rocket Lab", FakeLLM(free=free, grounded=g), NOW)
    assert [r["handle"] for r in res.rows] == ["rocketlab", "peter_j_beck"]


async def test_free_busy_and_grounded_fails():
    res = await SM.build_source_map("RKLB", "R", FakeLLM(free=None, free_err="free tier busy"),
                                    NOW)
    assert res.rows == [] and "free: free tier busy" in res.errors
    assert any(e.startswith("grounded:") for e in res.errors)


def rows(t, built, origin="auto"):
    return SourceRow(ticker=t, platform="x", handle=t.lower(), origin=origin, built_at=built)


def test_scheduler_due_rules_and_budget():
    clock = {"t": NOW}
    s = SM.SourceMapScheduler(max_per_hour=2, max_per_day=3, clock=lambda: clock["t"])
    srcs = [rows("AAA", NOW - timedelta(days=1)),            # fresh
            rows("BBB", NOW - timedelta(days=8)),            # stale
            rows("CCC", None),                               # unknown built_at
            rows("DDD", NOW, origin="manual")]               # manual only → still due
    due = s.due(["aaa", "BBB", "CCC", "DDD", "EEE"], srcs, 7)
    assert due == ["BBB", "CCC"]                             # budget 2/hour
    for t in due:
        s.record(t)
    assert s.due(["DDD", "EEE"], srcs, 7) == []              # hour budget spent
    clock["t"] = NOW + timedelta(hours=2)
    assert s.due(["DDD", "EEE"], srcs, 7) == ["DDD"]         # day budget: 1 left
    s.record("DDD")
    clock["t"] = NOW + timedelta(hours=3)
    assert s.budget() == 0


def test_scheduler_failed_attempt_waits_a_day():
    clock = {"t": NOW}
    s = SM.SourceMapScheduler(max_per_hour=10, max_per_day=50, clock=lambda: clock["t"])
    s.record("EEE")
    assert s.due(["EEE"], [], 7) == []
    clock["t"] = NOW + timedelta(hours=25)
    assert s.due(["EEE"], [], 7) == ["EEE"]


class FakeStore:
    def __init__(self, srcs):
        self.srcs, self.inserted, self.marked = srcs, [], []

    async def sources(self, **kw):
        return self.srcs

    async def upsert_auto_sources(self, rs):
        self.inserted += list(rs)
        return len(rs)

    async def mark_source_built(self, t, iso):
        self.marked.append(t)
        return True


async def test_refresh_builds_and_stores():
    s = SM.SourceMapScheduler(clock=lambda: NOW)
    store = FakeStore([])
    out = await s.refresh(["RKLB"], store, FakeLLM(free=FREE), {"RKLB": "Rocket Lab"}, 7)
    assert out["built"] == ["RKLB"] and out["rows"] == 5 and store.marked == ["RKLB"]
    assert {r["handle"] for r in store.inserted} >= {"rocketlab", "peter_j_beck"}


async def test_refresh_store_down():
    class Down(FakeStore):
        async def sources(self, **kw):
            return None

    out = await SM.SourceMapScheduler(clock=lambda: NOW).refresh(
        ["RKLB"], Down([]), FakeLLM(free=FREE), {}, 7)
    assert out["errors"] == {"_": "sources read failed"}
