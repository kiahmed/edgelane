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
    # a miss is retried after 15 min; a hit is never read again
    clk.t += 16 * 60
    await n.refresh(["RKLB", "ZZZZ"])
    assert calls[-1] == ["ZZZZ"]
    clk.t += 3 * 24 * 3600
    await n.refresh(["RKLB", "ZZZZ"])
    assert calls[-1] == ["ZZZZ"] and all("RKLB" not in c for c in calls[1:])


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


# ---- no Tradier read outside the listening window (owner, 2026-12-25) ----

async def test_company_names_are_read_inside_the_listening_window_only():
    from types import SimpleNamespace
    from tests.path_a.listen.test_service import make

    calls: list[list[str]] = []

    async def fetch(symbols):
        calls.append(list(symbols))
        return {t: {"description": f"{t} Technologies Inc"} for t in symbols}

    async def prefetch(now, **kw):
        return None

    open_ = [False]
    hours = SimpleNamespace(
        prefetch=prefetch,
        in_listen_window=lambda now, start, end: open_[0],
        listen_window=lambda now, start, end: None,
        next_listen_start=lambda now, start, end: None)
    s, state, analysts = make(hours=hours)
    s._names = CompanyNames(fetch)
    # a holiday / the night: every refresh tick, and no quote read
    for _ in range(3):
        s._refreshed_at = None
        await s.step()
    assert calls == [] and not s.active
    assert s.tickers                                      # the tickers are still known
    # the analysts exist already, made while no name was read (TSLA has no built-in one)
    assert analysts["TSLA"].company == "TSLA"
    # the window opens between two refreshes: that tick still reads the names, and
    # reads them before the parts start: an analyst made earlier now has the name
    open_[0] = True
    assert s._refreshed_at is not None                    # no refresh is due by the clock
    await s.step()
    assert len(calls) == 1 and sorted(calls[0]) == sorted(s.tickers)
    assert s.active and all(s._names.display(t) for t in s.tickers)
    assert analysts["TSLA"].company == s._names.display("TSLA") != "TSLA"
    assert all(a.company == s.tickers[t] for t, a in analysts.items())
    assert all(a.started == 1 for a in analysts.values())
    # the next ticks inside the window read nothing more (names are a day fresh)
    await s.step()
    assert len(calls) == 1
    # closed again: the names already read stay, nothing new is read
    open_[0] = False
    s._refreshed_at = None
    await s.step()
    assert len(calls) == 1 and all(s._names.display(t) for t in s.tickers)
    await s.shutdown()


async def test_an_x_account_is_not_judged_before_its_companys_name_was_read():
    from types import SimpleNamespace
    from app.path_a.listen.models import SourceRow
    from tests.path_a.listen.test_service import make

    ran: list[list[str]] = []

    class V:
        def split(self, rows):
            return [], [r for r in rows if r.platform == "x"]

        async def verify(self, rows, aliases_for, keep_going, *, can_fail, **kw):
            # can_fail False = the row may pass (its profile links the company's site)
            # but is never rejected for not naming a company whose name isn't read
            ran.append([f"{r.ticker}:{r.handle}:{','.join(aliases_for(r.ticker))}:"
                        f"{'judged' if can_fail(r.ticker) else 'waits'}" for r in rows])
            return {}

        def health(self):
            return {}

    ok = [False]

    async def fetch(symbols):
        if not ok[0]:
            raise RuntimeError("market data is backing off")
        return {t: {"description": f"{t} Motors Inc"} for t in symbols}

    class Store:
        async def sources(self, **k):
            return [SourceRow("TSLA", "x", "tesla", origin="auto"),
                    SourceRow("ZZZZ", "x", "someone", origin="auto")]      # not watched

    s, state, _ = make(store=Store(), x_verify=V())
    s._names = CompanyNames(fetch)
    await s.step()                                        # the name read fails
    # an unwatched ticker's row is not looked up at all (it waits to be watched)
    assert s._names.unread("TSLA") and [r.ticker for r in s.pending_x] == ["TSLA"]
    await s.run_x_verify()
    # the watched ticker's name read failed: its row cannot be rejected for not
    # naming its company
    assert ran == [["TSLA:tesla::waits"]]
    ok[0] = True
    s._names._at.clear()                                  # the retry is due
    s._refreshed_at = None
    await s.step()
    assert not s._names.unread("TSLA")
    ran.clear()
    await s.run_x_verify()
    assert len(ran[-1]) == 1 and ran[-1][0].startswith("TSLA:tesla:")
    assert "Motors" in ran[-1][0] and ran[-1][0].endswith(":judged")
    await s.shutdown()


def test_a_ticker_answered_without_a_name_is_not_unread():
    import asyncio

    async def fetch(symbols):
        return {t: {} for t in symbols}

    n = CompanyNames(fetch)
    assert n.unread("ABCD")
    asyncio.run(n.refresh(["ABCD"]))
    assert not n.unread("ABCD") and n.aliases("ABCD") == ()
    assert not CompanyNames(None).unread("ABCD")          # names cannot be read at all


# ---- a name is read once and saved (migration 0063; owner, 2026-12-25) ----

