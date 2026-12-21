"""Path A prompts (spec §7.3, §7.5) — wording contracts, schemas, registry."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.path_a.contracts import EventType, NewsItem, Source
from app.path_a.prompts import (DIGEST_V1, EXPLAIN_SCHEMA, EXPLAIN_V1, ET, PROBE_V1,
                                PROMPTS, DigestCtx, ExplainCtx, ProbeCtx, day_label,
                                et_stamp, gemini_schema, get_prompt, move_line,
                                openai_schema)

NOW = datetime(2026, 12, 21, 13, 45, tzinfo=timezone.utc)          # 08:45 ET Monday
WS = datetime(2026, 12, 21, 8, 30, tzinfo=ET)


def _ctx(move="TSLA moved +4.1 % in 6 minutes at 07:42 ET (pre-market)."):
    return ExplainCtx(ticker="TSLA", move_desc=move, window_start=WS, now=NOW)


def test_date_helpers_convert_to_et():
    assert day_label(NOW) == "Monday 2026-12-21"
    assert et_stamp(NOW) == "2026-12-21 08:45 ET"
    assert et_stamp(datetime(2026, 7, 1, 13, 30, tzinfo=timezone.utc)) == "2026-07-01 09:30 ET"


def test_move_line_is_one_prose_line_written_by_code():
    s = move_line("TSLA", 4.123, 6, datetime(2026, 12, 21, 12, 42, tzinfo=timezone.utc),
                  rel_volume=3.24, session="premarket")
    assert s == "TSLA moved +4.1 % in 6 minutes at 07:42 ET (pre-market), on 3.2× its normal volume."
    assert "\n" not in s
    assert move_line("X", -3.0, 1, NOW).startswith("X moved -3.0 % in 1 minute at 08:45 ET")


def test_explain_grounded_applies_lessons():
    p = EXPLAIN_V1.grounded(_ctx())
    assert "Today is Monday 2026-12-21" in p                      # date anchor
    assert "PUBLISHED AFTER 2026-12-21 08:30 ET" in p              # explicit window
    assert "URL | publisher | publish time" in p                   # each source dated
    assert "verbatim quote" in p
    assert "NOTHING NEW" in p and "valid, expected answer" in p    # nothing new is fine
    assert "≤ 12 words" in p                                       # concrete cause
    assert "TSLA moved +4.1 % in 6 minutes" in p                   # numbers passed as prose
    assert "do not recompute" in p                                 # no LLM math
    assert "Do NOT assume a move mean-reverts" in p


def test_explain_extract_is_second_call_over_the_note():
    p = EXPLAIN_V1.extract("CAUSE: FDA approval\nhttps://x.test | Reuters | unknown | q", _ctx())
    assert p.endswith("NOTE:\nCAUSE: FDA approval\nhttps://x.test | Reuters | unknown | q")
    assert "never empty" in p and "nothing_found=true" in p
    assert "Do not invent sources" in p
    for et in EventType:
        assert et.value in p


def test_digest_sends_all_headlines_together_with_times():
    items = [
        NewsItem("NVDA", EventType.ANALYST, "Firm lifts target", datetime(2026, 12, 21, 7, 5, tzinfo=ET),
                 "up", 1, 1, 1, [Source("https://a.test", "Wire", None, "")]),
        NewsItem("NVDA", EventType.OTHER, "Old recap", None, "none", 1, 1, 1),
    ]
    p = DIGEST_V1.extract(DigestCtx("NVDA", items, WS, NOW, facts_line="pre-market +2.0 %"))
    assert "[1] 2026-12-21 07:05 ET · Wire · Firm lifts target" in p
    assert "[2] time unknown ·  · Old recap" in p
    assert "ONE story" in p and "nothing_material=true" in p
    assert "pre-market +2.0 %" in p
    assert DIGEST_V1.grounded is None


def test_probe_prompt_names_entity_and_window():
    p = PROBE_V1.grounded(ProbeCtx("TSLA", "Elon Musk (@elonmusk, CEO)", WS, NOW))
    assert "Since 2026-12-21 08:30 ET, did Elon Musk (@elonmusk, CEO)" in p
    assert "x.com" in p and "NOTHING NEW" in p


def test_schemas_adapt_per_provider_without_mutating_source():
    g = gemini_schema(EXPLAIN_SCHEMA)
    o = openai_schema(EXPLAIN_SCHEMA)
    assert g["propertyOrdering"][0] == "nothing_found"
    assert g["properties"]["sources"]["items"]["propertyOrdering"] == [
        "url", "publisher", "published_at", "quote"]
    assert o["additionalProperties"] is False
    assert o["properties"]["sources"]["items"]["additionalProperties"] is False
    assert set(o["required"]) == set(EXPLAIN_SCHEMA["properties"])
    assert "propertyOrdering" not in EXPLAIN_SCHEMA
    assert "additionalProperties" not in EXPLAIN_SCHEMA
    assert EXPLAIN_SCHEMA["properties"]["event_type"]["enum"] == [e.value for e in EventType]


def test_registry_versions():
    assert set(PROMPTS) == {"explain_v1", "digest_v1", "probe_v1"}
    assert get_prompt("explain_v1") is EXPLAIN_V1
    with pytest.raises(KeyError, match="known"):
        get_prompt("explain_v9")
