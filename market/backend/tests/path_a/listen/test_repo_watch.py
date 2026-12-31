"""The repo watch, live (spec "Future listeners", FL-1): what is new, what is saved, what
is retried, its own model allowance, and how the service runs it round the clock. No
network: GitHub, the model and the database are fakes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.path_a.listen import llm as L
from app.path_a.listen import repo_watch as W
from app.path_a.listen import repos as R
from app.path_a.listen.models import DESK, SourceRow
from app.path_a.listen.settings import DEFAULTS, RepoSettings, parse
from tests.path_a.listen.fakes_analyst import Clock, et
from tests.path_a.listen.test_batch7 import make_svc, tick
from tests.path_a.listen.test_llm import GOOD, _gem, make, ok, settings
from tests.path_a.listen.test_repos import TEXT, VERDICT, FakeHub, row

NOW = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)         # a Sunday afternoon in New York
SCAN_YES = {"tradable": True, "why": "a review of Bitcoin's upgrade", "documents": ["note.md"]}
SCAN_NO = {"tradable": False, "why": "a code sample", "documents": []}
TREE = [{"path": "README.md", "type": "blob"}, {"path": "note.md", "type": "blob"}]


class Hub(FakeHub):
    """GitHub for the watch: an organisation's listing, then FakeHub for a repository."""

    def __init__(self, listings, **kw):
        super().__init__(full=kw.pop("full", TREE), readme=kw.pop("readme", "notes"),
                         docs=kw.pop("docs", {"note.md": TEXT}), **kw)
        self.listings = listings          # org → rows | (status, rows) | (status, rows, complete)
        self.remaining = None
        self.listed: list[str] = []       # every listing request, whole or recent
        self.whole: list[str] = []        # … the whole-listing ones
        self.doc_fail: list[int] = []     # statuses the next document requests answer with
        self.doc_fail_for = None          # … of this repository only (None = of any)
        self.limit_hit = False            # a 403 is the request limit, not a refusal
        self.limits = 0

    def _answer(self, status):
        """As ``GitHub._call`` counts it: a 429, or a 403 that is the request limit."""
        if status == 429 or (status == 403 and self.limit_hit):
            self.limits += 1
        return status

    async def org_all_repos(self, org):
        self.listed.append(org)
        self.whole.append(org)
        got = self.listings.get(org, (404, []))
        if isinstance(got, list):
            return 200, got, True
        self._answer(got[0])
        return (*got, True)[:3] if len(got) == 2 else got

    async def document(self, repo, path):
        if self.doc_fail and self.doc_fail_for in (None, repo.name):
            self.asked.append(f"doc:{path}")
            return self._answer(self.doc_fail.pop(0)), ""
        return await super().document(repo, path)

    async def org_recent(self, org):
        self.listed.append(org)
        got = self.listings.get(org, (404, []))
        if isinstance(got, list):
            return 200, got[:100]
        return self._answer(got[0]), list(got[1])[:100]


class Model:
    """The watch's model: answers by stage, in order; counts its calls."""

    def __init__(self, scan=(SCAN_YES,), verdict=(VERDICT,), left=40):
        self.scan, self.verdict, self.left = list(scan), list(verdict), left
        self.calls: list[tuple[str, bool]] = []

    def repo_calls_left(self):
        return self.left

    async def repo_ready(self):
        return True

    async def repo_json(self, system, user, schema, *, stage, main=False):
        self.calls.append((stage, main))
        if self.left <= 0:
            return None, "", L.REPO_SPENT, 0.0
        self.left -= 1
        box = self.verdict if stage == "repo_verdict" else self.scan
        got = box.pop(0) if len(box) > 1 else box[0]
        if got is None:
            return None, "", "free tier busy", 0.0
        if isinstance(got, str):                     # an error, in the client's own words
            return None, "", got, 0.0
        return got, "model-x", None, 0.004


class Store:
    def __init__(self, seen=None, items=None):
        self.seen = seen                      # None = the read fails
        self.items_rows = items if items is not None else []
        self.saved_seen: list[tuple] = []
        self.saved: list = []
        self.fail_seen = self.fail_item = False

    async def repo_seen(self):
        return None if self.seen is None else {
            o: {"owner_id": d["owner_id"], "repos": set(d["repos"])} for o, d in self.seen.items()}

    async def save_repo_seen(self, org, owner_id, names):
        if self.fail_seen:
            return False
        self.saved_seen.append((org, owner_id, sorted(names)))
        return True

    async def repo_items(self, since_day, limit=300):
        return self.items_rows

    async def save_item(self, f):
        if self.fail_item:
            return False
        self.saved.append(f)
        return True


def src(handle, enabled=True, note=None, platform="github", ticker=DESK):
    return SourceRow(ticker, platform, handle, enabled=enabled, note=note)


def watch(hub, *, model=None, store=None, sources=None, repos=None, clock=None, token=False):
    s = replace(DEFAULTS, enabled=True, repos=repos or RepoSettings())
    model = model or Model()
    store = store or Store(seen={"lab": {"owner_id": 7, "repos": ["old"]}})
    rows = sources if sources is not None else [src("lab")]
    w = W.RepoWatch(github=hub, llm=model, store=store, sources=lambda: rows,
                    settings=lambda: s, token=token, clock=clock or (lambda: NOW))
    return w, model, store


# ------------------------------------------------------------- what is new --

async def test_the_first_check_of_an_organisation_remembers_and_reports_nothing():
    hub = Hub({"lab": [row("a"), row("b"), row("fork", fork=True)]})
    w, model, store = watch(hub, store=Store(seen={}))
    await w.check()
    assert store.saved_seen == [("lab", 7, ["a", "b", "fork"])]
    assert store.saved == [] and model.calls == [] and w.known("lab") == 3
    assert w.health()["state"] == "on" and w.health()["new_today"] == 0
    # the next check sees nothing new, and reads nothing
    await w.check()
    assert len(store.saved_seen) == 1 and model.calls == []


