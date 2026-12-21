"""Path A settings (spec §12.3; reviewer rule 5: fail closed). No network."""
from __future__ import annotations

from datetime import time

import pytest

from app.path_a.contracts import EventType
from app.path_a.settings import (
    DEFAULTS, FAIL_CLOSED, PathASettings, load_settings, parse_settings,
)


def _closed(s: PathASettings) -> bool:
    return s.enabled is False and s.shadow is True and s.paper_enabled is False


def test_code_defaults_are_safe():
    s = PathASettings()
    assert _closed(s) and not s.acting
    assert s.cycle_min == 5 and s.premarket_start == time(4, 0)
    assert (s.max_concurrent_tickers, s.max_concurrent_llm) == (6, 3)
    assert s.daily_cost_cap_usd == 10.0
    assert (s.cost_low_frac, s.cost_normal_frac, s.cost_breaking_frac) == (0.7, 0.9, 1.0)
    assert s.research_backend == "gemini" and s.debounce_s == 60
    assert s.exit_plan.stop_pct == -0.35
    assert _closed(FAIL_CLOSED)


def test_full_valid_section():
    s, warn = parse_settings({
        "enabled": True, "shadow": False, "paper_enabled": True,
        "tickers": ["tsla", " nvda ", "TSLA"], "cycle_min": 10, "premarket_start": "04:30",
        "concurrency_tickers": 4, "concurrency_llm": 2, "daily_cost_cap_usd": 5,
        "cost_low_frac": 0.5, "cost_normal_frac": 0.8, "cost_breaking_frac": 1.0,
        "research_backend": "openai", "debounce_s": 90, "auto_off_losses": 4,
        "detector": {"move_x": 6, "debounce_min": 10, "min_shares_by_ticker": {"tsla": 500}},
        "decide": {"go_threshold": 75}, "risk": {"max_open_trades": 2},
        "exit_plan": {"tp_ladder": [[1.0, 0.25], [0.5, 0.5]], "stop_pct": -0.3},
        "playbooks": {"analyst": {"enabled": False, "max_hold_min": 20}},
        "plays": {"allow_0dte": True},
    })
    assert warn == []
    assert s.enabled and not s.shadow and s.paper_enabled and s.acting
    assert s.tickers == ("TSLA", "NVDA")
    assert s.cycle_min == 10 and s.premarket_start == time(4, 30)
    assert (s.max_concurrent_tickers, s.max_concurrent_llm) == (4, 2)
    assert s.daily_cost_cap_usd == 5.0 and isinstance(s.daily_cost_cap_usd, float)
    assert s.research_backend == "openai" and s.debounce_s == 90
    assert s.detector.move_x == 6.0 and s.detector.debounce_min == 10
    assert s.detector.min_shares_by_ticker == {"TSLA": 500}
    assert s.decide_settings()["go_threshold"] == 75
    assert s.risk_limits()["max_open_trades"] == 2
    assert s.exit_plan.tp_ladder == [(0.5, 0.5), (1.0, 0.25)] and s.exit_plan.stop_pct == -0.3
    assert s.playbooks == {EventType.ANALYST: {"enabled": False, "max_hold_min": 20}}
    assert s.plays == {"allow_0dte": True}


@pytest.mark.parametrize("raw", [None, "not json {", "[1, 2]", 42, ["enabled"]])
def test_unreadable_section_fails_closed(raw):
    s, warn = parse_settings(raw)
    assert s is FAIL_CLOSED and _closed(s)
    if raw is not None:
        assert warn


@pytest.mark.parametrize("key,val", [("enabled", "true"), ("shadow", 0),
                                     ("paper_enabled", "yes"), ("enabled", None)])
def test_a_bad_switch_closes_every_switch(key, val):
    raw = {"enabled": True, "shadow": False, "paper_enabled": True, key: val}
    s, warn = parse_settings(raw)
    assert _closed(s), (key, val)
    assert any(key in w for w in warn)


def test_json_string_section_is_read():
    s, _ = parse_settings('{"enabled": true, "tickers": ["AMD"]}')
    assert s.enabled and s.tickers == ("AMD",) and s.shadow