async def test_a_saved_name_is_never_read_from_tradier_again():
    calls, saved = [], []

    async def fetch(syms):
        calls.append(list(syms))
        return {t: {"description": f"{t} Robotics Inc"} for t in syms}

    async def load():
        return {"TSLA": "Tesla Inc"}

    async def save(new):
        saved.extend(sorted(new.items()))

    clk = _Clock()
    n = CompanyNames(fetch, monotonic=clk, load=load, save=save)
    # the market is closed: the saved names are there, and nothing is read
    assert await n.refresh(["TSLA", "NEWT"], read=False) == 0
    assert calls == [] and n.display("TSLA") == "Tesla" and n.display("NEWT") == ""
    assert not n.unread("TSLA") and n.unread("NEWT")
    # the window is open: only the ticker without a name is read, and it is saved
    assert await n.refresh(["TSLA", "NEWT"]) == 1
    assert calls == [["NEWT"]] and saved == [("NEWT", "NEWT Robotics Inc")]
    # days later, and after a restart on the saved rows: no read at all
    clk.t += 5 * 24 * 3600
    await n.refresh(["TSLA", "NEWT"])
    assert calls == [["NEWT"]]

    async def load2():
        return {"TSLA": "Tesla Inc", **dict(saved)}

    n2 = CompanyNames(fetch, load=load2, save=save)
    await n2.refresh(["TSLA", "NEWT"])
    assert calls == [["NEWT"]] and n2.display("NEWT") == "NEWT Robotics"


async def test_saved_names_that_cannot_be_read_are_tried_again_and_a_failed_save_is_harmless():
    state = {"ok": False, "loads": 0}

    async def load():
        state["loads"] += 1
        if not state["ok"]:
            raise RuntimeError("database down")
        return {"TSLA": "Tesla Inc"}

    async def save(new):
        raise RuntimeError("database down")

    calls = []

    async def fetch(syms):
        calls.append(list(syms))
        return {t: {"description": "Rocket Lab Corp"} for t in syms}

    n = CompanyNames(fetch, load=load, save=save)
    await n.refresh(["TSLA"], read=False)
    assert n.display("TSLA") == "" and calls == []
    state["ok"] = True
    await n.refresh(["TSLA"], read=False)
    assert n.display("TSLA") == "Tesla" and state["loads"] == 2
    await n.refresh(["TSLA"], read=False)
    assert state["loads"] == 2                            # loaded once it answered
    assert await n.refresh(["RKLB"]) == 1                 # the save fails; the name stays
    assert n.display("RKLB") == "Rocket Lab"


async def test_a_named_ticker_is_never_unread_and_a_failed_read_is_retried_in_15_minutes():
    state = {"ok": False}
    calls = []

    async def fetch(syms):
        calls.append(list(syms))
        if not state["ok"]:
            raise RuntimeError("market data is backing off")
        return {t: {"description": "Tesla Motors Inc"} for t in syms}

    async def load():
        return {"NVDA": "NVIDIA Corp"}

    clk = _Clock()
    n = CompanyNames(fetch, monotonic=clk, load=load)
    await n.refresh(["NVDA", "TSLA"])
    # a failed read never makes a ticker that has a name "unread"
    assert calls == [["TSLA"]] and not n.unread("NVDA") and n.unread("TSLA")
    clk.t += 14 * 60
    await n.refresh(["NVDA", "TSLA"])
    assert len(calls) == 1                                # not before 15 minutes
    clk.t += 2 * 60
    state["ok"] = True
    await n.refresh(["NVDA", "TSLA"])
    assert calls[-1] == ["TSLA"] and not n.unread("TSLA") and n.display("TSLA") == "Tesla Motors"


async def test_a_desk_added_ticker_named_later_reaches_its_analyst():
    from tests.path_a.listen.test_service import FakeAnalyst, make

    state = {"ok": False}

    async def fetch(syms):
        if not state["ok"]:
            raise RuntimeError("down")
        return {t: {"description": f"{t} Aerospace Inc"} for t in syms}

    clk = _Clock()
    s, _, _ = make()
    s._names = CompanyNames(fetch, monotonic=clk)
    await s.step()
    a = FakeAnalyst("RKLB", "RKLB")                       # added by the desk; its name read failed
    s.on_demand["RKLB"] = s._today_et()
    s.analysts["RKLB"] = a
    s.tickers_company_od["RKLB"] = "RKLB"
    state["ok"] = True
    clk.t += 16 * 60
    s._refreshed_at = None
    await s.step()
    assert s.tickers_company_od["RKLB"] == "RKLB Aerospace" == a.company
    await s.shutdown()


async def test_the_store_keeps_and_returns_company_names():
    from app.path_a.listen.store import NAMES, ListenStore

    class Client:
        def __init__(self):
            self.rows: dict[str, dict] = {}
            self.fail = False

        async def select_many(self, table, select="*", filters=None, order=None, limit=None,
                              offset=None):
            assert table == NAMES == "pa_ticker_state"
            assert filters == {"description": "not.is.null"}      # rows that hold a name
            if self.fail:
                raise RuntimeError("down")
            return list(self.rows.values()) + [{"ticker": "NONAME", "description": None}]

        async def upsert_row(self, table, rows, on_conflict):
            assert table == NAMES and on_conflict == "ticker"
            self.writes += 1
            for row in rows:
                self.rows[row["ticker"]] = row
            return True

    c = Client()
    c.writes = 0
    st = ListenStore(c)
    assert await st.company_names() == {}
    assert await st.save_company_names({"rklb": "Rocket Lab Corp", "TSLA": "Tesla Inc"})
    assert c.writes == 1                                  # one write for the batch
    assert await st.company_names() == {"RKLB": "Rocket Lab Corp", "TSLA": "Tesla Inc"}
    assert await st.save_company_names({}) and c.writes == 1
    c.fail = True
    assert await st.company_names() is None               # failed, not "no names"


async def test_new_names_are_saved_in_one_write_per_batch():
    writes = []

    async def fetch(syms):
        return {t: {"description": f"{t} Holdings Inc"} for t in syms}

    async def save(new):
        writes.append(dict(new))

    n = CompanyNames(fetch, save=save)
    syms = [f"T{i:03d}" for i in range(60)]
    assert await n.refresh(syms) == 60
    assert [len(w) for w in writes] == [50, 10]           # one write per read of 50