async def test_a_newly_published_repository_is_read_saved_and_remembered():
    # created weeks ago, first seen now: new is "first seen", not "newly created"
    hub = Hub({"lab": [row("crypto-notes", created="2026-12-03T17:21:01Z"), row("old")]})
    w, model, store = watch(hub)
    await w.check()
    assert model.calls == [("repo_scan", False), ("repo_verdict", True)]   # main model judges
    f = store.saved[0]
    assert (f.ticker, f.item.platform, f.item.item_key) == (DESK, "github", "lab/crypto-notes")
    assert f.outcome == "noted" and f.direction == "up" and f.day.isoformat() == "2026-12-27"
    assert f.item.headline == VERDICT["what"] and f.item.author == "lab"
    assert [s.name for s in f.steps] == ["filter", "verdict", "decision"]
    v = f.steps[1]
    assert v.ok is True and v.data["stance"] == "bullish" and v.data["evidence_found"] is True
    assert [t["ticker"] for t in v.data["tickers"]] == ["IBIT", "MSTR"]
    assert v.data["url"] == "https://github.com/lab/crypto-notes/blob/main/note.md"
    assert f.steps[2].ok is None and "no trade" in f.steps[2].reason
    assert f.verdict.materiality == 0.3 and f.cost_usd == 0.008
    assert store.saved_seen == [("lab", 7, ["crypto-notes", "old"])]
    h = w.health()
    assert (h["new_today"], h["read_today"], h["noted_today"], h["waiting"]) == (1, 1, 1, 0)
    await w.check()                                  # remembered: not read twice
    assert len(store.saved) == 1 and len(model.calls) == 2


async def test_the_item_shows_in_the_pane_of_each_ticker_it_names_and_nowhere_else():
    hub = Hub({"lab": [row("crypto-notes"), row("old")]})
    w, _, _ = watch(hub)
    await w.check()
    assert [r["item_key"] for r in w.notes_for("mstr")] == ["lab/crypto-notes"]
    assert [r["item_key"] for r in w.notes_for("IBIT")] == ["lab/crypto-notes"]
    assert w.notes_for("NVDA") == [] and len(w.recent()) == 1


async def test_outcomes_dropped_weak_and_error():
    s = RepoSettings()
    repo = R.parse_repo("lab", row("r", description="a tool"))
    scan = R.Scan(True, "names bitcoin", ["note.md"])
    mk = lambda **kw: W.flow_item(R.Outcome(repo, "read", "", 1, 2, False, **kw), NOW, s)  # noqa: E731
    f = mk(scan=R.Scan(False, "a code sample"))
    assert f.outcome == "dropped" and f.item.headline == "New repository lab/r: a tool"
    assert f.verdict is None and f.steps[0].ok is False
    low = R.parse_verdict({**VERDICT, "materiality": 0.1}, TEXT)
    neutral = R.parse_verdict({**VERDICT, "stance": "neutral"}, TEXT)
    for v in (low, neutral):
        f = mk(scan=scan, docs=[R.DocVerdict("note.md", "note.md", v, "m")])
        assert f.outcome == "weak" and f.steps[1].ok is False and f.verdict is None
        assert W.names_ticker(W.item_row(f), "IBIT") is False      # a weak verdict names nobody
    f = mk(scan=scan, docs=[R.DocVerdict("note.md", "note.md", None, "", "free tier busy")])
    assert f.outcome == "error" and f.steps[1].ok is None and f.steps[1].reason == "free tier busy"
    f = W.flow_item(R.Outcome(repo, "no answer", "free tier busy"), NOW, s)
    assert f.outcome == "error" and f.steps[0].reason == "free tier busy"
    # two documents: the more material one that passes leads the item
    big = R.parse_verdict({**VERDICT, "what": "the big one", "materiality": 0.8,
                           "stance": "bearish", "sentiment": 0.5}, TEXT)
    ok_v = R.parse_verdict(VERDICT, TEXT)
    f = mk(scan=scan, docs=[R.DocVerdict("a.md", "a.md", ok_v, "m"),
                            R.DocVerdict("b.md", "b.md", big, "m")])
    assert (f.outcome, f.item.headline, f.direction) == ("noted", "the big one", "down")
    assert f.verdict.sentiment == -0.5


async def test_forks_and_empty_repositories_are_remembered_without_a_model_call():
    hub = Hub({"lab": [row("fork", fork=True), row("empty"), row("old")]}, full=[], readme="")
    w, model, store = watch(hub)
    await w.check()
    assert model.calls == [] and store.saved == []
    assert store.saved_seen == [("lab", 7, ["empty", "fork", "old"])]
    assert w.health()["new_today"] == 1              # a fork is not counted as new


async def test_between_whole_listings_a_check_costs_one_request_an_organisation():
    mono = [0.0]
    hub = Hub({"lab": [row("old")]})
    w, model, store = watch(hub)
    w._mono = lambda: mono[0]
    await w.check()                                  # the first check after a start: whole
    assert (hub.whole, hub.listed) == (["lab"], ["lab"])
    for t in (1800.0, 3600.0, W.FULL_EVERY_S - 1):
        mono[0] = t
        await w.check()
    assert hub.whole == ["lab"] and len(hub.listed) == 4          # three cheap checks
    # a repository published meanwhile is found by the cheap check (it has a fresh push)
    hub.listings["lab"] = [row("crypto-notes"), row("old")]
    await w.check()
    assert hub.whole == ["lab"] and [f.item.item_key for f in store.saved] == ["lab/crypto-notes"]
    mono[0] = W.FULL_EVERY_S                         # six hours on: the whole listing again
    await w.check()
    assert hub.whole == ["lab", "lab"]
    # an organisation never seen before gets its whole listing at once
    w._sources = lambda: [src("lab"), src("other")]
    hub.listings["other"] = [row("x", owner=9)]
    mono[0] += 60
    await w.check()
    assert hub.whole == ["lab", "lab", "other"] and w.known("other") == 1


async def test_a_failed_whole_listing_is_tried_again_at_the_next_check():
    mono = [0.0]
    hub = Hub({"lab": (403, [])})
    w, _, _ = watch(hub)
    w._mono = lambda: mono[0]
    await w.check()
    hub.listings["lab"] = [row("old")]
    mono[0] = 1800.0
    await w.check()
    assert hub.whole == ["lab", "lab"] and w.health()["state"] == "on"