@pytest.mark.parametrize("key,val,exp", [
    ("cycle_min", 1, 5), ("cycle_min", 60, 10), ("max_concurrent_tickers", 0, 1),
    ("max_concurrent_llm", 99, 10), ("daily_cost_cap_usd", -5, 0.0),
    ("daily_cost_cap_usd", 1e9, 100.0), ("debounce_s", -1, 0), ("auto_off_losses", 0, 1),
    ("explain_timeout_s", 0.1, 5.0)])
def test_numbers_are_clamped(key, val, exp):
    s, warn = parse_settings({key: val})
    assert getattr(s, key) == exp and any("clamped" in w for w in warn)


@pytest.mark.parametrize("key,val", [("cycle_min", "5"), ("cycle_min", True),
                                     ("daily_cost_cap_usd", float("nan")),
                                     ("debounce_s", None)])
def test_wrong_number_types_fall_back(key, val):
    s, warn = parse_settings({key: val})
    assert getattr(s, key) == getattr(DEFAULTS, key) and warn


def test_times_validated_and_clamped():
    s, warn = parse_settings({"premarket_start": "03:00"})
    assert s.premarket_start == time(4, 0) and warn
    s, warn = parse_settings({"premarket_start": "4am"})
    assert s.premarket_start == time(4, 0) and warn
    s, warn = parse_settings({"tradier_quiet_start": "10:00", "tradier_quiet_end": "09:00"})
    assert (s.tradier_quiet_start, s.tradier_quiet_end) == (time(7, 0), time(9, 30))


def test_unknown_keys_are_ignored_with_a_warning():
    s, warn = parse_settings({"enabled": True, "turbo": 1, "detector": {"warp": 9},
                              "decide": {"nope": 1}, "exit_plan": {"x": 1},
                              "playbooks": {"alien": {}, "mna": {"zzz": 1}}})
    assert s.enabled
    for k in ("turbo", "detector.warp", "decide.nope", "exit_plan.x", "playbooks.alien",
              "playbooks.mna.zzz"):
        assert any(k in w for w in warn), k


def test_bad_nested_values_are_dropped():
    s, warn = parse_settings({
        "tickers": ["OK", 5, "bad ticker!", ""], "research_backend": "perplexity",
        "exit_plan": {"tp_ladder": [[0.5, 0.8], [1.0, 0.8]], "stop_pct": 0.2,
                      "max_hold_min": 0},
        "decide": {"go_threshold": "high"}, "detector": {"move_x": -1},
        "cost_low_frac": 0.95, "cost_normal_frac": 0.5})
    assert s.tickers == ("OK",)
    assert s.research_backend == "gemini"
    assert s.exit_plan == DEFAULTS.exit_plan
    assert "go_threshold" not in s.decide
    assert s.detector.move_x == DEFAULTS.detector.move_x
    assert (s.cost_low_frac, s.cost_normal_frac) == (0.7, 0.9)
    assert len(warn) >= 6


async def test_loader_reads_the_path_a_row():
    async def fetch():
        return [{"section": "path_a", "settings": {"enabled": True, "tickers": ["XYZ"]}}]
    res = await load_settings(fetch)
    assert res.ok and res.source == "db" and res.settings.enabled
    assert res.settings.tickers == ("XYZ",)


async def test_loader_no_row_gives_closed_defaults():
    async def fetch():
        return [{"section": "weights", "settings": {"enabled": True}}]
    res = await load_settings(fetch)
    assert res.ok and res.source == "no_row" and _closed(res.settings)


@pytest.mark.parametrize("behaviour", ["none", "raise", "not_list"])
async def test_loader_failure_fails_closed(behaviour):
    async def fetch():
        if behaviour == "raise":
            raise RuntimeError("boom")
        return None if behaviour == "none" else {"section": "path_a"}
    res = await load_settings(fetch)
    assert not res.ok and res.source == "error" and _closed(res.settings)


async def test_loader_invalid_row_fails_closed():
    async def fetch():
        return [{"section": "path_a", "settings": "{broken"}]
    res = await load_settings(fetch)
    assert _closed(res.settings) and res.warnings


def test_public_view_is_json_safe():
    import json
    json.dumps(parse_settings({"enabled": True, "tickers": ["A"]})[0].public())
