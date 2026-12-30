"""The X account check ties an account to its company by the website on its profile,
and a rejection is judged again (owner, 2026-12-25; spec §18.25).

The profiles below are the shape X returned for the accounts the old rules switched
off: the company name comes from market data and is the legal name, the accounts use
the brand.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config
from app.auth import get_current_user
from app.config import Settings
from app.path_a.listen import api, coverage
from app.path_a.listen.listeners import x_stream as xs
from app.path_a.listen.models import DESK, SourceRow
from app.path_a.listen.names import CompanyNames
from app.path_a.listen.x_verify import (RULES_DAY, WAIT, HandleVerifier, by_hand, company_sites,
                                        hand_mark, judge_user, read_mark, site_of, with_mark)

# three days into the current rules: a verdict of two days ago was made under them
NOW = datetime.combine(RULES_DAY + timedelta(days=3), datetime.min.time(),
                       tzinfo=timezone.utc) + timedelta(hours=12)
OLD = RULES_DAY - timedelta(days=1)                  # a verdict made under the old rules


def user(name="Acme", bio="", vt="none", followers=100, site=None, made="2010-01-01",
         handle=None, **kw):
    u = {"username": handle or name.lower().replace(" ", ""), "name": name, "description": bio,
         "verified": vt != "none", "verified_type": vt, "protected": False,
         "public_metrics": {"followers_count": followers},
         "created_at": f"{made}T00:00:00.000Z", **kw}
    if site:
        u["url"] = "https://t.co/abc"                # what X really puts here
        u["entities"] = {"url": {"urls": [{"url": "https://t.co/abc", "expanded_url": site,
                                           "display_url": site.split("//")[-1]}]}}
    return u


SPACEX = user("SpaceX", "SpaceX designs, manufactures and launches rockets", "business",
              41_000_000, "http://spacex.com")
SHOTWELL = user("Gwynne Shotwell", "President and COO @SpaceX", "blue", 685_000,
                "http://www.spacex.com")
MUSK = user("Elon Musk", "https://t.co/ZdBx5WABYx", "blue", 239_000_000)
DEERE = user("John Deere USA", "Forging our nearly 200-year-old footprint", "business",
             230_000, "http://www.deere.com/manufacturing")
LUMENTUM = user("Lumentum", "Lumentum is a global leader in optical and photonic tech",
                "none", 5_023, "http://lumentum.com")
MPS = user("MPS", "We are creative thinkers who break boundaries.", "none", 939,
           "http://www.monolithicpower.com", made="2011-03-01", handle="monolithicpower")
INTEL_NEWS = user("Intel News", "This account is no longer active. For the latest Intel "
                  "news, please follow @Intel.", "none", 155_000, "http://newsroom.intel.com")


# ------------------------------------------------------------------ sites ---

def test_site_of_reads_the_site_a_link_belongs_to():
    assert site_of("https://ir.spacex.com/news/") == "spacex.com"
    assert site_of("http://www.deere.com/manufacturing") == "deere.com"
    assert site_of("investor.lumentum.com") == "lumentum.com"
    assert site_of("https://www.bbc.co.uk/news") == "bbc.co.uk"
    assert site_of("http://user:pw@www.arm.com:443/x?y#z") == "arm.com"
    # a host many companies share ties an account to none of them
    for shared in ("https://x.com/spacex", "https://t.co/abc", "linktr.ee/acme",
                   "https://www.businesswire.com/news/home/1", "https://seekingalpha.com/x"):
        assert site_of(shared) == ""
    for junk in ("", None, "junk", "http://", "http://bad host.com", 7):
        assert site_of(junk) == ""


def test_company_sites_keeps_only_a_site_one_ticker_owns():
    rows = [SourceRow("SPCX", "ir", "https://ir.spacex.com/news/"),
            SourceRow("MSTR", "ir", "https://www.strategy.com/investor-relations/news"),
            SourceRow("MSTR", "web", "https://www.microstrategy.com/en/investor-relations"),
            SourceRow("AAA", "ir", "https://investors.sharedhost.io/aaa"),
            SourceRow("BBB", "ir", "https://investors.sharedhost.io/bbb"),   # two tickers
            SourceRow("CCC", "web", "https://www.businesswire.com/ccc"),      # a wire
            SourceRow("SPCX", "x", "spacex"), SourceRow(DESK, "web", "https://news.site.com"),
            SourceRow("DDD", "ir", "not a link")]
    assert company_sites(rows) == {"SPCX": {"spacex.com"},
                                   "MSTR": {"strategy.com", "microstrategy.com"}}
    # a web page added by hand can be anybody's: never taken for the company's site
    # (an investor-relations page added by hand is)
    hand = [SourceRow("NVDA", "web", "https://semianalysis.com/nvda", origin="manual"),
            SourceRow("NVDA", "ir", "https://investor.nvidia.com", origin="manual")]
    assert company_sites(hand) == {"NVDA": {"nvidia.com"}}


# ------------------------------------------------------------------ rules ---

def test_the_company_account_passes_when_its_profile_links_the_companys_site():
    legal = ["Space Exploration Technologies"]
    # the old rule: the brand name does not contain the legal name
    assert judge_user(SPACEX, label="company", aliases=legal, ticker="SPCX") == (
        False, "name/bio doesn't name Space Exploration Technologies")
    ok, why = judge_user(SPACEX, label="company", aliases=legal, ticker="SPCX",
                         sites=["spacex.com"])
    assert ok is True and why == "business, 41000000 followers, links spacex.com"
    assert judge_user(SHOTWELL, label="COO", aliases=legal, ticker="SPCX",
                      sites=["spacex.com"])[0] is True
    assert judge_user(DEERE, label="company", aliases=["Deere & Co"], ticker="DE",
                      sites=["deere.com"])[0] is True
    assert judge_user(LUMENTUM, label="company", aliases=["Lumentum Holdings Inc"],
                      ticker="LITE", sites=["lumentum.com"])[0] is True


def test_an_account_nothing_ties_to_the_company_still_fails():
    # the CEO's own account: no website, a bio that is only a link
    assert judge_user(MUSK, label="CEO", aliases=["Space Exploration Technologies"],
                      ticker="SPCX", sites=["spacex.com"]) == (
        False, "name/bio doesn't name Space Exploration Technologies")
    # a link to someone else's site, or to a shared host, ties nothing
    other = user("Acme Rockets", vt="blue", followers=90_000, site="https://acmerockets.io")
    assert judge_user(other, label="company", aliases=["Space Exploration Technologies"],
                      ticker="SPCX", sites=["spacex.com"])[0] is False
    shared = user("Space Fan", vt="blue", followers=90_000, site="https://x.com/spacex")
    assert judge_user(shared, label="company", aliases=["Space Exploration Technologies"],
                      ticker="SPCX", sites=["spacex.com"])[0] is False


def test_a_small_companys_own_old_account_passes_below_the_follower_floor():
    kw = dict(label="company", aliases=["Monolithic Power Systems"], ticker="MPWR", now=NOW)
    assert judge_user(MPS, **kw) == (False, "none check, 939 followers < 5000")
    assert judge_user(MPS, sites=["monolithicpower.com"], **kw)[0] is True
    # a new account, or a near-empty one, linking the same site is still refused
    new = {**MPS, "created_at": "2026-09-01T00:00:00.000Z"}
    assert judge_user(new, sites=["monolithicpower.com"], **kw)[0] is False
    undated = {k: v for k, v in MPS.items() if k != "created_at"}
    assert judge_user(undated, sites=["monolithicpower.com"], **kw)[0] is False
    tiny = {**MPS, "public_metrics": {"followers_count": 6}}
    assert judge_user(tiny, sites=["monolithicpower.com"], **kw)[0] is False
    # the link lowers the floor for the company's own accounts only — not a reporter
    assert judge_user(MPS, label="reporter", ticker="MPWR", sites=["monolithicpower.com"],
                      now=NOW)[0] is False


def test_a_small_account_needs_more_than_a_link_to_the_companys_site():
    kw = dict(label="company", aliases=["Monolithic Power Systems"], ticker="MPWR",
              sites=["monolithicpower.com"], now=NOW)
    # an old 501-follower account that only links the site (anyone can) is not the company
    bought = user("Daily Chips", "chip news", "none", 501, "https://www.monolithicpower.com",
                  made="2019-01-01", handle="dailychips")
    assert judge_user(bought, **kw) == (False, "none check, 501 followers < 5000")
    # it carries the company: the site's own name in the handle or the display name …
    assert judge_user({**bought, "username": "MonolithicPower"}, **kw)[0] is True
    assert judge_user({**bought, "name": "Monolithic Power"}, **kw)[0] is True
    # … or one of its names in the name or bio, or its cashtag
    assert judge_user({**bought, "description": "News from Monolithic Power Systems"}, **kw)[0] is True
    assert judge_user({**bought, "description": "$MPWR investor news"}, **kw)[0] is True
    assert judge_user({**bought, "description": "$MPWRX is not it"}, **kw)[0] is False
    # a very short site name is too loose to count ("arm" is in "pharma")
    pharma = user("Pharma Daily", "", "none", 900, "https://arm.com", made="2015-01-01",
                  handle="pharmadaily")
    assert judge_user(pharma, label="company", aliases=["Arm Holdings plc"], ticker="ARM",
                      sites=["arm.com"], now=NOW)[0] is False
    # above the normal floor the link is enough, as for any account
    assert judge_user({**bought, "public_metrics": {"followers_count": 5_000}}, **kw)[0] is True
    astera = user("Astera Labs", "Purpose-built connectivity", "none", 2_947,
                  "https://www.asteralabs.com/", made="2019-05-01", handle="AsteraLabs")
    assert judge_user(astera, label="company", aliases=["Astera Labs"], ticker="ALAB",
                      sites=["asteralabs.com"], now=NOW)[0] is True


def test_an_account_that_says_it_is_no_longer_active_fails_even_on_the_companys_site():
    assert judge_user(INTEL_NEWS, label="press", aliases=["Intel Corp"], ticker="INTC",
                      sites=["intel.com"]) == (False, "the account says it is no longer active")
    moved = user("Old Desk", "We have moved to @NewDesk", "blue", 50_000)
    assert judge_user(moved, check_identity=False)[0] is False          # desk rows too
    busy = user("Acme", "Active in 40 countries. Acme rockets.", "business", 50_000)
    assert judge_user(busy, label="company", aliases=["Acme"], ticker="ACME")[0] is True


def test_a_parody_account_fails_whatever_it_links():
    fan = user("SpaceX fan account", "unofficial", "blue", 90_000, "https://spacex.com")
    assert judge_user(fan, label="company", aliases=["SpaceX"], ticker="SPCX",
                      sites=["spacex.com"]) == (False, "parody / fan / unofficial account")


def test_without_the_companys_name_a_row_waits_instead_of_failing():
    kw = dict(label="company", aliases=[], ticker="SPCX", named=False)
    assert judge_user(user("Rocket Co", vt="blue", followers=90_000), **kw) == (None, WAIT)
    # what needs no name is still decided: a pass by the site, a dead account, a parody
    assert judge_user(SPACEX, sites=["spacex.com"], **kw)[0] is True
    assert judge_user(None, **kw) == (False, "not found or suspended")
    assert judge_user(user("X", followers=3), **kw)[0] is False
    assert judge_user(INTEL_NEWS, **kw)[0] is False
    # with the name read (or asked and not given), it is a verdict again
    assert judge_user(user("Rocket Co", vt="blue", followers=90_000),
                      label="company", aliases=[], ticker="SPCX")[0] is False


def test_the_lookup_asks_x_for_the_website_and_the_accounts_age():
    fields = xs.USER_FIELDS.split(",")
    assert {"url", "entities", "created_at", "verified_type", "public_metrics"} <= set(fields)


# -------------------------------------------------- judged again, by hand ---

class Store:
    def __init__(self):
        self.recorded: list[tuple] = []
        self.was: list[tuple] = []

    async def set_source_check(self, t, p, h, *, note, enabled=None, was=None):
        self.recorded.append((t, h, note, enabled))
        self.was.append(was)
        return True


def verifier(profiles, store=None, **kw):
    looked: list[list[str]] = []

    async def lookup(names):
        looked.append(list(names))
        return {n: profiles.get(n) for n in names}

    v = HandleVerifier(lookup, store or Store(), clock=lambda: NOW, **kw)
    return v, looked


def off(ticker, handle, day=OLD, why="name/bio doesn't name X", label="company", **kw):
    return SourceRow(ticker, "x", handle, enabled=False, label=label,
                     note=with_mark(None, "no", day, why), **kw)


def test_which_switched_off_rows_are_judged_again():
    v, _ = verifier({})
    old = off("SPCX", "spacex")                                   # before the rules changed
    recent = off("MU", "gone", day=NOW.date() - timedelta(days=2))
    week = off("MU", "small", day=NOW.date() - timedelta(days=8))
    hand = SourceRow("PANW", "x", "mine", enabled=False,
                     note=hand_mark(with_mark(None, "no", OLD, "few followers"), OLD))
    rows = [old, recent, week, hand,
            off("SPCX", "typed", origin="manual"),                 # the owner's own row
            SourceRow("SPCX", "x", "on", note=with_mark(None, "no", OLD, "x")),   # switched on
            SourceRow("SPCX", "x", "okoff", enabled=False,
                      note=with_mark(None, "ok", OLD, "fine")),    # switched off by hand
            SourceRow("SPCX", "x", "unmarked", enabled=False),
            SourceRow("SPCX", "ir", "https://ir.spacex.com", enabled=False)]
    assert v.switched_off(rows) == [old, week]
    assert v.switched_off(rows, due_only=False) == [old, recent, week]
    assert RULES_DAY <= NOW.date()


def test_a_pass_made_under_the_old_rules_is_judged_again_and_stays_usable_meanwhile():
    v, _ = verifier({})
    stale = SourceRow("INTC", "x", "intelnews", note=with_mark(None, "ok", OLD, "none, 155000"))
    fresh = SourceRow("INTC", "x", "intel", note=with_mark(None, "ok", NOW.date(), "business"))
    assert v.split([stale, fresh]) == ([stale, fresh], [stale])


async def test_a_switched_off_row_that_passes_is_switched_back_on():
    store = Store()
    v, looked = verifier({"spacex": SPACEX, "elonmusk": MUSK, "rocketco": user(
        "Rocket Co", vt="blue", followers=90_000)}, store)
    rows = [off("SPCX", "spacex"), off("SPCX", "elonmusk", label="CEO"),
            off("ZZZZ", "rocketco"),                               # nobody follows ZZZZ
            SourceRow("SPCX", "x", "SpaceX", label="company")]     # a new row, already on
    res = await v.verify(rows, lambda t: ["Space Exploration Technologies"] if t == "SPCX" else [],
                         sites_for=lambda t: ["spacex.com"] if t == "SPCX" else [],
                         can_fail=lambda t: t == "SPCX")
    assert (res["checked"], res["rejected"], res["waiting"], res["stopped"]) == (3, 1, 1, None)
    assert looked == [["elonmusk", "rocketco", "spacex"]]          # one lookup, three names
    got = {(t, h): (note, en) for t, h, note, en in store.recorded}
    note, en = got[("SPCX", "spacex")]
    assert en is True and read_mark(note) == ("ok", NOW.date()) and "links spacex.com" in note
    note, en = got[("SPCX", "elonmusk")]
    assert en is False and read_mark(note) == ("no", NOW.date())   # a fresh mark: not due
    assert got[("SPCX", "SpaceX")][1] is None                      # an enabled row's switch
    assert ("ZZZZ", "rocketco") not in got                         # waits: nothing recorded
    assert [(r["handle"], r["ok"], r["was_on"]) for r in res["results"]] == [
        ("spacex", True, False), ("elonmusk", False, False), ("rocketco", None, False),
        ("spacex", True, True)]
    # every write names the switch and the note the row was judged with
    assert store.was == [(False, rows[0].note), (False, rows[1].note), (True, None)]
    again = SourceRow("SPCX", "x", "elonmusk", enabled=False, label="CEO",
                      note=got[("SPCX", "elonmusk")][0])
    assert v.switched_off([again]) == [] and v.switched_off([again], due_only=False) == [again]


def test_a_rejected_row_the_owner_switches_on_is_the_owners_from_then_on():
    note = with_mark("seen at a conference", "no", OLD, "blue check, 3225 followers < 5000")
    mine = hand_mark(note, NOW.date())
    assert mine.startswith(f"[x:no {NOW.date().isoformat()} by hand; the check said: "
                           "blue check, 3225 followers < 5000]")
    assert "seen at a conference" in mine and mine.count("[x:") == 1
    assert by_hand(mine) and not by_hand(note) and read_mark(mine) == ("no", NOW.date())
    assert hand_mark(mine, NOW.date()) is None                     # already the owner's
    assert hand_mark(with_mark(None, "ok", OLD, "fine"), NOW.date()) is None
    assert hand_mark(None, NOW.date()) is None and hand_mark("a note", NOW.date()) is None
    v, _ = verifier({})
    on = SourceRow("PANW", "x", "nirzuk", note=mine)
    assert v.split([on]) == ([on], [])                             # followed, never judged
    switched_off = SourceRow("PANW", "x", "nirzuk", enabled=False, note=mine)
    assert v.switched_off([switched_off], due_only=False) == []        # nor switched back on
    got = coverage.source_coverage(switched_off, watched=True, listeners={}, states={})
    assert got["state"] == "off" and got["text"] == "Switched off by hand."
    rejected = coverage.source_coverage(off("PANW", "x1", why="few followers"), watched=True,
                                        listeners={}, states={})
    assert rejected["state"] == "rejected" and "few followers" in rejected["text"]


# ---------------------------------------------------------------- service ---

class SvcStore:
    def __init__(self, rows):
        self.rows = rows
        self.recorded: list[tuple] = []
        self.skipped: list[tuple] = []
        self.fail = False

    async def sources(self, *, enabled_only=False, ticker=None):
        if self.fail:
            return None
        return [r for r in self.rows if (not enabled_only or r.enabled)
                and (ticker is None or r.ticker == ticker)]

    async def set_source_check(self, t, p, h, *, note, enabled=None, was=None):
        for i, r in enumerate(self.rows):
            if (r.ticker, r.platform, r.handle) == (t, p, h):
                if was is not None and (r.enabled, r.note) != was:
                    self.skipped.append((t, h))       # the row changed since it was judged
                    return True
                self.recorded.append((t, h, note, enabled))
                from dataclasses import replace
                self.rows[i] = replace(r, note=note,
                                       enabled=r.enabled if enabled is None else enabled)
        return True


def service(rows, profiles, **kw):
    from tests.path_a.listen.test_service import make

    store = SvcStore(rows)
    v, looked = verifier(profiles, store)
    s, state, _ = make(store=store, x_verify=v, **kw)

    async def fetch(symbols):
        return {t: {"description": f"{t} Motors Inc"} for t in symbols}

    s._names = CompanyNames(fetch)
    return s, state, store, looked


ROWS = [SourceRow("TSLA", "ir", "https://ir.tesla.com/press"),
        SourceRow("ZZZZ", "ir", "https://investors.zzzz.com"),
        SourceRow("TSLA", "x", "tsla_on", label="company",
                  note=with_mark(None, "ok", NOW.date(), "business")),
        off("TSLA", "tesla"), off("TSLA", "nobody", label="CEO"),
        off("ZZZZ", "zzzzco")]                                     # ZZZZ is not watched
PROFILES = {"tesla": user("Tesla", vt="none", followers=900, site="https://www.tesla.com",
                          made="2008-01-01"),
            "zzzzco": user("Zed", vt="blue", followers=20_000, site="https://www.zzzz.com")}


async def test_the_engine_judges_a_followed_tickers_switched_off_rows_again():
    s, state, store, looked = service(list(ROWS), PROFILES)
    await s.step()
    assert [r.handle for r in s.sources] == ["https://ir.tesla.com/press",
                                             "https://investors.zzzz.com", "tsla_on"]
    assert [r.handle for r in s.off_x] == ["tesla", "nobody", "zzzzco"]
    # the unwatched ticker's row waits until it is watched again: no lookup for it
    assert [r.handle for r in s.recheck_x] == ["tesla", "nobody"] and s.pending_x == []
    assert s._x_checks()["switched_off"] == 3 and s._x_checks()["recheck_due"] == 2
    res = await s.run_x_verify()
    assert looked == [["nobody", "tesla"]]
    assert (res["checked"], res["rejected"]) == (2, 1)
    on = {(t, h): en for t, h, _, en in store.recorded}
    assert on == {("TSLA", "tesla"): True, ("TSLA", "nobody"): False}
    state.t = 1000.0                                               # the refresh it asked for
    await s.step()
    assert "tesla" in [r.handle for r in s.sources]
    assert [r.handle for r in s.off_x] == ["nobody", "zzzzco"] and s.recheck_x == []
    await s.shutdown()


async def test_recheck_now_judges_every_switched_off_row_at_any_hour():
    seeded = []

    class X:
        name = "x"

        async def seed_usage(self):
            seeded.append(1)
            return True

        async def run(self, *a, **k):
            return None

    s, state, store, looked = service(list(ROWS), PROFILES)
    s.parts.listeners["x"] = X()
    await s.step()
    s.active = False                                               # the window is closed
    assert s.may_build() is False
    store.recorded.clear()
    out = await s.recheck_x_now()
    assert seeded == [1] and looked == [["nobody", "tesla", "zzzzco"]]
    assert out["ok"] is True and out["why"] is None
    assert [(r["ticker"], r["handle"]) for r in out["switched_on"]] == [
        ("TSLA", "tesla"), ("ZZZZ", "zzzzco")]                     # both link their own site
    assert [(r["handle"], r["why"]) for r in out["still_off"]] == [
        ("nobody", "not found or suspended")]
    assert out["waiting"] == []
    assert {(t, h): en for t, h, _, en in store.recorded} == {
        ("TSLA", "tesla"): True, ("ZZZZ", "zzzzco"): True, ("TSLA", "nobody"): False}
    await s.shutdown()


async def test_recheck_now_waits_for_a_name_it_cannot_judge_without():
    profiles = {"tesla": user("Motor Co", vt="blue", followers=90_000)}   # no site, no name
    s, state, store, looked = service([off("TSLA", "tesla")], profiles)

    async def no_names(symbols):
        raise RuntimeError("market data is backing off")

    s._names = CompanyNames(no_names)
    await s.step()
    assert s._names.unread("TSLA")
    out = await s.recheck_x_now()                                  # TSLA's name is not read
    assert out["switched_on"] == [] and out["still_off"] == []
    assert [(r["handle"], r["why"]) for r in out["waiting"]] == [("tesla", WAIT)]
    assert store.recorded == []
    await s.shutdown()


async def test_recheck_now_does_nothing_without_the_lease_or_the_sources():
    s, state, store, looked = service(list(ROWS), PROFILES)
    await s.step()
    state.held = False
    out = await s.recheck_x_now()
    assert out["ok"] is False and "not the one in charge" in out["why"] and looked == []
    state.held = True
    store.fail = True
    out = await s.recheck_x_now()
    assert out == {"ok": False, "why": "The sources could not be read."} and looked == []
    s.parts.x_verify = None
    assert (await s.recheck_x_now())["ok"] is False
    await s.shutdown()


async def test_a_stopped_lookup_leaves_every_row_as_it_was():
    store = SvcStore(list(ROWS))

    async def lookup(names):
        return None                                               # the day's X cap

    from tests.path_a.listen.test_service import make
    v = HandleVerifier(lookup, store, clock=lambda: NOW, reason=lambda: "X daily cap reached")
    s, state, _ = make(store=store, x_verify=v)
    await s.step()
    out = await s.recheck_x_now()
    assert out["ok"] is False and out["why"] == "X daily cap reached"
    assert out["switched_on"] == [] and len(out["waiting"]) == 3 and store.recorded == []
    await s.shutdown()


# -------------------------------------------------------------------- api ---

ADMIN_TOKEN = "t" * 24
OWNER = {"id": "owner-1", "auth": "supabase"}


class ApiStore(SvcStore):
    def __init__(self, rows):
        super().__init__(rows)
        self.switched: list[tuple] = []

    async def set_source_enabled(self, ticker, platform, handle, enabled):
        self.switched.append((ticker, platform, handle, enabled))
        return True


class ApiService:
    def __init__(self, rows):
        self.store = ApiStore(rows)
        self.refreshes = 0
        self.rechecks = 0

    def request_refresh(self):
        self.refreshes += 1

    async def recheck_x_now(self, dry=False):
        self.rechecks += 1
        self.dry = dry
        return {"ok": True, "why": None, "switched_on": [], "still_off": [], "waiting": []}


def client(monkeypatch, rows, user_=OWNER):
    monkeypatch.setattr(config, "_cached",
                        Settings(auth_enabled=True, admin_api_token=ADMIN_TOKEN,
                                 simmer_admin_user_ids="owner-1"))
    app = FastAPI()
    svc = ApiService(rows)
    app.include_router(api.build_router(get_service=lambda r: svc))
    app.dependency_overrides[get_current_user] = lambda: user_
    return TestClient(app), svc


def test_switching_a_rejected_account_on_by_hand_marks_it_as_the_owners(monkeypatch):
    c, svc = client(monkeypatch, [off("PANW", "nirzuk", why="blue check, 3225 followers < 5000"),
                                  SourceRow("PANW", "x", "plain", enabled=False)])
    url = "/simmer/path-a/listen/sources/enable"
    r = c.post(url, json={"ticker": "panw", "platform": "x", "handle": "@NirZuk", "enabled": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "enabled": True}
    (t, h, note, en), = svc.store.recorded
    assert (t, h, en) == ("PANW", "nirzuk", True) and by_hand(note)
    assert "3225 followers" in note and svc.store.switched == [] and svc.refreshes == 1
    # a row the check never rejected, and switching off, are a plain switch
    c.post(url, json={"ticker": "PANW", "platform": "x", "handle": "plain", "enabled": True})
    c.post(url, json={"ticker": "PANW", "platform": "x", "handle": "nirzuk", "enabled": False})
    assert svc.store.switched == [("PANW", "x", "plain", True), ("PANW", "x", "nirzuk", False)]
    assert len(svc.store.recorded) == 1
    # now off again, it stays the owner's: the check does not judge it
    v, _ = verifier({})
    row = next(r for r in svc.store.rows if r.handle == "nirzuk")
    assert v.switched_off([SourceRow("PANW", "x", "nirzuk", enabled=False, note=row.note)],
                      due_only=False) == []


def test_a_failed_read_does_not_switch_the_account(monkeypatch):
    c, svc = client(monkeypatch, [off("PANW", "nirzuk")])
    svc.store.fail = True
    r = c.post("/simmer/path-a/listen/sources/enable",
               json={"ticker": "PANW", "platform": "x", "handle": "nirzuk", "enabled": True})
    assert r.status_code == 503 and svc.store.recorded == [] and svc.store.switched == []
    assert svc.refreshes == 0


def test_recheck_now_is_for_the_admin_only(monkeypatch):
    c, svc = client(monkeypatch, [])
    r = c.post("/simmer/path-a/listen/x-recheck")
    assert r.status_code == 200 and r.json()["ok"] is True and svc.rechecks == 1
    assert svc.dry is False                       # a plain call writes, as before
    assert c.post("/simmer/path-a/listen/x-recheck?dry=true").status_code == 200 and svc.dry is True
    c2, svc2 = client(monkeypatch, [], user_={"id": "u-9", "auth": "supabase"})
    assert c2.post("/simmer/path-a/listen/x-recheck").status_code in (401, 403)
    assert svc2.rechecks == 0


def test_switching_off_an_account_the_owner_had_switched_on_keeps_it_the_owners(monkeypatch):
    # switched on by hand before the "by hand" mark existed: enabled, a plain "no" mark
    legacy = SourceRow("PANW", "x", "liveone", note=with_mark(None, "no", OLD, "few followers"))
    typed = SourceRow("PANW", "x", "typed", origin="manual",
                      note=with_mark(None, "no", OLD, "x"))
    c, svc = client(monkeypatch, [legacy, typed, SourceRow("PANW", "x", "fine")])
    url = "/simmer/path-a/listen/sources/enable"
    r = c.post(url, json={"ticker": "PANW", "platform": "x", "handle": "liveone", "enabled": False})
    assert r.status_code == 200
    (t, h, note, en), = svc.store.recorded
    assert (h, en) == ("liveone", False) and by_hand(note) and "few followers" in note
    v, _ = verifier({})
    row = next(r for r in svc.store.rows if r.handle == "liveone")
    assert row.enabled is False and v.switched_off([row], due_only=False) == []
    assert coverage.source_coverage(row, watched=True, listeners={}, states={})["state"] == "off"
    # switching it to what it already is, a row with no "no" mark, and a typed row: plain
    for handle, enabled in (("liveone", False), ("fine", False), ("typed", False)):
        c.post(url, json={"ticker": "PANW", "platform": "x", "handle": handle, "enabled": enabled})
    assert len(svc.store.recorded) == 1 and len(svc.store.switched) == 3


async def test_a_row_the_owner_switched_during_its_lookup_is_left_as_the_owner_left_it():
    from dataclasses import replace
    store = SvcStore([off("SPCX", "spacex"),                       # owner switches it ON
                      SourceRow("SPCX", "x", "newone", label="company")])   # … this one OFF
    hand = hand_mark(store.rows[0].note, NOW.date())
    judged = list(store.rows)                                      # what the check read

    async def lookup(names):                                       # the owner clicks meanwhile
        store.rows[0] = replace(store.rows[0], enabled=True, note=hand)
        store.rows[1] = replace(store.rows[1], enabled=False)
        return {"spacex": user("Nobody", vt="blue", followers=90_000), "newone": None}

    v = HandleVerifier(lookup, store, clock=lambda: NOW)
    res = await v.verify(judged, lambda t: ["Space Exploration Technologies"])
    assert res["checked"] == 2 and res["rejected"] == 2           # both would have failed
    assert store.recorded == [] and store.skipped == [("SPCX", "spacex"), ("SPCX", "newone")]
    on, off_ = store.rows
    assert on.enabled is True and on.note == hand                  # still on, still the owner's
    assert off_.enabled is False and off_.note is None             # off by hand, no "no" mark
    assert v.switched_off(store.rows, due_only=False) == []        # neither is judged again


async def test_store_writes_a_verdict_only_if_the_row_is_as_it_was_judged():
    from app.path_a.listen.store import ListenStore
    calls = []

    class C:
        async def update_rows(self, table, filters, values):
            calls.append((filters, values))
            return True

    st = ListenStore.__new__(ListenStore)
    st._c = C()
    await st.set_source_check("spcx", "x", "spacex", note="[x:ok 2026-12-28 fine]",
                              enabled=True, was=(False, "[x:no 2026-12-24 a, b < 5]"))
    await st.set_source_check("spcx", "x", "new", note="n", enabled=False, was=(True, None))
    await st.set_source_check("spcx", "x", "hand", note="h", enabled=True)      # the owner's
    assert calls[0] == ({"ticker": "eq.SPCX", "platform": "eq.x", "handle": "eq.spacex",
                         "enabled": "eq.false", "note": "eq.[x:no 2026-12-24 a, b < 5]"},
                        {"note": "[x:ok 2026-12-28 fine]", "enabled": True})
    assert calls[1][0]["enabled"] == "eq.true" and calls[1][0]["note"] == "is.null"
    assert set(calls[2][0]) == {"ticker", "platform", "handle"}


async def test_a_failed_lookup_is_not_repeated_on_every_tick():
    mono = [0.0]
    calls: list[int] = []
    answer: list = [None]

    async def lookup(names):
        calls.append(len(names))
        return answer[0]

    v = HandleVerifier(lookup, Store(), clock=lambda: NOW, monotonic=lambda: mono[0],
                       reason=lambda: "X API lookup failed: sign-in")
    rows = [off("SPCX", f"h{i}") for i in range(96)]
    for _ in range(20):                                            # 20 service ticks
        res = await v.verify(rows)
        mono[0] += 5.0
        assert res["stopped"] == "X API lookup failed: sign-in" and res["checked"] == 0
    assert calls == [96] and v.paused() and v.health()["paused"] is True
    await v.verify(rows, force=True)                               # the admin's own request
    assert calls == [96, 96]
    mono[0] += 15 * 60
    assert not v.paused()
    answer[0] = {f"h{i}": None for i in range(96)}
    res = await v.verify(rows)
    assert calls == [96, 96, 96] and res["checked"] == 96 and not v.paused()
    # rows already looked up are judged from the cache while a later lookup is paused
    answer[0] = None
    await v.verify(rows + [off("SPCX", "late")])
    res = await v.verify(rows + [off("SPCX", "late")])
    assert calls == [96, 96, 96, 1] and res["checked"] == 96 and res["stopped"]


async def test_an_unfollowed_tickers_rows_are_not_looked_up():
    rows = [SourceRow("TSLA", "x", "tesla_new", label="company"),
            SourceRow("ZZZZ", "x", "zed_new", label="company"),    # nobody follows ZZZZ
            SourceRow(DESK, "x", "deskone")]
    s, state, store, looked = service(rows, {})
    await s.step()
    assert [(r.ticker, r.handle) for r in s.pending_x] == [("TSLA", "tesla_new"), (DESK, "deskone")]
    await s.shutdown()


async def test_the_days_x_count_is_read_before_the_first_check():
    seeded = []

    class X:
        name = "x"

        async def seed_usage(self):
            seeded.append(1)
            return True

    s, state, store, looked = service([SourceRow("TSLA", "x", "tesla_new")], {})
    await s.step()
    s.parts.listeners["x"] = X()
    await s.run_x_verify()
    assert seeded == [1] and looked and looked[-1] == ["tesla_new"]
    await s.shutdown()


# ----------------------------------- products and people (owner, 2026-12-28) ---
# The profiles are the shape X returned on 2026-12-28 for the accounts the name rule
# switched off as "name/bio doesn't name Anthropic, PBC".

from app.path_a.listen.x_verify import (company_anchors, company_tie,  # noqa: E402
                                        is_company_label)

BADGE = {"badge_url": "https://pbs.twimg.com/x.jpg", "description": "Anthropic",
         "url": "https://twitter.com/AnthropicAI", "user_id": ["1353836358901501952"]}
ANTHROPIC = user("Anthropic", "We're an AI safety and research company. Talk to our AI "
                 "assistant @claudeai", "business", 2_179_310, "https://anthropic.com",
                 handle="AnthropicAI")
CLAUDE = user("Claude", "Claude is an AI assistant built by @anthropicai to be safe, accurate, "
              "and secure.", "blue", 2_259_162, "http://claude.ai", handle="claudeai",
              affiliation=BADGE)
DARIO = user("Dario Amodei", "Anthropic CEO. https://t.co/qXHIf42jTl", "blue", 1_005_097,
             handle="DarioAmodei", affiliation=BADGE)
CLARK = user("Jack Clark", "@AnthropicAI, writer @ Import AI.  \nPast: @openai, @business "
             "@theregister. \nNeural nets, distributed systems, weird futures.", "blue",
             169_538, "http://jack-clark.net", handle="jackclarkSF")
ANT = dict(aliases=["Anthropic, PBC"], ticker="ANT", sites=["anthropic.com"])


def test_the_three_accounts_the_name_rule_switched_off():
    # as it was: the legal name is all there is to match, and none of them spells it
    for u, label in ((CLAUDE, "product"), (DARIO, "CEO"), (CLARK, "Co-founder & Head of Public Benefit")):
        assert judge_user(u, label=label, **ANT) == (False, "name/bio doesn't name Anthropic, PBC")
    kw = dict(ANT, anchors=["anthropicai"])
    assert judge_user(CLAUDE, label="product", **kw) == (
        True, "blue, 2259162 followers, X marks it as @anthropicai's")
    assert judge_user(DARIO, label="CEO", **kw) == (
        True, "blue, 1005097 followers, X marks it as @anthropicai's")
    assert judge_user(CLARK, label="Co-founder & Head of Public Benefit", **kw) == (
        True, "blue, 169538 followers, bio names @anthropicai")
    # each tie alone
    assert company_tie({**CLAUDE, "affiliation": None}, ["anthropicai"]) == "bio names @anthropicai"
    # the company's own account is never its own anchor
    assert company_tie(ANTHROPIC, ["anthropicai"]) == ""
    # the follower floor still comes first for an account that is not one of the
    # company's people (those: test_the_companys_people_need_no_followers…)
    small = {**CLARK, "public_metrics": {"followers_count": 900}}
    assert judge_user(small, label="product", **kw)[0] is False
    fan = {**CLAUDE, "description": "Unofficial fan account of @anthropicai"}
    assert judge_user(fan, label="product", **kw) == (False, "parody / fan / unofficial account")


def test_a_role_beside_the_companys_name_is_not_a_tie():
    # review 2026-12-28: every one of these passed a "role at the company" rule
    kw = dict(label="CEO", anchors=["intel"], ticker="INTC", aliases=["Intel Corp"],
              sites=["intel.com"])
    for bio in ("Former CEO of Intel", "Retired. Past President of Intel", "Intel CEO",
                "Founder of Intel Capital Advisors", "Threat Intel CEO", "CEO at Intel 471",
                "CEO of Intel"):
        assert judge_user(user("X", bio, "blue", 20_000), **kw)[0] is False, bio
    # the CEO without the badge and without the company's account in the bio stays off,
    # with the reason — the owner can switch it on by hand
    plain = {**DARIO, "affiliation": None}
    assert judge_user(plain, label="CEO", **ANT, anchors=["anthropicai"]) == (
        False, "name/bio doesn't name Anthropic, PBC")


def test_a_tie_is_to_this_company_only():
    # another company's badge, another company's account in the bio: no tie
    other = {**BADGE, "url": "https://twitter.com/OpenAI"}
    u = user("Sam", "building at @openai", "blue", 900_000, affiliation=other)
    assert company_tie(u, ["anthropicai"]) == ""
    assert judge_user(u, label="CEO", **ANT, anchors=["anthropicai"])[0] is False
    # a badge whose link is not an X account, or junk
    for url in ("https://evil.example/AnthropicAI", "", None, "https://x.com/a/b", 7,
                "https://x.com.evil.example/AnthropicAI", "https://twitter.com/AnthropicAI?x=1"):
        assert company_tie(user("X", affiliation={"url": url}), ["anthropicai"]) == "", url
    assert company_tie(user("X", affiliation="AnthropicAI"), ["anthropicai"]) == ""
    # an e-mail address or a longer handle is not the company's account
    for bio in ("write to press@anthropicai.com", "@anthropicai_fans", "x@anthropicai"):
        assert company_tie(user("X", bio), ["anthropicai"]) == "", bio
    # no anchor: nothing to tie to
    assert company_tie(CLAUDE, []) == ""


def test_an_account_the_bio_says_is_in_the_past_is_not_a_tie():
    was = ["Investor. Past: @intel, @amd", "Former @intel engineer", "ex-@intel",
           "Ex @Intel, now building", "formerly at @intel", "Previously @intel; angel",
           "@amd. prev @intel", "Retired from @intel", "@intel alum", "alum of @intel",
           "VP @amd | past @intel", "Was at @intel until 2020"]
    for bio in was:
        assert company_tie(user("X", bio), ["intel"]) == "", bio
    now = ["Engineer @intel", "@Intel. Past: @amd", "Past: @amd.\nNow @intel",
           "Formerly @amd. CTO @intel", "building at @intel | ex @amd"]
    for bio in now:
        assert company_tie(user("X", bio), ["intel"]) == "bio names @intel", bio
    # the co-founder's real bio: the company's account comes before "Past:"
    assert company_tie(CLARK, ["anthropicai", "openai"]) == "bio names @anthropicai"
    assert company_tie(CLARK, ["openai"]) == ""                  # where he was


def test_which_labels_are_the_companys_own_account():
    for label in ("company", "Company", "official", "IR", "Investor Relations",
                  "company official account", "corporate", "company / IR", "official X account"):
        assert is_company_label(label), label
    for label in ("activist investor", "early investor", "company president", "CEO", "product",
                  "reporter", "investor", "", None, "founder", "Company CFO"):
        assert not is_company_label(label), label


def test_which_rows_are_the_companys_own_accounts():
    ok = with_mark(None, "ok", NOW.date(), "business, 2178251 followers, links anthropic.com")
    site = with_mark(None, "ok", NOW.date(), "none, 5023 followers, links lumentum.com")
    words = with_mark(None, "ok", NOW.date(), "blue, 90000 followers")          # passed by a name
    tied = with_mark(None, "ok", NOW.date(), "blue, 90000 followers, bio names @anthropicai")
    rows = [SourceRow("ANT", "x", "AnthropicAI", label="company", note=ok),
            SourceRow("ANT", "x", "claudeai", label="product", note=ok),          # not the company
            SourceRow("ANT", "x", "anthropic_ir", label="IR", note=ok, enabled=False),
            SourceRow("ANT", "x", "fake", label="company",
                      note=with_mark(None, "no", NOW.date(), "by hand; the check said: x")),
            SourceRow("ANT", "x", "unchecked", label="company"),
            SourceRow("ANT", "x", "byname", label="company", note=words),
            SourceRow("ANT", "x", "bymention", label="company", note=tied),
            SourceRow("ANT", "x", "activist", label="activist investor", note=ok),
            SourceRow("ANT", "x", "typed", label="official", origin="manual"),
            SourceRow("ANT", "web", "https://anthropic.com", label="company"),
            SourceRow(DESK, "x", "deitaone", label="company", note=ok),
            SourceRow("LITE", "x", "Lumentum", label="Company", note=site),
            SourceRow("MU", "x", "MicronTech", label="Company",
                      note=with_mark(None, "ok", NOW.date(), "government, 9 followers"))]
    assert company_anchors(rows) == {"ANT": {"anthropicai", "typed"}, "LITE": {"lumentum"},
                                     "MU": {"microntech"}}


async def test_a_new_tickers_rows_are_judged_in_one_run_company_first():
    profiles = {"anthropicai": ANTHROPIC, "claudeai": CLAUDE, "darioamodei": DARIO,
                "jackclarksf": CLARK}
    v, _ = verifier(profiles)
    rows = [SourceRow("ANT", "x", "claudeai", label="product"),           # before the company's
            SourceRow("ANT", "x", "darioamodei", label="CEO"),
            SourceRow("ANT", "x", "jackclarksf", label="Co-founder & Head of Public Benefit"),
            SourceRow("ANT", "x", "anthropicai", label="company")]
    res = await v.verify(rows, lambda t: ["Anthropic, PBC"], sites_for=lambda t: ["anthropic.com"])
    assert res["rejected"] == 0 and [r["ok"] for r in res["results"]] == [True] * 4
    # a switched-off row of an older ticker: the company's account comes from the saved rows
    v2, _ = verifier(profiles)
    res = await v2.verify([off("ANT", "claudeai", label="product")], lambda t: ["Anthropic, PBC"],
                          sites_for=lambda t: ["anthropic.com"],
                          anchors_for=lambda t: ["AnthropicAI"])
    assert res["results"][0]["ok"] is True and v2.store.recorded[0][3] is True      # back on
    # with no company account accepted, there is nothing to tie it to: still off
    v3, _ = verifier(profiles)
    res = await v3.verify([off("ANT", "jackclarksf", label="founder")], lambda t: ["Anthropic, PBC"],
                          sites_for=lambda t: ["anthropic.com"])
    assert res["results"][0]["ok"] is False


async def test_an_account_that_passed_by_words_alone_does_not_let_others_in():
    # labelled company, passes because its bio names the company — no site, no org check
    loose = user("Rocket Lab News", "All about Rocket Lab", "blue", 90_000, handle="rocketnews")
    friend = user("Pat", "posting with @rocketnews", "blue", 50_000, handle="pat")
    v, _ = verifier({"rocketnews": loose, "pat": friend})
    rows = [SourceRow("RKLB", "x", "rocketnews", label="company"),
            SourceRow("RKLB", "x", "pat", label="CEO")]
    res = await v.verify(rows, lambda t: ["Rocket Lab", "Rocket Lab Corp"],
                         sites_for=lambda t: ["rocketlabcorp.com"])
    assert [r["ok"] for r in res["results"]] == [True, False]
    # a person labelled "company president" is not the company's account either
    v2, _ = verifier({"boss": user("Boss", "", "business", 90_000, "https://anthropic.com",
                                   handle="boss"), "claudeai": {**CLAUDE, "affiliation": None,
                                   "description": "with @boss"}})
    res = await v2.verify([SourceRow("ANT", "x", "boss", label="company president"),
                           SourceRow("ANT", "x", "claudeai", label="product")],
                          lambda t: ["Anthropic, PBC"], sites_for=lambda t: ["anthropic.com"])
    assert [r["ok"] for r in res["results"]] == [True, False]


def test_the_lookup_asks_x_for_its_organisation_badge():
    assert "affiliation" in xs.USER_FIELDS.split(",")


DD = dict(aliases=["Datadog", "Datadog, Inc."], ticker="DDOG", sites=["datadoghq.com"])
# DDOG's co-founder and chief executive, as X returned him on 2026-12-28: 4,063
# followers, the company's badge, the company's site. Switched off on the follower floor.
POMEL = user("Olivier Pomel", "Co-founder at Datadog.\r\nFormer Education data wrangler.",
             "blue", 4_063, "http://datadoghq.com", handle="oliveur",
             affiliation={"url": "https://twitter.com/datadoghq", "description": "Datadog"})


def test_xs_badge_stands_in_for_the_follower_floor():
    # a product's account is not a person: for it the floor holds, unless X vouches
    small = {**POMEL, "username": "datadogapm", "name": "Datadog APM"}
    assert judge_user({**small, "affiliation": None}, label="product", **DD) == (
        False, "blue check, 4063 followers < 5000")
    assert judge_user({**small, "affiliation": None, "description": "by @datadoghq"},
                      label="product", **DD, anchors=["datadoghq"])[0] is False     # a mention: no
    assert judge_user(small, label="product", **DD, anchors=["datadoghq"]) == (
        True, "blue, 4063 followers, links datadoghq.com")
    assert judge_user({**small, "url": None, "entities": {}}, label="product", **DD,
                      anchors=["datadoghq"]) == (
        True, "blue, 4063 followers, X marks it as @datadoghq's")
    # another company's badge is no voucher
    assert judge_user({**small, "affiliation": {"url": "https://twitter.com/someoneelse"}},
                      label="product", **DD, anchors=["datadoghq"])[0] is False
    # the other floors still hold with the badge
    assert judge_user({**small, "protected": True}, label="product", **DD,
                      anchors=["datadoghq"])[0] is False
    assert judge_user({**small, "description": "Parody of Datadog"}, label="product", **DD,
                      anchors=["datadoghq"]) == (False, "parody / fan / unofficial account")


def test_the_companys_people_need_no_followers_when_the_profile_says_who_they_are():
    from app.path_a.listen.x_verify import is_person_label
    for label in ("CEO", "Co-founder", "co founder", "Founder & CEO", "CTO", "CFO",
                  "Co-founder & Head of Public Benefit", "Chief Scientist", "President",
                  "Executive Chairman", "VP Engineering", "chief executive"):
        assert is_person_label(label), label
    for label in ("reporter", "analyst", "company", "IR", "product", "", None, "official",
                  "investor relations", "former CEO", "ex-CEO", "past president",
                  "retired chairman", "GM", "GM product", "GM official news", "rival CEO",
                  "customer CEO", "short seller founder", "activist investor founder",
                  "CEO fan account", "executive team news", "key executive", "head of sales",
                  "director"):
        assert not is_person_label(label), label
    plain = {**POMEL, "affiliation": None}                      # no badge at all
    for label in ("CEO", "Co-founder"):
        assert judge_user(plain, label=label, **DD) == (
            True, "blue, 4063 followers, links datadoghq.com")
    # barely known is fine: 40 followers, an old account, and the bio gives the role at
    # the company's own account
    quiet = user("Pat Lee", "CTO @datadoghq", "none", 40, handle="patlee")
    assert judge_user(quiet, label="CTO", **DD, anchors=["datadoghq"]) == (
        True, "none, 40 followers, bio names @datadoghq")
    # a new account that says it is the chief executive is how a fake starts
    fresh = {**plain, "created_at": (NOW - timedelta(days=200)).strftime("%Y-%m-%dT00:00:00.000Z")}
    assert judge_user(fresh, label="CEO", **DD, now=NOW) == (
        False, "4063 followers < 5000 and the account is under 2 years old")
    assert judge_user({**plain, "created_at": ""}, label="CEO", **DD, now=NOW)[0] is False
    # ...unless X itself vouches for it
    assert judge_user({**fresh, "affiliation": POMEL["affiliation"]}, label="CEO", **DD,
                      anchors=["datadoghq"], now=NOW)[0] is True
    # an old, empty account is nobody's
    squat = user("sanjay", "", "none", 6, handle="sanjaymehrotra")
    assert judge_user(squat, label="CEO", aliases=["Micron Technology"], ticker="MU",
                      sites=["micron.com"], anchors=["microntech"]) == (
        False, "6 followers < 5000 and the profile gives no role at the company")
    # parody, protected and inactive are refused whatever the label
    assert judge_user({**plain, "description": "Parody. Co-founder at Datadog."}, label="CEO",
                      **DD) == (False, "parody / fan / unofficial account")
    assert judge_user({**plain, "protected": True}, label="CEO", **DD)[0] is False
    # a reporter is not one of the company's people: the floor holds
    assert judge_user(plain, label="reporter", **DD) == (
        False, "blue check, 4063 followers < 5000")
    # nor is a former chief executive, nor anybody on the market desk
    assert judge_user(plain, label="former CEO", **DD) == (
        False, "blue check, 4063 followers < 5000")
    assert judge_user(plain, label="CEO", check_identity=False) == (
        False, "blue check, 4063 followers < 5000")


def test_the_label_alone_does_not_make_a_small_account_the_companys_person():
    # review 2026-12-28: label CEO, 30 followers, an account from 2015 — the label is the
    # source map's guess, and every one of these named the company and passed
    kw = dict(label="CEO", aliases=["Micron Technology"], ticker="MU", sites=["micron.com"],
              anchors=["microntech"])
    no = ["Long $MU since 2016. Not advice", "Process engineer at Micron Technology",
          "Former CFO of Micron Technology", "Retired from Micron Technology",
          "I complain about @microntech SSDs", "Ask @microntech why my RAM died",
          "Sales rep @microntech",
          # the past word in the same line as the role
          "CEO of Micron Technology until 2017", "ex CTO @microntech, now angel investor",
          # the role and the company in different sentences
          "CEO. I buy from Micron Technology", "Founder of Acme.\nLong $MU",
          "President of my local club | I like @microntech SSDs"]
    for bio in no:
        u = user("Pat", bio, "none", 30, made="2015-01-01", handle="pat")
        ok, why = judge_user(u, **kw)
        assert ok is False and why == "30 followers < 5000 and the profile gives no role at the company", bio
    yes = ["CEO of Micron Technology", "President & CEO, Micron Technology",
           "CTO @microntech", "Co-founder $MU", "Dad. Runner.\nChief Executive Officer @MicronTech"]
    for bio in yes:
        assert judge_user(user("Pat", bio, "none", 30, made="2015-01-01", handle="pat"),
                          **kw)[0] is True, bio
    # with 5,000 followers nothing changes: the old rule (a tie is enough) still applies
    big = user("Pat", "Process engineer at Micron Technology", "none", 9_000, handle="pat")
    assert judge_user(big, **kw)[0] is True


# ------------------------------- the company's main name (owner, 2026-12-30) ----

CSCO = dict(aliases=["Cisco Systems", "Cisco Systems Inc"], ticker="CSCO")


def test_the_main_name_is_the_first_word_unless_it_is_an_everyday_one():
    from app.path_a.listen.x_verify import EVERYDAY, main_names
    for names, want in ((["Cisco Systems", "Cisco Systems Inc"], ["Cisco"]),
                        (["Zscaler Inc"], ["Zscaler"]), (["Tesla Inc"], ["Tesla"]),
                        (["Intel Corp"], ["Intel"]), (["Anthropic, PBC"], ["Anthropic"]),
                        (["MODERNA INC"], ["MODERNA"]), (["3M Co"], ["3M"]),
                        (["Moody's Corp"], ["Moody"]), (["AT&T Inc"], ["AT&T"]),
                        (["CrowdStrike", "CrowdStrike Holdings Inc"], ["CrowdStrike"]),
                        # an everyday first word names no company: nothing changes for these
                        (["Strategy Inc"], []), (["STRATEGY INC"], []), (["Target Corp"], []),
                        (["Visa Inc"], []), (["Space Exploration Technologies"], []),
                        (["Palo Alto Networks"], []), (["Rocket Lab"], []),
                        (["General Motors Co"], []), (["American Airlines Group"], []),
                        # too short to mean one thing, unless it is written as a name
                        (["Arm Holdings plc"], []), (["Gap Inc"], []), (["KLA Corp"], ["KLA"]),
                        ([], []), ([None, "", "  "], [])):
        assert main_names(names) == want, names
    assert all(w == w.lower() and " " not in w for w in EVERYDAY)


def test_xs_business_check_and_the_main_name_is_the_company():
    # the real accounts the legal name switched off (CSCO, ZS, 2026-12-30)
    assert judge_user(user("Cisco", "Making the world a more connected place", "business",
                           1_000_000), label="company", **CSCO) == (
        True, "business, 1000000 followers, its main name Cisco is its handle")
    for name, handle in (("Cisco Networking", "cisconetworking"), ("Cisco Meraki", "meraki")):
        got = judge_user(user(name, "", "business", 80_000, handle=handle), label="product", **CSCO)
        assert got == (True, "business, 80000 followers, its main name Cisco is its display name")
    # the handle as a part is nothing, with any badge
    assert not judge_user(user("Support", "", "business", 80_000, handle="cisco_help"),
                          label="company", **CSCO)[0]
    # no business check: the handle AND the display name, on a large account
    zs = dict(aliases=["Zscaler Inc"], ticker="ZS")
    assert judge_user(user("Zscaler", "Zero trust", "blue", 90_000), label="company", **zs) == (
        True, "blue, 90000 followers, its main name Zscaler is its handle and display name")
    for u in (user("Zscaler", "", "blue", 49_999),                        # too small
              user("Zero Trust Daily", "", "blue", 90_000, handle="zscaler"),  # the handle alone
              user("Zscaler", "", "blue", 90_000, handle="zscaler_news")):   # the name alone
        assert judge_user(u, label="company", **zs) == (
            False, "name/bio doesn't name Zscaler Inc"), u["username"]


def test_a_first_word_that_is_not_the_companys_own_ties_nothing():
    """Reviewer, 2026-12-30 — each of these passed the first draft of the rule."""
    def no(name, handle, vt, followers, aliases):
        u = user(name, "", vt, followers, handle=handle)
        ok, why = judge_user(u, label="company", aliases=aliases, ticker="ZZZZ")
        assert ok is False and "doesn't name" in why, (name, why)
    # a government check is never a company
    no("Ministry of Foreign Affairs, ROC (Taiwan)", "mofa_taiwan", "government", 400_000,
       ["Taiwan Semiconductor Manufacturing"])
    no("City of Cincinnati", "cityofcincy", "government", 90_000, ["Cincinnati Financial"])
    no("Trump White House Archived", "whitehouse45", "government", 10**7,
       ["Trump Media & Technology Group"])
    no("Zscaler Ministry", "zscaler", "government", 10**6, ["Zscaler Inc"])
    # another company with X's business check, sharing the first word
    no("Deutsche Telekom", "deutschetelekom", "business", 300_000, ["Deutsche Bank"])
    no("Johnson Controls", "johnsoncontrols", "business", 100_000, ["Johnson & Johnson"])
    no("Hawaiian Airlines", "hawaiianair", "business", 300_000, ["Hawaiian Electric Industries"])
    # the handle alone, no business check, just over the ordinary floor
    no("toast", "toast", "none", 6_000, ["Toast Inc"])
    no("Dave", "dave", "blue", 6_000, ["Dave Inc"])
    no("Charles", "charles", "blue", 6_000, ["Charles Schwab"])
    no("Morgan", "morgan", "blue", 6_000, ["Morgan Stanley"])
    # … and the same four on a very large account: the word is nobody's own
    for name, aliases in (("Toast", ["Toast Inc"]), ("Dave", ["Dave Inc"]),
                          ("Charles", ["Charles Schwab"]), ("Morgan", ["Morgan Stanley"])):
        no(name, name.lower(), "blue", 5_000_000, aliases)
        no(name, name.lower(), "business", 5_000_000, aliases)
    from app.path_a.listen.x_verify import main_names
    shared = ("Taiwan Deutsche Johnson Morgan Charles Wells Walt Philip Ross Trump Hawaiian "
              "Cincinnati Norfolk Alaska China Israel Oklahoma Banco Martin Thomson Baker "
              "Williams Ralph Dutch Berkshire Dave Toast Root Bloom Plug Archer Oscar Circle "
              "Chime Bullish Gemini Galaxy Riot Cipher Quantum Grab Shell Credo Booking "
              "Progress Lemonade Monday Nano Micro").split()
    assert [w for w in shared if main_names([f"{w} Holdings"])] == []


def test_an_account_accepted_by_its_main_name_is_no_anchor():
    """An anchor lets other accounts in (its badge, a mention of it). A first word can
    be another company's, so an account that passed on it alone must not be one."""
    from app.path_a.listen.x_verify import MAIN_NAME_WHY, company_anchors
    day = NOW.date()
    by_name = SourceRow("CSCO", "x", "cisco", label="company", note=with_mark(
        None, "ok", day, "business, 1000000 followers, its main name Cisco is its handle"))
    by_site = SourceRow("CSCO", "x", "ciscoir", label="company", note=with_mark(
        None, "ok", day, "business, 9000 followers, links cisco.com"))
    by_badge = SourceRow("CSCO", "x", "ciscoinc", label="company", note=with_mark(
        None, "ok", day, "business, 9000 followers"))
    typed = SourceRow("CSCO", "x", "mine", label="company", origin="manual")
    assert MAIN_NAME_WHY in (by_name.note or "")
    assert company_anchors([by_name, by_site, by_badge, typed]) == {
        "CSCO": {"ciscoir", "ciscoinc", "mine"}}