# ------------------------------------------------------- what can go wrong --

async def test_no_memory_means_nothing_is_checked():
    hub = Hub({"lab": [row("a")]})
    w, model, store = watch(hub, store=Store(seen=None))
    await w.check()
    assert hub.listed == [] and model.calls == [] and store.saved_seen == []
    h = w.health()
    assert h["state"] == "failing" and "could not be read" in h["memory_error"]
    store.seen = {"lab": {"owner_id": 7, "repos": ["a"]}}        # it comes back
    await w.check()
    assert hub.listed == ["lab"] and w.health()["state"] == "on"


async def test_an_organisation_github_refuses_is_a_fault_and_the_others_go_on():
    hub = Hub({"gone": (404, []), "busy": (429, []), "shut": (403, []), "lab": [row("old")]})
    w, _, _ = watch(hub, sources=[src("gone"), src("busy"), src("shut"), src("lab")])
    await w.check()
    h = w.health()
    assert h["state"] == "on" and {f["org"]: f["text"] for f in h["faults"]} == {
        "gone": "GitHub has no organisation by this name.",
        "busy": "GitHub's request limit is used up; it resets within the hour. "
                "No token is set (60 requests an hour without one).",
        # a 403 with requests to spare is a refusal, and is not called a limit
        "shut": "GitHub refused access to it (HTTP 403)."}
    assert W.github_fault(403, True, True) == "GitHub's request limit is used up; it resets within the hour."
    assert W.github_fault(403, True) == "GitHub refused access to it (HTTP 403)."
    hub.limit_hit = True                             # now that 403 IS the limit
    await w.check()
    assert "request limit" in {f["org"]: f["text"] for f in w.health()["faults"]}["shut"]
    assert W.github_fault(401, True) == "GitHub refused the token."
    assert W.github_fault(599, False) == "GitHub could not be reached."
    assert W.github_fault(500, False) == "GitHub answered HTTP 500."
    hub.listings["gone"] = [row("x", owner=3)]                   # it is back
    await w.check()
    assert "gone" not in {f["org"] for f in w.health()["faults"]}


async def test_every_organisation_failing_is_a_failing_watch():
    w, _, _ = watch(Hub({}))
    await w.check()
    assert w.health()["state"] == "failing"


async def test_a_name_that_changed_hands_is_not_read():
    hub = Hub({"lab": [row("new", owner=99), row("old", owner=99)]})
    w, model, store = watch(hub)
    await w.check()
    assert model.calls == [] and store.saved == [] and store.saved_seen == []
    assert "different GitHub account" in w.health()["faults"][0]["text"]


async def test_a_scan_with_no_answer_is_tried_three_times_then_recorded():
    hub = Hub({"lab": [row("new"), row("old")]})
    w, model, store = watch(hub, model=Model(scan=[None]))
    for n in (1, 2):
        await w.check()
        assert store.saved == [] and store.saved_seen == [] and w.health()["waiting"] == 1, n
    await w.check()
    assert [f.outcome for f in store.saved] == ["error"] and w.health()["waiting"] == 0
    assert store.saved_seen == [("lab", 7, ["new", "old"])]


async def test_github_failing_mid_read_is_a_retry_not_an_empty_repository():
    hub = Hub({"lab": [row("new"), row("old")]}, down=403)
    w, model, store = watch(hub)
    await w.check()
    assert model.calls == [] and store.saved == [] and store.saved_seen == []
    assert w.health()["waiting"] == 1
    hub.down = 0
    await w.check()
    assert [f.outcome for f in store.saved] == ["noted"]


async def test_a_used_up_allowance_waits_for_tomorrow_and_is_not_a_failed_try():
    hub = Hub({"lab": [row("b"), row("a"), row("old")]})
    w, model, store = watch(hub, model=Model(left=0))
    for _ in range(5):                               # far more than MAX_TRIES
        await w.check()
    assert store.saved == [] and store.saved_seen == [] and w.health()["waiting"] == 2
    assert len(model.calls) == 5                     # one refused call a check, then it stops
    model.left = 40
    await w.check()
    assert [f.item.item_key for f in store.saved] == ["lab/b", "lab/a"]
    assert all(f.outcome == "noted" for f in store.saved)


async def test_the_allowance_running_out_between_scan_and_verdict_saves_nothing():
    hub = Hub({"lab": [row("new"), row("old")]})
    w, model, store = watch(hub, model=Model(left=1))        # the scan goes, the verdict does not
    await w.check()
    assert model.calls == [("repo_scan", False), ("repo_verdict", True)]
    assert store.saved == [] and store.saved_seen == [] and w.health()["waiting"] == 1


async def test_a_burst_reads_the_newest_and_remembers_the_rest():
    names = [f"papers-{y}" for y in range(2027, 2000, -1)]          # 27 at once, newest first
    hub = Hub({"lab": [row(n) for n in names] + [row("old")]})
    w, model, store = watch(hub, repos=RepoSettings(per_check=3))
    await w.check()
    read = [f for f in store.saved if f.outcome == "noted"]
    assert [f.item.item_key for f in read] == ["lab/papers-2027", "lab/papers-2026", "lab/papers-2025"]
    burst = store.saved[-1]
    assert burst.outcome == "dropped" and "24 more new repositories at once" in burst.item.headline
    assert len(store.saved_seen[0][2]) == 28 and w.health()["waiting"] == 0
    await w.check()
    assert len(store.saved) == 4                     # nothing is read or reported twice


async def test_an_item_that_cannot_be_saved_is_not_remembered():
    hub = Hub({"lab": [row("new"), row("old")]})
    store = Store(seen={"lab": {"owner_id": 7, "repos": ["old"]}})
    store.fail_item = True
    w, model, _ = watch(hub, store=store)
    await w.check()
    assert store.saved_seen == [] and w.health()["waiting"] == 1
    assert w.health()["last_error"] == "an item could not be saved"
    await w.check()
    await w.check()
    assert len(model.calls) == 2                     # read once; only the save is tried again
    store.fail_item = False
    await w.check()
    assert len(store.saved) == 1 and store.saved_seen and len(model.calls) == 2
    assert store.saved[0].outcome == "noted" and store.saved[0].cost_usd == 0.008
    assert w.health()["last_error"] is None          # it describes the latest check only


