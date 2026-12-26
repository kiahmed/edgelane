"""A source can be removed for good, and a switched-off source is still listed (owner,
2026-12-26; spec §18.28).

Before this the ticker's list showed only the switched-on rows: a source switched off
by hand, or by the X account check, vanished from the page and could not be switched
back on — and nothing could be removed at all.
"""
from __future__ import annotations

from datetime import date

from app.path_a.listen.models import REMOVED_RE, SourceRow, removed_mark
from app.path_a.listen.store import ListenStore
from tests.path_a.listen.test_x_recheck import (ApiStore, SvcStore, client, off, service,
                                                verifier)

DAY = date(2026, 12, 26)
URL = "/simmer/path-a/listen/sources/remove"


# ------------------------------------------------------------------ the mark --

def test_the_removed_mark_hides_a_row_and_keeps_its_old_note():
    note = removed_mark("[x:no 2026-12-25 name/bio doesn't name Strategy Inc]", DAY)
    assert note.startswith("[removed 2026-12-26 by hand] [x:no 2026-12-25")
    assert SourceRow("MSTR", "x", "microstrategy", enabled=False, note=note).removed
    assert removed_mark(None, DAY) == "[removed 2026-12-26 by hand]"
    assert removed_mark(note, DAY).count("[removed") == 1            # never stacked
    assert len(removed_mark("x" * 400, DAY)) == 300
    # an ordinary row, and one that merely mentions the word, are not removed
    assert not SourceRow("MSTR", "x", "saylor").removed
    assert not SourceRow("MSTR", "x", "saylor", note="removed from the board").removed
    assert REMOVED_RE.search("[removed 2026-12-26 by hand]")


def test_the_account_check_never_judges_a_removed_row_again():
    v, _ = verifier({})
    rejected = off("MSTR", "microstrategy", why="name/bio doesn't name Strategy Inc")
    gone = SourceRow("MSTR", "x", "microstrategy2", enabled=False,
                     note=removed_mark(rejected.note, DAY))
    assert [s.handle for s in v.switched_off([rejected, gone], due_only=False)] == \
        ["microstrategy"]


# ------------------------------------------------------------------ the store --

class Table:
    """pa_sources as the store uses it: one row per (ticker, platform, handle)."""

    def __init__(self):
        self.rows: dict[tuple, dict] = {}
        self.deleted = 0

    @staticmethod
    def _key(r):
        return (r["ticker"], r["platform"], r["handle"])

    async def insert_row_ignore_duplicates(self, table, row, on_conflict):
        self.rows.setdefault(self._key(row), {"enabled": True, "note": None, **row})
        return True

    async def upsert_row(self, table, row, on_conflict):
        self.rows[self._key(row)] = {**self.rows.get(self._key(row), {}), **row}
        return True

    async def update_rows(self, table, filters, values):
        for r in self.rows.values():
            if all(f"eq.{r.get(k)}" == v for k, v in filters.items()):
                r.update(values)
        return True

    async def delete_rows(self, table, filters):
        self.deleted += 1
        return True

    async def select_many(self, table, **kw):
        return list(self.rows.values())


async def test_a_removed_source_never_comes_back_whoever_added_it():
    """Review 2026-12-26: found by the list → removed → added by hand → removed →
    the list is rebuilt. Deleting the hand-added row let the rebuild add it again,
    switched on."""
    t = Table()
    st = ListenStore(t)
    found = {"ticker": "MSTR", "platform": "x", "handle": "microstrategy"}

    async def state():
        (row,) = await st.sources(ticker="MSTR")
        return row.origin, row.enabled, row.removed

    await st.upsert_auto_sources([found])
    assert await state() == ("auto", True, False)
    assert await st.mark_source_removed("mstr", "x", "microstrategy",
                                        removed_mark(None, DAY)) is True
    assert await state() == ("auto", False, True)
    await st.upsert_auto_sources([found])                        # the weekly rebuild
    assert await state() == ("auto", False, True)
    # the undo: added again by hand, the mark is gone and it is the owner's
    await st.upsert_manual_source({**found, "enabled": True, "note": None})
    assert await state() == ("manual", True, False)
    # removed again, and rebuilt: still removed (the row is kept, never deleted)
    await st.mark_source_removed("MSTR", "x", "microstrategy", removed_mark(None, DAY))
    await st.upsert_auto_sources([found])
    assert await state() == ("manual", False, True)
    assert t.deleted == 0 and not hasattr(st, "delete_source")


