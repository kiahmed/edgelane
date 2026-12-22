"""listen/router.py: symbols, X handles, alias matching, index guard."""
from __future__ import annotations

from datetime import datetime, timezone

from app.path_a.listen.models import RawItem, Targets
from app.path_a.listen.router import Router

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)


def it(platform="wire", headline="", text="", symbols=(), author=None):
    return RawItem(platform=platform, item_key="k", headline=headline, heard_at=NOW,
                   text=text, symbols=tuple(symbols), author=author)


T = Targets(symbols=frozenset({"RKLB", "TSLA", "META", "SPY"}),
            x_handles={"@Peter_J_Beck": frozenset({"RKLB"}), "elonmusk": frozenset({"TSLA", "XYZ"})},
            aliases={"RKLB": ("Rocket Lab",), "TSLA": ("Tesla",), "META": ("Meta Platforms", "Meta"),
                     "SPY": ("S&P 500",), "NVDA": ("Nvidia",)})


def test_symbols_intersect_watched():
    r = Router(T)
    assert r.route(it("benzinga", "x", symbols=("rklb", "AAPL"))) == ["RKLB"]


def test_x_author_maps_case_insensitive_and_only_watched():
    r = Router(T)
    assert r.route(it("x", "post", author="peter_j_beck")) == ["RKLB"]
    assert r.route(it("x", "post", author="@ElonMusk")) == ["TSLA"]
    assert r.route(it("x", "post", author="nobody")) == []


def test_alias_match_whole_words_for_wires():
    r = Router(T)
    assert r.route(it("wire", "Rocket Lab Announces Neutron Launch Date")) == ["RKLB"]
    assert r.route(it("edgar", "8-K", text="Tesla, Inc. current report")) == ["TSLA"]
    assert r.route(it("wire", "Rocket Laboratory news")) == []


def test_common_word_alias_needs_exact_case():
    r = Router(T)
    assert r.route(it("wire", "Meta Platforms to buy startup")) == ["META"]
    assert r.route(it("wire", "Meta unveils glasses")) == ["META"]
    assert r.route(it("wire", "the meta narrative of markets")) == []


def test_index_never_by_alias_and_unwatched_alias_ignored():
    r = Router(T)
    assert r.route(it("wire", "S&P 500 hits record")) == []
    assert r.route(it("benzinga", "x", symbols=("SPY",))) == ["SPY"]
    assert r.route(it("wire", "Nvidia earnings")) == []


def test_explicit_symbols_skip_alias_match():
    r = Router(T)
    assert r.route(it("wire", "Tesla supplier news", symbols=("RKLB",))) == ["RKLB"]


def test_benzinga_without_symbols_not_alias_matched():
    r = Router(T)
    assert r.route(it("benzinga", "Tesla shares rise")) == []


def test_set_targets_replaces_and_bad_targets_kept_old():
    r = Router(T)
    r.set_targets(Targets(symbols=frozenset({"TSLA"}), aliases={"TSLA": ("Tesla",)}))
    assert r.route(it("wire", "Rocket Lab and Tesla deal")) == ["TSLA"]
    r.set_targets(None)  # type: ignore[arg-type]
    assert r.route(it("wire", "Tesla deal")) == ["TSLA"]


def test_route_never_raises():
    r = Router(T)
    assert r.route(None) == []  # type: ignore[arg-type]