async def test_memory_that_cannot_be_saved_reads_again_under_the_same_id():
    hub = Hub({"lab": [row("new"), row("old")]})
    store = Store(seen={"lab": {"owner_id": 7, "repos": ["old"]}})
    store.fail_seen = True
    w, _, _ = watch(hub, store=store)
    await w.check()
    await w.check()
    assert len(store.saved) == 2 and store.saved[0].id == store.saved[1].id
    assert len(w.recent()) == 1 and "could not be remembered" in w.health()["last_error"]


async def test_github_allowance_nearly_gone_stops_reading():
    hub = Hub({"lab": [row("new"), row("old")]})
    hub.remaining = 2
    w, model, store = watch(hub)
    await w.check()
    assert model.calls == [] and store.saved == [] and w.health()["waiting"] == 1
    assert "request limit" in w.health()["faults"][0]["text"]


# ------------------------------------------------------- sources and state --

async def test_only_the_desks_github_sources_that_are_on_are_watched():
    rows = [src("lab"), src("paused", enabled=False),
            src("removed", enabled=False, note="[removed 2026-12-27 by hand]"),
            src("elonmusk", platform="x"), src("lab"), src("nvidia", ticker="NVDA")]
    hub = Hub({"lab": [row("old")]})
    w, _, _ = watch(hub, sources=rows)
    assert w.orgs() == ["lab"]
    await w.check()
    assert hub.listed == ["lab"] and w.health()["sources"] == 1
    rows.clear()
    assert w.health()["state"] == "no sources"


async def test_saved_items_are_loaded_once_and_old_ones_drop_off_the_page():
    old = {"id": "o", "day": "2026-12-01", "heard_at": "2026-12-01T10:00:00+00:00",
           "outcome": "noted", "steps": []}
    kept = {"id": "k", "day": "2026-12-26", "heard_at": "2026-12-26T10:00:00+00:00",
            "outcome": "noted", "item_key": "lab/k",
            "steps": [{"name": "verdict", "ok": True, "data": {"tickers": [{"ticker": "MSTR"}]}}]}
    store = Store(seen={"lab": {"owner_id": 7, "repos": ["old"]}}, items=[kept, old])
    w, _, _ = watch(Hub({"lab": [row("old")]}), store=store)
    await w.check()
    assert [r["id"] for r in w.recent()] == ["k"] and [r["id"] for r in w.notes_for("MSTR")] == ["k"]


async def test_off_and_starting_states():
    w, _, _ = watch(Hub({"lab": [row("old")]}), repos=RepoSettings(enabled=False))
    assert w.health()["state"] == "off"
    w, _, _ = watch(Hub({"lab": [row("old")]}))
    h = w.health()
    assert h["state"] == "starting" and h["calls_left"] == 40 and h["calls_daily"] == 40
    assert h["token"] is False and h["check_s"] == 1800


async def test_the_loop_waits_between_checks_and_a_source_change_wakes_it():
    clock = Clock(NOW)
    mono = [0.0]

    async def sleep(s):
        mono[0] += s
        await clock.sleep(s)
        if mono[0] >= 4000:
            raise asyncio.CancelledError

    hub = Hub({"lab": [row("old")]})
    w, _, _ = watch(hub, clock=clock)
    w._mono, w._sleep = (lambda: mono[0]), sleep
    try:
        await w.run()
    except asyncio.CancelledError:
        pass
    assert len(hub.listed) == 3                      # at 0, 1800 and 3600 s
    assert w.next_at is not None
    # a nudge: the next check comes after about 20 s, not half an hour
    mono[0], hub.listed[:] = 0.0, []
    woke: list[float] = []

    async def sleep2(s):
        mono[0] += s
        if len(hub.listed) == 1 and not woke:
            w.nudge()
            woke.append(mono[0])
        if len(hub.listed) >= 2:
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    w._sleep = sleep2
    try:
        await w.run()
    except asyncio.CancelledError:
        pass
    assert len(hub.listed) == 2 and mono[0] < 120


# ------------------------------------------------ the model's own allowance --

async def test_repo_calls_go_out_while_the_listening_window_is_closed():
    gem = _gem(VERDICT)
    llm, post, _ = make([ok(SCAN_YES), ok(SCAN_YES)], gemini=gem, s=settings())
    llm._window_open = lambda: False
    # everything else is still held by the window …
    d, err, _ = await llm.free_json("NVDA", "sys", "user", stage="listen_source_map")
    assert d is None and err == L.CLOSED and not post.bodies
    # … the repo watch's calls are not: the scan on the free tier, the verdict on Gemini
    d, model, err, cost = await llm.repo_json("sys", "user", R.SCAN_SCHEMA, stage="repo_scan")
    assert d == SCAN_YES and err is None and model.endswith(":free") and len(post.bodies) == 1
    d, model, err, cost = await llm.repo_json("sys", "user", R.VERDICT_SCHEMA,
                                              stage="repo_verdict", main=True)
    assert d["stance"] == "bullish" and err is None and len(post.bodies) == 1     # not OpenRouter
    # and the door closes behind each call
    d, err, _ = await llm.free_json("NVDA", "sys", "user", stage="listen_source_map")
    assert d is None and err == L.CLOSED
    assert llm.refused_closed == 2


async def test_the_allowance_is_counted_per_day_and_refuses_when_used_up():
    s = replace(settings(), repos=RepoSettings(reads_daily=2))
    clock = [datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)]
    llm, post, _ = make([ok(SCAN_YES)] * 4, gemini=_gem(VERDICT), s=s)
    llm._clock = lambda: clock[0]
    assert llm.repo_calls_left() == 2
    for _ in range(2):
        d, *_ = await llm.repo_json("sys", "user", R.SCAN_SCHEMA, stage="repo_scan")
        assert d == SCAN_YES
    d, model, err, cost = await llm.repo_json("sys", "user", R.SCAN_SCHEMA, stage="repo_scan")
    assert (d, err, cost) == (None, L.REPO_SPENT, 0.0) and len(post.bodies) == 2
    assert llm.repo_calls_left() == 0 and llm.repo_refused == 1
    clock[0] += timedelta(days=1)                    # a new day in New York
    assert llm.repo_calls_left() == 2
    d, *_ = await llm.repo_json("sys", "user", R.SCAN_SCHEMA, stage="repo_scan")
    assert d == SCAN_YES


