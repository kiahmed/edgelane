"""Company names from Tradier descriptions (listen/names.py)."""
from __future__ import annotations

import pytest

from app.path_a.listen.names import (CompanyNames, MoversWithNames, aliases_from_description,
                                      short_name, tradier_fetch)
from app.path_a.listen.service import company_for
from app.path_a.listen.x_verify import judge_user


@pytest.mark.parametrize("desc,short", [
    ("Rocket Lab Corp", "Rocket Lab"),
    ("Astera Labs, Inc. Common Stock", "Astera Labs"),
    ("CoreWeave, Inc. Class A Common Stock", "CoreWeave"),
    ("KLA Corporation", "KLA"),
])
def test_aliases_from_description(desc, short):
    a = aliases_from_description(desc)
    assert a[0] == short
    assert a[-1] == " ".join(desc.split())


@pytest.mark.parametrize("desc", ["Strategy Inc", "Target Corp", "Visa Inc Class A",
                                  "Gap Inc", "Alphabet Inc Class C", "Microsoft Corp"])
def test_one_word_everyday_names_keep_only_the_full_form(desc):
    a = aliases_from_description(desc)
    assert a == (" ".join(desc.split()),)
    assert short_name(desc).split()[0] in desc


@pytest.mark.parametrize("headline,ticker", [
    ("Acme Bank unveils new growth strategy", "MSTR"),
    ("Analyst lifts price target after study", "TGT"),
    ("New visa rules begin; startups fill the gap", "V"),
    ("New visa rules begin; startups fill the gap", "GAP"),
])
def test_everyday_words_do_not_route(headline, ticker):
    """Reviewer batch 3: a one-word name must not route ordinary headlines."""
    from datetime import datetime, timezone
    from app.path_a.listen.models import RawItem, Targets
    from app.path_a.listen.router import Router
    descs = {"MSTR": "Strategy Inc", "TGT": "Target Corp", "V": "Visa Inc Class A",
             "GAP": "Gap Inc"}
    r = Router()
    r.set_targets(Targets(symbols=frozenset(descs),
                          aliases={t: aliases_from_description(d) for t, d in descs.items()}))
    item = RawItem(platform="wire", item_key="w1", headline=headline,
                   heard_at=datetime(2026, 12, 22, 15, tzinfo=timezone.utc))
    assert ticker not in r.route(item)


@pytest.mark.parametrize("desc", ["STRATEGY INC", "TARGET CORP", "VISA INC", "GAP INC"])
def test_all_caps_descriptions_keep_only_the_full_form(desc):
    assert aliases_from_description(desc) == (desc,)


def test_all_caps_descriptions_do_not_route_or_confirm():
    from datetime import datetime, timezone
    from app.path_a.listen.models import RawItem, Targets
    from app.path_a.listen.router import Router
    descs = {"MSTR": "STRATEGY INC", "TGT": "TARGET CORP", "V": "VISA INC", "GAP": "GAP INC"}
    r = Router()
    r.set_targets(Targets(symbols=frozenset(descs),
                          aliases={t: aliases_from_description(d) for t, d in descs.items()}))
    for h in ("Acme Bank unveils new growth strategy", "Analyst lifts price target after study",
              "New visa rules begin; startups fill the gap"):
        item = RawItem(platform="wire", item_key=h, headline=h,
                       heard_at=datetime(2026, 12, 22, 15, tzinfo=timezone.utc))
        assert r.route(item) == []
    user = {"username": "growthguy", "name": "Growth Guy", "description": "Marketing strategy tips",
            "protected": False, "verified_type": "blue", "public_metrics": {"followers_count": 9000}}
    assert not judge_user(user, label="CEO", aliases=aliases_from_description("STRATEGY INC"),
                          ticker="MSTR")[0]


def test_marketing_impostor_is_not_mstr_ceo():
    user = {"username": "growthguy", "name": "Growth Guy",
            "description": "Marketing strategy tips", "protected": False,
            "verified_type": "blue", "public_metrics": {"followers_count": 9000}}
    ok, why = judge_user(user, label="CEO", aliases=aliases_from_description("Strategy Inc"),
                         ticker="MSTR")
    assert not ok


