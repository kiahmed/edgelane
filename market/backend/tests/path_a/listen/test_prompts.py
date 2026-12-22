"""listen/prompts.py: compact, versioned, carries the item and story."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.path_a.listen import prompts as P
from app.path_a.listen.models import RawItem, StoryLine

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
ITEM = RawItem(platform="x", item_key="x-1", headline="Neutron first launch set for March",
               heard_at=NOW, published_at=NOW - timedelta(minutes=2), author="peter_j_beck",
               text="Neutron first launch set for March. " + "word " * 500)


def story(n=1, live=True):
    return [StoryLine(at=NOW - timedelta(minutes=30 - i), platform="benzinga",
                      gist=f"line {i}", direction="up", materiality=0.7, item_id=str(i),
                      live=live) for i in range(n)]


def test_version():
    assert P.PROMPT_VERSION.startswith("listen-v")


def test_judge_prompt_contents_and_size():
    system, user = P.judge_prompt("RKLB", "Rocket Lab", ITEM, story(2), NOW)
    assert "RKLB (Rocket Lab)" in user and "peter_j_beck" in user and "line 1" in user
    assert "10:00 ET" in user and "is_new" in user and "materiality" in user
    assert len(user) < 4500 and "JSON" in system


def test_story_capped_and_spent_marked():
    _, user = P.judge_prompt("RKLB", "Rocket Lab", ITEM, story(30, live=False), NOW)
    assert user.count("[spent]") == P.MAX_STORY_LINES
    assert "line 29" in user and "line 18" in user and "line 17" not in user


def test_empty_story():
    _, user = P.judge_prompt("RKLB", "", ITEM, [], NOW)
    assert "(nothing yet today)" in user and "RKLB (RKLB)" in user


def test_verdict_prompt_has_related():
    rel = [RawItem(platform="benzinga", item_key=f"b{i}", headline=f"related {i}", heard_at=NOW)
           for i in reversed(range(10))]                    # newest first, as the analyst passes
    _, user = P.verdict_prompt("RKLB", "Rocket Lab", ITEM, story(1), rel, NOW)
    assert "related 9" in user and "related 3" not in user     # newest 6 only (review LOW 9)
    assert "Item to judge" in user


def test_why_and_source_map_prompts():
    w = P.why_prompt("RKLB", "Rocket Lab", "up 4% in 5 min", NOW - timedelta(minutes=20), NOW)
    assert "AFTER 2026-12-22 09:40 ET" in w
    s, u = P.source_map_free_prompt("RKLB", "Rocket Lab")
    assert "X (Twitter)" in u and '"sources"' in u and "never invent" in s
    assert "Links:" in P.source_map_extract_prompt("note", [("https://a.b/c", "t")])