async def test_an_unreadable_verdict_is_an_error_not_an_answer():
    llm, _, _ = make([], gemini=_gem("not an object"), s=settings())
    d, model, err, _ = await llm.repo_json("sys", "user", R.VERDICT_SCHEMA,
                                           stage="repo_verdict", main=True)
    assert d is None and err == "bad llm output"


def test_settings_block():
    s, warn = parse({"repos": {"check_s": 60, "reads_daily": 12, "per_check": 99,
                               "min_materiality": 0.35, "show_days": 3, "junk": 1}})
    assert s.repos == RepoSettings(check_s=300, reads_daily=12, per_check=20,
                                   min_materiality=0.35, show_days=3)
    assert len(warn) == 3
    assert parse({"repos": 5})[0].repos.enabled is False
    assert parse({"repos": {"enabled": "yes"}})[0].repos.enabled is False
    assert parse({})[0].repos == RepoSettings()


# ------------------------------------------------- the service runs it 24/7 --

class Stub:
    """A repo watch as the service sees it."""

    def __init__(self):
        self.runs = self.cancelled = self.nudged = 0
        self.state = "on"

    async def run(self):
        self.runs += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise

    def nudge(self):
        self.nudged += 1

    def health(self):
        return {"state": self.state, "sources": 1, "faults": [{"org": "lab", "text": "gone"}],
                "known": {"lab": 12}}

    def recent(self):
        return [{"id": "i1"}]

    def notes_for(self, t):
        return [{"id": "i1"}] if t == "NVDA" else []


async def test_the_service_runs_the_watch_outside_the_listening_window():
    clock = Clock(et(2026, 12, 26, 3, 0))            # a Saturday, 3 a.m.
    svc, state, _, lst = make_svc(clock)
    svc.parts.repos = Stub()
    await svc.step()
    await tick()
    assert not svc.active and not svc.window_open and lst["x"].runs == 0
    assert svc.parts.repos.runs == 1                 # the listeners sleep; the watch does not


async def test_the_window_closing_does_not_stop_the_watch_but_the_lease_does():
    clock = Clock(et(2026, 12, 22, 15, 59))
    svc, state, _, lst = make_svc(clock)
    rw = svc.parts.repos = Stub()
    await svc.step()
    await tick()
    assert svc.active and rw.runs == 1
    clock.t = et(2026, 12, 22, 16, 0)
    await svc.step()
    await tick()
    assert not svc.active and lst["x"].cancelled == 1 and rw.cancelled == 0
    state.held = False                               # another process took over
    await svc.step()
    await tick()
    assert rw.cancelled == 1


async def test_either_switch_turns_the_watch_off():
    clock = Clock(et(2026, 12, 22, 12, 0))
    svc, state, _, _ = make_svc(clock)
    rw = svc.parts.repos = Stub()
    await svc.step()
    await tick()
    assert rw.runs == 1
    state.settings = replace(state.settings, repos=RepoSettings(enabled=False))
    await svc.step()
    await tick()
    assert rw.cancelled == 1
    state.settings = replace(state.settings, repos=RepoSettings())
    await svc.step()
    await tick()
    assert rw.runs == 2
    state.settings = replace(state.settings, enabled=False)
    await svc.step()
    await tick()
    assert rw.cancelled == 2


async def test_the_overview_and_a_tickers_pane_carry_the_watch():
    clock = Clock(et(2026, 12, 22, 12, 0))
    svc, _, _, _ = make_svc(clock)
    svc.parts.repos = Stub()
    await svc.step()
    svc.all_sources = [src("lab"), src("paused", enabled=False), src("elonmusk", platform="x")]
    block = svc.snapshot()["repos"]
    assert block["state"] == "on" and block["items"] == [{"id": "i1"}] and "known" not in block
    assert [(s["handle"], s["enabled"], s["known"], s["fault"]) for s in block["sources"]] == [
        ("lab", True, 12, "gone"), ("paused", False, None, None)]
    assert (await svc.ticker_detail("NVDA"))["repo_notes"] == [{"id": "i1"}]
    assert (await svc.ticker_detail("TSLA"))["repo_notes"] == []
    svc.nudge_repos()
    assert svc.parts.repos.nudged == 1
    # the coverage labels read the watch's state for a GitHub row
    assert svc.listener_states()["repos"] == "up"
    svc.parts.repos.state = "failing"
    assert svc.listener_states()["repos"] == "down"
    assert svc.not_read_reason(src("lab")) is None or "repo watch" in svc.not_read_reason(src("lab"))


async def test_without_a_watch_nothing_changes():
    svc, _, _, _ = make_svc(Clock(et(2026, 12, 22, 12, 0)))
    await svc.step()
    assert svc.snapshot()["repos"] is None and "repos" not in svc.listener_states()
    assert (await svc.ticker_detail("NVDA"))["repo_notes"] == []
    svc.nudge_repos()                                # no watch: a no-op


def test_the_news_report_does_not_count_repo_items():
    from app.path_a.listen.grading import summarize
    news = [{"platform": "benzinga", "outcome": "dropped", "ticker": "NVDA"},
            {"platform": "x", "outcome": "weak", "ticker": "*"}]
    repo = [{"platform": "github", "outcome": "noted", "ticker": "*",
             "verdict": {"materiality": 0.9, "relevant": True}},
            {"platform": "github", "outcome": "dropped", "ticker": "*"},
            {"platform": "github", "outcome": "error", "ticker": "*"}]
    base, got = summarize(news), summarize(news + repo)
    assert got["repo_watch"] == {"items": 3, "noted": 1, "weak": 0, "dropped": 1, "error": 1}
    assert base["repo_watch"]["items"] == 0
    for k in ("items", "platforms", "outcomes", "would_trade", "volume_watch"):
        assert got[k] == base[k], k
    assert "github" not in got["platforms"] and "noted" not in got["outcomes"]