async def test_within_one_run_a_main_name_account_lets_nobody_in():
    # @cisco passes by its main name; the CEO whose only tie is a mention of @cisco does not
    profiles = {"cisco": user("Cisco", "", "business", 1_000_000),
                "theceo": user("Pat Doe", "CEO @cisco", "blue", 20_000, handle="theceo")}
    v, _ = verifier(profiles)
    rows = [off("CSCO", "cisco"), off("CSCO", "theceo", label="CEO")]
    res = await v.verify(rows, lambda t: CSCO["aliases"])
    assert [(r["handle"], r["ok"]) for r in res["results"]] == [("cisco", True), ("theceo", False)]


async def test_a_dry_run_judges_and_writes_nothing():
    store = Store()
    v, looked = verifier({"cisco": user("Cisco", "", "business", 1_000_000),
                          "nobody": user("Nobody", "", "none", 12)}, store=store)
    rows = [off("CSCO", "cisco"), off("CSCO", "nobody")]
    res = await v.verify(rows, lambda t: CSCO["aliases"], dry=True)
    assert (res["checked"], res["rejected"]) == (2, 1)
    yes, no_ = res["results"]
    # what was judged comes with the verdict, to be read before anything is written
    assert (yes["ok"], yes["name"], yes["badge"], yes["followers"], yes["label"]) == (
        True, "Cisco", "business", 1_000_000, "company")
    assert yes["why"].endswith("its main name Cisco is its handle") and no_["ok"] is False
    assert store.recorded == [] and (v.checked, v.rejected) == (0, 0)
    # the real run that follows looks nothing up again, and writes
    again = await v.verify(rows, lambda t: CSCO["aliases"])
    assert len(looked) == 1 and len(store.recorded) == 2 and (v.checked, v.rejected) == (2, 1)
    assert "name" not in again["results"][0]


