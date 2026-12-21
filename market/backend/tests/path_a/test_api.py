"""Path A routes on a standalone FastAPI app (the router is not mounted in main.py)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as config
from app.config import Settings
from app.path_a import api, webhook as wh
from app.path_a.movers_map import MoversMap
from app.path_a.store import PathAStore
from tests.path_a.test_store import FakePostgrest

SECRET = "api-test-secret-0123456789"
ADMIN = "admin-token-for-tests"


class Loop:
    def __init__(self):
        self.got = []

    def submit_event(self, ticker, item, key):
        self.got.append((ticker, key))
        return True

    def status(self):
        return {"enabled": False, "shadow": True}


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(config, "_cached",
                        Settings(auth_enabled=True, admin_api_token=ADMIN))


@pytest.fixture
def env(auth_on):
    fake = FakePostgrest()
    store = PathAStore(fake)
    intake = wh.WebhookIntake(secrets={"reflex": SECRET}, store=store,
                              movers=MoversMap.builtin())
    app = FastAPI()
    app.include_router(api.router)
    app.state.path_a_intake = intake
    app.state.path_a_store = store
    app.state.path_a_loop = Loop()
    return TestClient(app), app, fake


def post(client, b, *, secret=SECRET, ts=None, raw=None, headers=None):
    data = raw if raw is not None else json.dumps(b).encode()
    ts = str(int(datetime.now(timezone.utc).timestamp())) if ts is None else str(ts)
    h = {"X-PathA-Source": "reflex", "X-PathA-Timestamp": ts,
         "X-PathA-Signature": wh.sign(secret, ts, data), "Content-Type": "application/json"}
    h.update(headers or {})
    return client.post("/simmer/path-a/events", content=data, headers=h)


def event(**kw):
    b = {"id": "e1", "source": "reflex", "headline": "Nvidia unveils new chip",
         "published_at": datetime.now(timezone.utc).isoformat()}
    b.update(kw)
    return b


def test_good_signature_accepted_and_dispatched(env):
    client, app, fake = env
    r = post(client, event())
    assert r.status_code == 202 and r.json()["matched"] == {"NVDA": "dispatched"}
    assert app.state.path_a_loop.got == [("NVDA", "reflex:e1")]


def test_bad_signature_401(env):
    client, app, _ = env
    r = post(client, event(), secret="wrong-secret-0123456789")
    assert r.status_code == 401 and r.json() == {"ok": False, "error": "unauthorized"}
    assert app.state.path_a_loop.got == []


def test_stale_timestamp_401(env):
    client, _, _ = env
    old = int(datetime.now(timezone.utc).timestamp()) - 600
    assert post(client, event(), ts=old).status_code == 401


def test_replay_and_duplicate_id(env):
    client, app, fake = env
    b = event()
    data = json.dumps(b).encode()
    ts = str(int(datetime.now(timezone.utc).timestamp()))
    assert post(client, b, raw=data, ts=ts).status_code == 202
    r = post(client, b, raw=data, ts=ts)                         # exact replay
    assert r.status_code == 200 and r.json()["duplicate"]
    r = post(client, event(headline="Nvidia different text"))     # same (source, id)
    assert r.status_code == 200 and r.json()["duplicate"]
    assert len(app.state.path_a_loop.got) == 1 and len(fake.tables["pa_events"]) == 1


def test_oversized_body_413_before_auth(env):
    client, _, fake = env
    big = b"{" + b" " * (wh.MAX_BODY_BYTES + 1) + b"}"
    r = post(client, None, raw=big)
    assert r.status_code == 413 and "pa_events" not in fake.tables


def test_matching_by_alias(env):
    client, app, _ = env
    r = post(client, event(id="e2", headline="Regulators probe the automaker",
                           companies=["Tesla Inc"]))
    assert r.json()["matched"] == {"TSLA": "dispatched"}


def test_no_intake_503():
    app = FastAPI()
    app.include_router(api.router)
    r = TestClient(app).post("/simmer/path-a/events", content=b"{}")
    assert r.status_code == 503


def test_webhook_needs_no_user_auth_but_ignores_admin_token(env):
    """The admin token is not an alternative to HMAC on the webhook."""
    client, _, _ = env
    r = client.post("/simmer/path-a/events", content=json.dumps(event()).encode(),
                    headers={"X-Admin-Token": ADMIN})
    assert r.status_code == 401


# ------------------------------------------------------------- admin gate ----

@pytest.mark.parametrize("path", ["/simmer/path-a/status", "/simmer/path-a/signals"])
def test_admin_gate_refusals(env, path):
    client, _, _ = env
    assert client.get(path).status_code == 401                          # no credentials
    assert client.get(path, headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer not-a-jwt"}).status_code in (
        401, 403)


@pytest.mark.parametrize("path", ["/simmer/path-a/status", "/simmer/path-a/signals"])
def test_admin_gate_uses_require_admin(path):
    """Same dependency as /simmer/overnight/resync — not the user-access gate."""
    from app.auth import require_admin
    route = next(r for r in api.router.routes if getattr(r, "path", "") == path)
    assert any(d.dependency is require_admin for d in route.dependencies)


def test_signed_in_non_admin_user_refused(env, monkeypatch):
    import app.auth as auth
    client, _, _ = env
    monkeypatch.setattr(auth, "_decode", lambda tok: {"sub": "u1", "email": "u@x"})
    r = client.get("/simmer/path-a/signals", headers={"Authorization": "Bearer t"})
    assert r.status_code == 403


def test_admin_sees_status_and_signals(env):
    client, app, fake = env
    post(client, event())
    fake.tables["pa_signals"] = [{"ticker": "NVDA", "ts": "2026-12-21T15:00:00+00:00",
                                  "state": "go"}]
    h = {"X-Admin-Token": ADMIN}
    s = client.get("/simmer/path-a/status", headers=h).json()
    assert s["loop"] == {"enabled": False, "shadow": True}
    assert s["intake"]["counters"]["dispatched"] == 1
    sig = client.get("/simmer/path-a/signals?ticker=nvda&limit=5", headers=h)
    assert sig.status_code == 200 and sig.json()["count"] == 1
    assert client.get("/simmer/path-a/signals?limit=0", headers=h).status_code == 422
    fake.down = True
    assert client.get("/simmer/path-a/signals", headers=h).status_code == 503