# ------------------------------------------------- review 2026-12-27, round 1 --

async def test_a_verdict_that_fails_once_is_asked_again_and_the_scan_is_not():
    hub = Hub({"lab": [row("new"), row("old")]})
    w, model, store = watch(hub, model=Model(verdict=[None, VERDICT]))
    await w.check()
    assert store.saved == [] and store.saved_seen == []          # not lost, not remembered
    h = w.health()
    assert h["waiting"] == 1 and h["waiting_why"] == "no answer yet (free tier busy)"
    await w.check()
    assert model.calls == [("repo_scan", False), ("repo_verdict", True), ("repo_verdict", True)]
    f = store.saved[0]
    assert f.outcome == "noted" and f.cost_usd == 0.008          # the scan + the one good verdict
    assert w.health()["waiting"] == 0 and w.health()["waiting_why"] == ""


async def test_a_document_that_cannot_be_fetched_is_fetched_again():
    hub = Hub({"lab": [row("new"), row("old")]})
    hub.doc_fail = [503]
    w, model, store = watch(hub)
    await w.check()
    assert store.saved == [] and model.calls == [("repo_scan", False)]
    assert "HTTP 503" in w.health()["waiting_why"]
    await w.check()
    assert [f.outcome for f in store.saved] == ["noted"]
    assert model.calls == [("repo_scan", False), ("repo_verdict", True)]


async def test_three_failed_verdicts_are_recorded_as_an_error_with_the_scan_kept():
    hub = Hub({"lab": [row("new"), row("old")]})
    w, model, store = watch(hub, model=Model(verdict=[None]))
    for _ in range(3):
        await w.check()
    assert model.calls.count(("repo_scan", False)) == 1 and len(model.calls) == 4
    f = store.saved[0]
    assert f.outcome == "error" and f.steps[0].ok is True and f.steps[1].ok is None
    assert store.saved_seen and w.health()["waiting"] == 0


async def test_with_two_documents_only_the_missing_verdict_is_asked_again():
    tree = TREE + [{"path": "b.md", "type": "blob"}]
    hub = Hub({"lab": [row("new"), row("old")]}, full=tree, docs={"note.md": TEXT, "b.md": TEXT})
    scan = {**SCAN_YES, "documents": ["note.md", "b.md"]}
    w, model, store = watch(hub, model=Model(scan=[scan], verdict=[VERDICT, None, VERDICT]))
    await w.check()
    assert store.saved == []
    await w.check()
    assert [c[0] for c in model.calls] == ["repo_scan", "repo_verdict", "repo_verdict", "repo_verdict"]
    f = store.saved[0]
    assert [s.ok for s in f.steps if s.name == "verdict"] == [True, True]
    assert f.cost_usd == 0.012


async def test_our_own_holds_are_not_tries():
    for held, words in ((L.GEMINI_PAUSED, "paused after repeated failures"),
                        ("cost cap", "spending limit"), ("spend not seeded", "could not be read")):
        hub = Hub({"lab": [row("new"), row("old")]})
        w, model, store = watch(hub, model=Model(verdict=[held] * 6 + [VERDICT]))
        for _ in range(6):                           # twice MAX_TRIES
            await w.check()
            assert store.saved == [] and w.health()["waiting"] == 1, held
            assert words in w.health()["waiting_why"], held
        await w.check()
        assert [f.outcome for f in store.saved] == ["noted"], held
        assert model.calls.count(("repo_scan", False)) == 1


async def test_githubs_limit_mid_read_is_a_hold_with_its_reason_not_a_try():
    hub = Hub({"lab": [row("b"), row("a"), row("old")]})
    hub.doc_fail, hub.limit_hit = [403] * 5, True
    w, model, store = watch(hub)
    for _ in range(5):
        await w.check()
    assert store.saved == [] and w.health()["waiting"] == 2
    assert "request limit" in w.health()["faults"][0]["text"]
    assert "request limit" in w.health()["waiting_why"]
    assert [c[0] for c in model.calls] == ["repo_scan"]          # nothing else was started
    await w.check()
    assert [f.outcome for f in store.saved] == ["noted", "noted"]
    assert w.health()["faults"] == []


async def test_a_tradable_scan_without_a_document_is_judged_on_the_readme():
    for picked in ([], ["NOTE"]):                    # none, or a name not in the listing
        hub = Hub({"lab": [row("new"), row("old")]}, readme=TEXT)
        scan = {"tradable": True, "why": "the readme reviews Bitcoin", "documents": picked}
        w, model, store = watch(hub, model=Model(scan=[scan]))
        await w.check()
        assert model.calls == [("repo_scan", False), ("repo_verdict", True)], picked
        f = store.saved[0]
        v = next(s for s in f.steps if s.name == "verdict")
        assert f.outcome == "noted" and v.data["document"] == "readme"
        assert v.data["url"] == "https://github.com/lab/new" and v.data["evidence_found"] is True
    # nothing traded: no verdict is asked for
    hub = Hub({"lab": [row("new"), row("old")]}, readme=TEXT)
    w, model, store = watch(hub, model=Model(scan=[SCAN_NO]))
    await w.check()
    assert model.calls == [("repo_scan", False)] and store.saved[0].outcome == "dropped"


async def test_a_folder_and_its_own_readme_are_one_document():
    tree = [{"path": "README.md", "type": "blob"}, {"path": "btc", "type": "tree"},
            {"path": "btc/README.md", "type": "blob"}]
    hub = Hub({"lab": [row("new"), row("old")]}, full=tree, docs={"btc/README.md": TEXT})
    scan = {**SCAN_YES, "documents": ["btc", "btc/README.md"]}
    w, model, store = watch(hub, model=Model(scan=[scan]))
    await w.check()
    assert model.calls == [("repo_scan", False), ("repo_verdict", True)]      # paid for once
    docs = [s.data["document"] for s in store.saved[0].steps if s.name == "verdict"]
    assert docs == ["btc/README.md"]


