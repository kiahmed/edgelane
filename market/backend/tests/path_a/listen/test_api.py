"""Listener routes (spec §18.7) on a standalone app: the Simmer-admin gate, validation, 503."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as config
from app.auth import get_current_user
from app.config import Settings
from app.path_a.listen import api

ADMIN_TOKEN = "admin-token-for-tests"


class FakeStore:
    def __init__(self):
        self.manual: list[dict] = []
        self.switched: list[tuple] = []
        self.ok = True

    async def upsert_manual_source(self, row):
        self.manual.append(row)
        return self.ok

    async def set_source_enabled(self, ticker, platform, handle, enabled):
        self.switched.append((ticker, platform, handle, enabled))
        return self.ok

    async def sources(self, *, enabled_only=False, ticker=None):
        return []                    # the hand switch reads the row first (x_verify.hand_mark)


class FakeService:
    def __init__(self):
        self.store = FakeStore()
        self.refreshes = 0

    def snapshot(self):
        return {"enabled": True, "listeners": {"x": {"state": "no_credit"}}, "tickers": {}}

    async def ticker_detail(self, t):
        return None if t == "ZZZ" else {"ticker": t, "items": []}

    async def report(self, days):
        return {"ok": True, "days": days}

    def request_refresh(self):
        self.refreshes += 1


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(config, "_cached",
                        Settings(auth_enabled=True, admin_api_token=ADMIN_TOKEN,
                                 simmer_admin_user_ids="owner-1, other-2"))


def client(user=None, svc=None, wired=True):
    app = FastAPI()
    svc = svc or FakeService()
    app.include_router(api.build_router(get_service=lambda r: svc if wired else None))
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app), svc


OWNER = {"id": "owner-1", "auth": "supabase"}
STRANGER = {"id": "u-9", "auth": "supabase"}


def test_access_reports_admin_flag(auth_on):
    c, _ = client(OWNER)
    assert c.get("/simmer/path-a/listen/access").json() == {"admin": True}
    c, _ = client(STRANGER)
    assert c.get("/simmer/path-a/listen/access").json() == {"admin": False}


def test_non_admin_is_refused(auth_on):
    c, _ = client(STRANGER)
    for path in ("/overview", "/ticker/NVDA", "/report"):
        assert c.get("/simmer/path-a/listen" + path).status_code == 403
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "NVDA", "platform": "x", "handle": "nvidia"})
    assert r.status_code == 403


def test_unauthenticated_is_401(auth_on):
    c, _ = client(None)
    assert c.get("/simmer/path-a/listen/overview").status_code == 401


def test_admin_token_passes(auth_on):
    c, _ = client(None)
    r = c.get("/simmer/path-a/listen/overview", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert r.status_code == 200 and r.json()["listeners"]["x"]["state"] == "no_credit"


def test_owner_reads(auth_on):
    c, _ = client(OWNER)
    assert c.get("/simmer/path-a/listen/ticker/nvda").json() == {"ticker": "NVDA", "items": []}
    assert c.get("/simmer/path-a/listen/ticker/ZZZ").status_code == 404
    assert c.get("/simmer/path-a/listen/ticker/bad%20one").status_code == 422
    assert c.get("/simmer/path-a/listen/report?days=3").json() == {"ok": True, "days": 3}
    assert c.get("/simmer/path-a/listen/report?days=0").status_code == 422


def test_503_until_wired(auth_on):
    c, _ = client(OWNER, wired=False)
    assert c.get("/simmer/path-a/listen/overview").status_code == 503


def test_add_source_normalises_and_refreshes(auth_on):
    c, svc = client(OWNER)
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "panw", "platform": "X", "handle": "@PaloAltoNtwks",
                     "label": "  company   account ", "note": "official"})
    assert r.status_code == 200, r.text
    row = svc.store.manual[-1]
    assert row["ticker"] == "PANW" and row["platform"] == "x" and row["handle"] == "paloaltontwks"
    assert row["label"] == "company account" and svc.refreshes == 1
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "PANW", "platform": "edgar", "handle": "1327567"})
    assert r.status_code == 200 and svc.store.manual[-1]["handle"] == "0001327567"
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "PANW", "platform": "ir",
                     "handle": "https://investors.paloaltonetworks.com/news"})
    assert r.status_code == 200


@pytest.mark.parametrize("body", [
    {"ticker": "PANW", "platform": "tape", "handle": "x"},
    {"ticker": "PANW", "platform": "myspace", "handle": "x"},
    {"ticker": "PA NW", "platform": "x", "handle": "x"},
    {"ticker": "PANW", "platform": "x", "handle": "way_too_long_handle_name"},
    {"ticker": "PANW", "platform": "x", "handle": "bad-char"},
    {"ticker": "PANW", "platform": "edgar", "handle": "abc"},
    {"ticker": "PANW", "platform": "ir", "handle": "http://insecure.example.com"},
    {"ticker": "PANW", "platform": "ir", "handle": "https://" + "a" * 400},
    {"ticker": "PANW", "platform": "rss", "handle": "javascript:alert(1)"},
    {"ticker": "PANW", "platform": "x", "handle": "ok", "weight": 9},
])
def test_add_source_rejects_bad_input(auth_on, body):
    c, svc = client(OWNER)
    r = c.post("/simmer/path-a/listen/sources", json=body)
    assert r.status_code == 422, (body, r.text)
    assert not svc.store.manual


def test_add_source_store_failure_is_503(auth_on):
    svc = FakeService()
    svc.store.ok = False
    c, _ = client(OWNER, svc=svc)
    r = c.post("/simmer/path-a/listen/sources",
               json={"ticker": "PANW", "platform": "x", "handle": "nikesh"})
    assert r.status_code == 503 and svc.refreshes == 0


def test_enable_switch(auth_on):
    c, svc = client(OWNER)
    r = c.post("/simmer/path-a/listen/sources/enable",
               json={"ticker": "nvda", "platform": "x", "handle": "@NVIDIA", "enabled": False})
    assert r.status_code == 200 and r.json() == {"ok": True, "enabled": False}
    assert svc.store.switched == [("NVDA", "x", "nvidia", False)] and svc.refreshes == 1


def test_auth_disabled_is_open(monkeypatch):
    monkeypatch.setattr(config, "_cached", Settings(auth_enabled=False))
    c, _ = client(STRANGER)
    assert c.get("/simmer/path-a/listen/overview").status_code == 200


# ---- GitHub organisations: market-desk sources for the repo watch (FL-1)

def test_a_github_organisation_is_added_paused_and_removed_on_the_desk(auth_on):
    c, svc = client(OWNER)
    svc.nudged = 0
    svc.nudge_repos = lambda: setattr(svc, "nudged", svc.nudged + 1)
    for given in ("Anthropics", "https://github.com/anthropics/", "@anthropics"):
        r = c.post("/simmer/path-a/listen/sources",
                   json={"ticker": "*", "platform": "github", "handle": given})
        assert r.status_code == 200, r.text
        row = svc.store.manual[-1]
        assert (row["ticker"], row["platform"], row["handle"]) == ("*", "github", "anthropics")
    assert svc.nudged == 3                         # the watch looks at it shortly, not in 30 min
    r = c.post("/simmer/path-a/listen/sources/enable",
               json={"ticker": "*", "platform": "github", "handle": "anthropics", "enabled": False})
    assert r.status_code == 200 and svc.store.switched[-1] == ("*", "github", "anthropics", False)
    assert svc.nudged == 4
    # an X source does not wake the repo watch
    c.post("/simmer/path-a/listen/sources", json={"ticker": "*", "platform": "x", "handle": "potus"})
    assert svc.nudged == 4


@pytest.mark.parametrize("body", [
    {"ticker": "NVDA", "platform": "github", "handle": "nvidia"},       # desk only
    {"ticker": "*", "platform": "github", "handle": "bad name"},
    {"ticker": "*", "platform": "github", "handle": "-lead"},
    {"ticker": "*", "platform": "github", "handle": "double--hyphen"},
    {"ticker": "*", "platform": "github", "handle": "a" * 40},
    {"ticker": "*", "platform": "github", "handle": "anthropics/crypto-notes"},   # an org, not a repo
    {"ticker": "*", "platform": "wire", "handle": "businesswire"},      # the desk takes X and GitHub
])
def test_github_source_rejects_bad_input(auth_on, body):
    c, svc = client(OWNER)
    r = c.post("/simmer/path-a/listen/sources", json=body)
    assert r.status_code == 422, (body, r.text)
    assert not svc.store.manual
