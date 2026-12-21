"""Path A movers map — P1 minimal alias matching (spec §6, §9)."""
from __future__ import annotations

from app.path_a.movers_map import MoversMap, load_movers_map


def test_builtin_matches_company_names_on_word_boundaries():
    m = MoversMap.builtin()
    assert m.match_text("Tesla recalls 200,000 vehicles") == {"TSLA"}
    assert m.match_text("TESLA shares slide") == {"TSLA"}
    assert m.match_text("Teslas everywhere") == set()          # not a whole word
    assert m.match_text("Nvidia and Microsoft sign deal") == {"NVDA", "MSFT"}
    assert m.lookup_company("Super Micro Computer Inc.") == {"SMCI"}


def test_case_sensitive_alias_for_common_word():
    m = MoversMap.builtin()
    assert m.match_text("Meta unveils new glasses") == {"META"}
    assert m.match_text("a meta analysis of drug trials") == set()


def test_from_setup_rows_universe_and_extra_names():
    rows = [{"ticker": "TSLA"}, {"ticker": "NVDA", "enabled": False},
            {"ticker": "SPY", "index_data": True}, {"ticker": "SPX", "blocked": True},
            {"ticker": "ACME", "name": "Acme Robotics", "aliases": ["Acme Corp"]},
            {"ticker": "bad ticker!"}]
    m = MoversMap.from_setup_rows(rows)
    assert m.tickers == {"TSLA", "ACME"}
    assert m.match_text("Nvidia rallies") == set()             # not in this universe
    assert m.match_text("Acme Robotics wins contract") == {"ACME"}
    assert m.lookup_company("Acme Corp") == {"ACME"}


def test_index_symbols_never_alias_matched_and_user_edits():
    m = MoversMap({"SPY": ["market"], "PLTR": ["Palantir"]})
    assert m.match_text("the market fell") == set()
    m.add_aliases("PLTR", ["Karp"])
    assert m.match_text("Karp says") == {"PLTR"}
    assert "Karp" in m.aliases_for("PLTR")


async def test_load_falls_back_to_builtin():
    async def boom():
        raise RuntimeError("down")

    async def none():
        return None

    for reader in (boom, none):
        m = await load_movers_map(reader)
        assert "TSLA" in m.tickers