async def test_an_organisation_too_big_to_list_whole_gives_no_false_new_ones():
    def at(name, created):
        return row(name, created=created)
    newest = [at(f"n{i}", "2026-06-01T00:00:00Z") for i in range(5)]
    mono = [0.0]
    hub = Hub({"big": (200, newest, False)})         # cut short: more than the listing holds
    w, model, store = watch(hub, sources=[src("big")], store=Store(seen={}))
    w._mono = lambda: mono[0]
    await w.check()                                  # the baseline: the newest by creation
    h = w.health()
    assert w.known("big") == 5 and "more than" in h["notes"][0]["text"]
    assert h["state"] == "on" and h["faults"] == []              # read all the same: no fault
    # the cheap check lists by push: an old repository that is merely active shows up
    hub.listings["big"] = [at("ancient", "2019-01-01T00:00:00Z"),
                           at("fresh", "2026-12-27T00:00:00Z")] + newest
    mono[0] = 1800.0
    await w.check()
    assert [f.item.item_key for f in store.saved] == ["big/fresh"]
    assert "ancient" not in store.saved_seen[-1][2]
    assert "more than" in w.health()["notes"][0]["text"]         # the note stays


async def test_with_a_token_the_whole_listing_is_read_at_every_check():
    mono = [0.0]
    hub = Hub({"lab": [row("old")]})
    w, _, _ = watch(hub, token=True)
    w._mono = lambda: mono[0]
    for t in (0.0, 1800.0, 3600.0):
        mono[0] = t
        await w.check()
    assert hub.whole == ["lab"] * 3


async def test_what_is_left_over_is_a_queue_not_a_burst():
    hub = Hub({"lab": [row("c"), row("b"), row("a"), row("old")]})
    w, model, store = watch(hub, model=Model(left=0))            # an outage of our own
    await w.check()
    assert store.saved == [] and w.health()["waiting"] == 3
    hub.listings["lab"] = [row("e"), row("d")] + hub.listings["lab"]   # two more arrive
    model.left = 40
    await w.check()
    assert sorted(f.item.item_key for f in store.saved) == ["lab/a", "lab/b", "lab/c"]
    assert w.health()["waiting"] == 2 and all(f.outcome == "noted" for f in store.saved)
    await w.check()
    assert sorted(f.item.item_key for f in store.saved)[-2:] == ["lab/d", "lab/e"]
    assert not any("at once" in f.item.headline for f in store.saved)      # nothing written off
    assert w.health()["waiting"] == 0


async def test_a_burst_written_off_while_held_is_still_written_off_later():
    names = [f"p{n:02d}" for n in range(12, 0, -1)]
    hub = Hub({"lab": [row(n) for n in names] + [row("old")]})
    w, model, store = watch(hub, model=Model(left=0))
    await w.check()
    assert store.saved == [] and w.health()["waiting"] == 12
    model.left = 40
    await w.check()
    assert [f.item.item_key for f in store.saved[:3]] == ["lab/p12", "lab/p11", "lab/p10"]
    assert "9 more new repositories at once" in store.saved[3].item.headline
    assert w.health()["waiting"] == 0 and len(model.calls) == 1 + 6


async def test_a_watch_that_stopped_checking_is_failing_not_on():
    clock = Clock(NOW)
    w, _, _ = watch(Hub({"lab": [row("old")]}), clock=clock)
    await w.check()
    assert w.health()["state"] == "on" and w.health()["stalled"] is None
    clock.t = NOW + timedelta(seconds=3 * 1800 + 60)
    h = w.health()
    assert h["state"] == "failing" and h["stalled"].startswith("No check has finished since Dec 27")
    await w.check()
    assert w.health()["state"] == "on"


async def test_a_start_reads_the_memory_again():
    store = Store(seen={"lab": {"owner_id": 7, "repos": ["old"]}})
    reads = [0]
    real = store.repo_seen

    async def counted():
        reads[0] += 1
        return await real()
    store.repo_seen = counted

    async def stop(_s):
        raise asyncio.CancelledError

    w, _, _ = watch(Hub({"lab": [row("old")]}), store=store)
    w._sleep = stop
    for _ in range(2):                               # a lease lost and taken again
        try:
            await w.run()
        except asyncio.CancelledError:
            pass
    assert reads[0] == 2 and w.began_at is not None


async def test_a_raw_document_download_is_capped():
    import httpx
    big = b"x" * (W.MAX_RAW_BYTES * 5)

    def handler(request):
        if "raw" in request.headers.get("accept", ""):
            return httpx.Response(200, content=big, headers={"x-ratelimit-remaining": "41"})
        return httpx.Response(200, json={"ok": True})

    get = W.HttpGet()
    get._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    status, text, headers = await get("https://api.github.com/x", {"Accept": "application/vnd.github.raw"})
    assert status == 200 and len(text) == W.MAX_RAW_BYTES and headers["x-ratelimit-remaining"] == "41"
    status, body, _ = await get("https://api.github.com/y", {"Accept": "application/vnd.github+json"})
    assert status == 200 and body == {"ok": True}
    await get._client.aclose()


# -- a repo-watch call never holds a live call back

async def test_repo_failures_never_pause_the_live_model():
    from tests.path_a.listen.test_one_read import FAST, MAIN, Gem, make as make_two, read
    fast, main = Gem(FAST, fail="timeout"), Gem(MAIN, fail="timeout")
    llm, _, _ = make_two(fast, main, key="")
    t = [0.0]
    llm._mono = lambda: t[0]
    for _ in range(L.GEMINI_FAILS_TO_PAUSE * 3):     # an awkward repository, three times over
        d, _, err, _ = await llm.repo_json("sys", "user", R.VERDICT_SCHEMA,
                                           stage="repo_verdict", main=True)
        assert d is None and err == "gemini error: timeout"
        d, _, err, _ = await llm.repo_json("sys", "user", R.SCAN_SCHEMA, stage="repo_scan")
        assert d is None and err.startswith("gemini error")
    assert not llm._gem_paused_until and not llm._gem_fails
    main.fail = fast.fail = None
    main.answer = fast.answer = __import__("json").dumps(GOOD)
    v, st = await read(llm)                          # a live headline is read at once
    assert v is not None and st.reason != L.GEMINI_PAUSED