def test_cashtag_or_full_name_confirms_one_word_company():
    base = {"username": "x", "protected": False, "verified_type": "blue",
            "public_metrics": {"followers_count": 50_000}}
    al = aliases_from_description("Strategy Inc")
    assert judge_user({**base, "name": "Phong", "description": "Exec chairman $MSTR"},
                      label="executive", aliases=al, ticker="MSTR")[0]
    assert judge_user({**base, "name": "Phong", "description": "CEO at Strategy Inc"},
                      label="CEO", aliases=al, ticker="MSTR")[0]
    assert not judge_user({**base, "name": "Phong", "description": "I love strategy"},
                          label="CEO", aliases=al, ticker="MSTR")[0]


def test_display_name_stays_short():
    n = CompanyNames(None)
    n._names["MSTR"] = aliases_from_description("Strategy Inc")
    n._display["MSTR"] = short_name("Strategy Inc")
    assert company_for("MSTR", MoversWithNames(None, n)) == "Strategy"


def test_share_class_tail_after_dash():
    assert aliases_from_description("Alphabet Inc. - Class C Capital Stock") == ("Alphabet Inc.",)
    assert short_name("Alphabet Inc. - Class C Capital Stock") == "Alphabet"
    assert aliases_from_description("Rocket Lab Corp") == ("Rocket Lab", "Rocket Lab Corp")


def test_aliases_junk():
    assert aliases_from_description(None) == ()
    assert aliases_from_description("") == ()
    assert aliases_from_description("  ") == ()


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


async def test_refresh_batches_caches_and_retries():
    calls = []

    async def fetch(syms):
        calls.append(list(syms))
        return {"RKLB": {"description": "Rocket Lab Corp"}}

    clk = _Clock()
    n = CompanyNames(fetch, monotonic=clk)
    assert await n.refresh(["rklb", "ZZZZ", "*"]) == 1
    assert calls == [["RKLB", "ZZZZ"]]
    assert n.aliases("RKLB")[0] == "Rocket Lab"
    assert n.aliases("ZZZZ") == ()
    # cached: nothing due right away
    await n.refresh(["RKLB", "ZZZZ"])
    assert len(calls) == 1
    # a miss is retried after 15 min, a hit only after a day
    clk.t += 16 * 60
    await n.refresh(["RKLB", "ZZZZ"])
    assert calls[-1] == ["ZZZZ"]


async def test_fetch_failure_never_raises():
    async def boom(_):
        raise RuntimeError("down")

    n = CompanyNames(boom)
    assert await n.refresh(["RKLB"]) == 0
    assert n.aliases("RKLB") == ()


def test_movers_with_names_merges_and_company_for_uses_it():
    class M:
        def aliases_for(self, t):
            return ["Tesla"] if t == "TSLA" else []

    n = CompanyNames(None)
    n._names["RKLB"] = ("Rocket Lab", "Rocket Lab Corp")
    m = MoversWithNames(M(), n)
    assert m.aliases_for("TSLA") == ["Tesla"]
    assert m.aliases_for("RKLB") == ["Rocket Lab", "Rocket Lab Corp"]
    assert company_for("RKLB", m) == "Rocket Lab"
    assert MoversWithNames(None, n).aliases_for("RKLB")[0] == "Rocket Lab"


def test_ceo_row_confirms_with_tradier_name():
    """The gap this closes: RKLB is not in the built-in alias table, so without the
    Tradier name a real CEO row would be disabled as unconfirmable."""
    user = {"username": "Peter_J_Beck", "name": "Peter Beck",
            "description": "Founder & CEO of Rocket Lab", "protected": False,
            "verified_type": "blue", "public_metrics": {"followers_count": 400_000}}
    ok, _ = judge_user(user, label="CEO", aliases=("Rocket Lab", "Rocket Lab Corp"))
    assert ok
    bad, why = judge_user(user, label="CEO", aliases=())
    assert not bad and "confirm" in why


def test_tradier_fetch_adapter():
    assert tradier_fetch(None) is None
    assert tradier_fetch(object()) is None