# ---------------------------------------------------------------- the service --

ROWS = [
    SourceRow("TSLA", "x", "aaa_on"),
    off("TSLA", "aaa_rejected", why="2939 followers < 5000"),
    SourceRow("TSLA", "x", "aaa_byhand", origin="manual", enabled=False),
    SourceRow("TSLA", "x", "aaa_gone", enabled=False,
              note=removed_mark("[x:no 2026-12-25 not found]", DAY)),
    SourceRow("TSLA", "wire", "Business Wire"),
]


async def test_the_ticker_list_shows_switched_off_rows_and_never_a_removed_one():
    s, _, _, _ = service(list(ROWS), {})
    await s.step()
    d = await s.ticker_detail("TSLA")
    got = [(r["handle"], r["enabled"], r["coverage"]["state"]) for r in d["sources"]]
    # switched on first, then the ones switched off; the removed row is nowhere
    assert [g[0] for g in got] == ["aaa_on", "Business Wire", "aaa_rejected", "aaa_byhand"]
    assert got[2] == ("aaa_rejected", False, "rejected")
    assert got[3] == ("aaa_byhand", False, "off")
    assert "2939 followers" in d["sources"][2]["coverage"]["text"]
    assert d["coverage"]["rejected"] == 1 and d["coverage"]["off"] == 1
    assert d["coverage"]["not_read"] == sum(
        1 for r in d["sources"] if r["coverage"]["state"] in ("listed", "held"))
    # what is listened to is still only the switched-on rows
    assert [x.handle for x in s.sources] == ["aaa_on", "Business Wire"]
    assert "aaa_gone" not in [x.handle for x in s.all_sources]
    assert [x.handle for x in s.off_x] == ["aaa_rejected"]            # judged again
    await s.shutdown()


async def test_a_saved_change_shows_at_once():
    s, _, _, _ = service(list(ROWS), {})
    await s.step()
    s.patch_source("tsla", "x", "aaa_on", enabled=False)
    assert [x.handle for x in s.sources] == ["Business Wire"]
    s.patch_source("TSLA", "x", "aaa_rejected", enabled=True, note="[x:no 2026-12-26 by hand; x]")
    row = next(x for x in s.all_sources if x.handle == "aaa_rejected")
    assert row.enabled and row.note.startswith("[x:no 2026-12-26 by hand")
    s.patch_source("TSLA", "x", "aaa_byhand", drop=True)
    d = await s.ticker_detail("TSLA")
    assert [r["handle"] for r in d["sources"]] == ["aaa_rejected", "Business Wire", "aaa_on"]
    s.patch_source("TSLA", "x", "nobody", drop=True)                   # unknown: nothing
    assert len(s.all_sources) == 3
    await s.shutdown()


# -------------------------------------------------------------------- the API --

class RemoveStore(ApiStore):
    def __init__(self, rows):
        super().__init__(rows)
        self.marked: list[tuple] = []
        self.ok = True

    async def mark_source_removed(self, ticker, platform, handle, note):
        self.marked.append((ticker, platform, handle, note))
        return self.ok


def api(monkeypatch, rows, **kw):
    c, svc = client(monkeypatch, rows, **kw)
    svc.store = RemoveStore(rows)
    svc.patched = []
    svc.patch_source = lambda t, p, h, **k: svc.patched.append((t, p, h, k))
    return c, svc


def test_removing_a_hand_added_source_hides_it_too(monkeypatch):
    c, svc = api(monkeypatch, [SourceRow("MSTR", "x", "strategy", origin="manual")])
    r = c.post(URL, json={"ticker": "mstr", "platform": "x", "handle": "@Strategy"})
    assert r.status_code == 200 and r.json() == {"ok": True, "removed": True}
    (t, p, h, note), = svc.store.marked
    assert (t, p, h) == ("MSTR", "x", "strategy") and REMOVED_RE.search(note)
    assert svc.patched == [("MSTR", "x", "strategy", {"drop": True})] and svc.refreshes == 1