async def test_a_repo_call_obeys_a_live_pause_and_does_not_lengthen_or_end_it():
    from tests.path_a.listen.test_one_read import FAST, MAIN, Gem, make as make_two, read
    fast, main = Gem(FAST, fail="timeout"), Gem(MAIN, fail="timeout")
    llm, _, _ = make_two(fast, main, key="")
    t = [0.0]
    llm._mono = lambda: t[0]
    for _ in range(L.GEMINI_FAILS_TO_PAUSE):         # live failures: paused
        await read(llm)
    until = dict(llm._gem_paused_until)
    assert until and main.calls == 3
    d, _, err, cost = await llm.repo_json("sys", "user", R.VERDICT_SCHEMA,
                                          stage="repo_verdict", main=True)
    assert (d, err, cost) == (None, L.GEMINI_PAUSED, 0.0) and main.calls == 3     # not sent
    assert llm._gem_paused_until == until
    # after the pause a repo call that fails, or answers, leaves the live count as it is
    t[0] = L.GEMINI_PAUSE_S + 1
    fails, pause_s = dict(llm._gem_fails), dict(llm._gem_pause_s)
    await llm.repo_json("sys", "user", R.VERDICT_SCHEMA, stage="repo_verdict", main=True)
    assert llm._gem_paused_until == until and llm._gem_fails == fails
    main.fail, main.answer = None, __import__("json").dumps(VERDICT)
    d, *_ = await llm.repo_json("sys", "user", R.VERDICT_SCHEMA, stage="repo_verdict", main=True)
    assert d["stance"] == "bullish"
    assert llm._gem_fails == fails and llm._gem_pause_s == pause_s


async def test_a_repo_call_on_the_free_tier_leaves_its_busy_marks_alone():
    llm, post, _ = make([(429, "rate")] * 6, s=settings())
    d, _, err, _ = await llm.repo_json("sys", "user", R.SCAN_SCHEMA, stage="repo_scan")
    assert d is None and err
    assert not llm.free_busy() and llm._free_down_until == 0.0


async def test_the_service_says_at_once_why_the_watch_is_not_running_here():
    clock = Clock(et(2026, 12, 22, 12, 0))
    svc, state, _, _ = make_svc(clock)
    svc.parts.repos = Stub()
    await svc.step()
    assert svc.snapshot()["repos"]["state"] == "on"
    state.held = False
    await svc.step()
    block = svc.snapshot()["repos"]
    assert block["state"] == "failing" and "run lock" in block["stalled"]
    state.held = True
    state.settings = replace(state.settings, enabled=False)
    await svc.step()
    block = svc.snapshot()["repos"]
    assert block["state"] == "off" and block["stalled"] is None


# ------------------------------------------------- review 2026-12-27, round 2 --

async def test_a_blocked_repository_is_an_error_after_three_tries_and_the_queue_moves_on():
    # GitHub answers 403 for a repository it has blocked (or a file too large), with
    # requests to spare. That is not the request limit: it must not hold the others.
    hub = Hub({"lab": [row("blocked"), row("old")]})
    hub.doc_fail, hub.doc_fail_for = [403] * 20, "blocked"
    hub.remaining = 4000
    w, model, store = watch(hub)
    await w.check()
    assert store.saved == [] and w.health()["waiting"] == 1
    assert "request limit" not in w.health()["waiting_why"] and w.health()["faults"] == []
    hub.listings["lab"] = [row("good2"), row("good1")] + hub.listings["lab"]   # published after it
    await w.check()
    await w.check()
    by = {f.item.item_key: f.outcome for f in store.saved}
    assert by == {"lab/blocked": "error", "lab/good1": "noted", "lab/good2": "noted"}
    assert w.health()["waiting"] == 0 and w.health()["faults"] == []
    blocked = next(f for f in store.saved if f.item.item_key == "lab/blocked")
    assert "HTTP 403" in blocked.steps[1].reason
    assert model.calls.count(("repo_scan", False)) == 3          # one scan each, never again


async def test_the_client_tells_a_limit_from_a_refusal():
    answers = [
        (403, {"message": "API rate limit exceeded"}, {"x-ratelimit-remaining": "0"}),      # the limit
        (403, {"message": "secondary rate limit"}, {"Retry-After": "60", "x-ratelimit-remaining": "4000"}),
        (429, None, {}),
        (403, {"message": "Repository access blocked"}, {"x-ratelimit-remaining": "3999"}),  # a refusal
        (403, {"message": "too large"}, {}),                     # no header: not known to be the limit
        (200, [], {"x-ratelimit-remaining": "3998"}),
    ]

    async def get(url, headers):
        return answers.pop(0)

    gh = R.GitHub(get, "")
    seen = []
    for _ in range(6):
        await gh.org_repos("lab")
        seen.append(gh.limits)
    assert seen == [1, 2, 3, 3, 3, 3] and gh.remaining == 3998


async def test_a_cut_listing_does_not_call_an_older_repository_new_when_one_is_deleted():
    def at(name, created):
        return row(name, created=created)
    newest = [at(f"n{i}", f"2026-06-0{i + 1}T00:00:00Z") for i in range(5)]
    mono = [0.0]
    hub = Hub({"big": (200, newest, False)})
    w, model, store = watch(hub, sources=[src("big")], store=Store(seen={}))
    w._mono = lambda: mono[0]
    await w.check()
    # one of the newest is deleted: an older one slides into the cut listing
    hub.listings["big"] = (200, newest[1:] + [at("slid-in", "2021-01-01T00:00:00Z")], False)
    mono[0] = W.FULL_EVERY_S
    await w.check()
    assert store.saved == [] and model.calls == []
    # and one really created since is still found by the whole listing
    hub.listings["big"] = (200, [at("fresh", "2026-12-27T00:00:00Z")] + newest[1:], False)
    mono[0] = 2 * W.FULL_EVERY_S
    await w.check()
    assert [f.item.item_key for f in store.saved] == ["big/fresh"]