def test_a_bio_that_drops_the_main_name_is_still_no_tie():
    """A bought blue check with "CEO @ Cisco" in its bio names no company it belongs to
    (reviewer, batch 3) — the main name counts in the handle and in an org-verified
    display name only."""
    for vt in ("blue", "business"):
        for bio in ("CEO @ Cisco", "Chair and CEO, Cisco", "ex-Cisco engineer", "I love Cisco"):
            u = user("Jane Doe", bio, vt, 50_000)
            assert judge_user(u, label="CEO", **CSCO)[0] is False, (vt, bio)
    # the full name in a bio still counts, exactly as before
    assert judge_user(user("Jane Doe", "Chair and CEO, Cisco Systems", "blue", 50_000),
                      label="CEO", **CSCO)[0]


def test_the_main_name_changes_nothing_else():
    # the follower floor, a protected or missing account and a parody come first
    assert judge_user(user("Cisco", "", "none", 100), label="company", **CSCO) == (
        False, "none check, 100 followers < 5000")
    assert judge_user(user("Cisco", "parody account", "business", 50_000), label="company",
                      **CSCO) == (False, "parody / fan / unofficial account")
    assert judge_user(None, label="company", **CSCO) == (False, "not found or suspended")
    # a company with an everyday first word is judged as it was: the handle is no tie
    for names, handle in ((["Strategy Inc"], "strategy"), (["Target Corp"], "target")):
        u = user(handle.title(), "", "business", 500_000, handle=handle)
        ok, why = judge_user(u, label="company", aliases=names, ticker="ZZZZ")
        assert ok is False and why == f"name/bio doesn't name {names[0]}"
    # a reporter needs no company at all, as before
    assert judge_user(user("Jane", "I cover networking", "blue", 50_000), label="reporter",
                      **CSCO)[0]