def test_removing_an_automatic_source_hides_it_so_it_cannot_come_back(monkeypatch):
    rejected = off("MSTR", "microstrategy", why="name/bio doesn't name Strategy Inc")
    c, svc = api(monkeypatch, [rejected, SourceRow("MSTR", "ir", "https://www.strategy.com/ir")])
    r = c.post(URL, json={"ticker": "MSTR", "platform": "x", "handle": "microstrategy"})
    assert r.json() == {"ok": True, "removed": True}
    (t, p, h, note), = svc.store.marked
    assert (t, p, h) == ("MSTR", "x", "microstrategy")
    assert REMOVED_RE.search(note) and "doesn't name Strategy Inc" in note
    # a link is removed the same way (a switched-on automatic row too)
    r = c.post(URL, json={"ticker": "MSTR", "platform": "ir",
                          "handle": "https://www.strategy.com/ir"})
    assert r.status_code == 200 and len(svc.store.marked) == 2


def test_remove_refuses_what_is_not_there_and_reports_a_failed_write(monkeypatch):
    gone = SourceRow("MSTR", "x", "old", enabled=False, note=removed_mark(None, DAY))
    c, svc = api(monkeypatch, [gone, SourceRow("MSTR", "x", "saylor")])
    assert c.post(URL, json={"ticker": "MSTR", "platform": "x", "handle": "nobody"}
                  ).status_code == 404
    assert c.post(URL, json={"ticker": "MSTR", "platform": "x", "handle": "old"}
                  ).status_code == 404                      # already removed
    assert c.post(URL, json={"ticker": "MSTR", "platform": "x", "handle": "bad handle!"}
                  ).status_code == 422
    svc.store.ok = False
    assert c.post(URL, json={"ticker": "MSTR", "platform": "x", "handle": "saylor"}
                  ).status_code == 503
    assert svc.patched == [] and svc.refreshes == 0         # nothing shown as removed
    svc.store.ok, svc.store.fail = True, True               # the rows cannot be read
    assert c.post(URL, json={"ticker": "MSTR", "platform": "x", "handle": "saylor"}
                  ).status_code == 503


def test_remove_is_for_the_admin_only(monkeypatch):
    c, svc = api(monkeypatch, [SourceRow("MSTR", "x", "saylor")],
                 user_={"id": "u-9", "auth": "supabase"})
    r = c.post(URL, json={"ticker": "MSTR", "platform": "x", "handle": "saylor"})
    assert r.status_code in (401, 403) and svc.store.marked == []


def test_a_switch_made_on_the_page_shows_at_once(monkeypatch):
    c, svc = api(monkeypatch, [SourceRow("MSTR", "x", "saylor")])
    c.post("/simmer/path-a/listen/sources/enable",
           json={"ticker": "MSTR", "platform": "x", "handle": "saylor", "enabled": False})
    assert svc.patched == [("MSTR", "x", "saylor", {"enabled": False, "note": None})]


def test_a_removed_source_cannot_be_switched(monkeypatch):
    gone = SourceRow("MSTR", "ir", "https://www.strategy.com/ir", enabled=False,
                     note=removed_mark(None, DAY))
    c, svc = api(monkeypatch, [gone, SourceRow("MSTR", "x", "saylor")])
    r = c.post("/simmer/path-a/listen/sources/enable",
               json={"ticker": "MSTR", "platform": "ir",
                     "handle": "https://www.strategy.com/ir", "enabled": True})
    assert r.status_code == 404 and "removed" in r.json()["detail"]
    assert svc.store.switched == [] and svc.patched == [] and svc.refreshes == 0
    svc.store.fail = True                                    # the rows cannot be read
    r = c.post("/simmer/path-a/listen/sources/enable",
               json={"ticker": "MSTR", "platform": "x", "handle": "saylor", "enabled": False})
    assert r.status_code == 503 and svc.store.switched == []


async def test_a_switched_off_wire_row_does_not_hide_the_feed_that_is_still_read():
    from tests.path_a.listen.test_coverage import LISTENERS, UP
    from app.path_a.listen import coverage as C

    def feeds(rows):
        return [f["key"] for f in C.always_read("MRNA", rows, watched=True,
                                                listeners=LISTENERS, states=UP)]

    on = SourceRow("MRNA", "wire", "Business Wire")
    assert "wire:businesswire" not in feeds([on])            # its row carries the label
    off_row = SourceRow("MRNA", "wire", "Business Wire", enabled=False)
    assert "wire:businesswire" in feeds([off_row])           # still read: shown again
    assert "wire:businesswire" in feeds([])                  # removed: the same
