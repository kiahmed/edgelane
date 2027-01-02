"""Readiness-alert email: the body mirrors the card, and fan-out emails ONLY
opted-in users (notify_email), best-effort (a send failure never breaks fanout)."""
from __future__ import annotations

import pytest

from app import alert_mail, emailer, simmer_email
from app import simmer_watcher as sw
from app import supabase_admin

from .conftest import EXP, readiness_env


def _ready(structure="bull_put", score=80.0):
    env = readiness_env(score=score, structure=structure)
    env["symbol"] = "MSTR"
    env["expiration"] = EXP
    env["structure"] = structure
    env["strikes"] = {"short": 340, "long": 330, "width": 10}
    env["credit_fill"] = 1.15
    env["credit_mid"] = 1.28
    env["max_loss"] = 8.85
    env["pop_breakeven"] = 0.82
    env["expected_value"] = 0.121
    env["alpha"] = 0.0137
    env["management"] = {"profit_target_pct": 50.0, "manage_dte": 21, "stop_credit_multiple": 2.0}
    return env


# ── Renderer ────────────────────────────────────────────────────────────────
def test_render_has_all_card_fields():
    subj, html = simmer_email.render_readiness_email(_ready(), app_url="https://x.test")
    assert "MSTR" in subj and "Bull Put" in subj and "80/100" in subj
    for token in ("340 / 330", "10 wide", "achievable", "advertised", "$8.85",
                  "82%", "Take profit", "21 DTE", "2× credit", "Open in Simmer",
                  f"exp {EXP}", "Expiry"):   # expiry must be present + prominent
        assert token in html, token


def test_render_condor_strikes():
    env = _ready(structure="iron_condor")
    env["strikes"] = {"put": {"short": 320, "long": 310}, "call": {"short": 380, "long": 390}}
    _, html = simmer_email.render_readiness_email(env)
    assert "P 320/310" in html and "C 380/390" in html


def test_render_earnings_note_when_in_window():
    env = _ready()
    env["earnings"] = {"in_window": True, "direction": "bullish", "confidence": 0.7,
                       "close_before_print": True}
    _, html = simmer_email.render_readiness_email(env)
    assert "Earnings in the tenor" in html and "CLOSE BEFORE THE PRINT" in html


# ── Fan-out email gating ────────────────────────────────────────────────────
@pytest.fixture()
def wired(monkeypatch):
    """One watcher; toggle notify_email per test. Captures emails + inserts."""
    sent: list[tuple[str, str]] = []
    inserts: list[dict] = []
    cfg = {"notify_email": True}
    open_alert = {"rows": []}   # what _has_open_alert sees (empty = none outstanding)

    async def fake_select_many(table, select="*", filters=None, **kw):
        if table == "simmer_alerts":
            return open_alert["rows"]          # dedup probe
        if table == "simmer_settings":
            return [cfg]                       # what the mail step asks
        return [{"user_id": "u1", "expiration": None}]   # watchlist

    async def fake_select_one(table, key, value, select):
        return {"min_score": 0, **cfg}

    async def fake_insert(table, row):
        inserts.append(row)
        return True

    async def fake_email(user_id):
        return "trader@example.com"

    async def fake_send(to, subject, html, **kw):
        sent.append((to, kw.get("from_email", "")))
        return True

    monkeypatch.setattr(supabase_admin, "select_many", fake_select_many)
    monkeypatch.setattr(supabase_admin, "_select_one", fake_select_one)
    monkeypatch.setattr(supabase_admin, "insert_unique", fake_insert)
    monkeypatch.setattr(supabase_admin, "get_user_email", fake_email)
    monkeypatch.setattr(emailer, "send_email", fake_send)
    monkeypatch.setattr(alert_mail, "AGAIN_S", (0.0, 0.0))
    alert_mail._faults.clear()
    return {"sent": sent, "inserts": inserts, "cfg": cfg, "open_alert": open_alert}


async def test_optin_user_gets_email_with_product_sender(wired):
    await sw.fanout_alert(_ready(), {"state": "contango", "calm": True})
    await alert_mail.drain()
    assert len(wired["sent"]) == 1
    to, frm = wired["sent"][0]
    assert to == "trader@example.com"
    assert "facades.trade" in frm and "Simmer" in frm   # product-specific sender


async def test_optout_user_gets_no_email(wired):
    wired["cfg"]["notify_email"] = False
    await sw.fanout_alert(_ready(), {"state": "contango", "calm": True})
    await alert_mail.drain()
    assert wired["sent"] == []
    assert len(wired["inserts"]) == 1                     # in-app row still written


async def test_email_failure_never_breaks_fanout(wired, monkeypatch):
    async def boom(user_id):
        raise RuntimeError("gotrue down")
    monkeypatch.setattr(supabase_admin, "get_user_email", boom)
    n = await sw.fanout_alert(_ready(), {"state": "contango", "calm": True})
    await alert_mail.drain()
    assert n == 1                                         # insert still counted
    assert wired["sent"] == []


async def test_open_alert_suppresses_duplicate_and_email(wired):
    # User already has an UNACKNOWLEDGED alert for this symbol+expiry (e.g. after
    # a watcher restart re-fired). No second row, no repeat email.
    wired["open_alert"]["rows"] = [{"id": "existing"}]
    n = await sw.fanout_alert(_ready(), {"state": "contango", "calm": True})
    await alert_mail.drain()
    assert n == 0
    assert wired["inserts"] == []
    assert wired["sent"] == []


# ── Escaping (defense-in-depth for future untrusted fields) ─────────────────
def test_render_escapes_untrusted_text():
    env = _ready()
    env["symbol"] = "AB<x>"                    # uppercased → AB<X> before escaping
    env["earnings"] = {"in_window": True, "direction": "<script>alert(1)</script>",
                       "confidence": 0.5, "close_before_print": True}
    _, html = simmer_email.render_readiness_email(env)
    # direction (not uppercased) proves tag escaping end-to-end
    assert "<script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    # symbol angle brackets escaped too (case-insensitive on the letter)
    assert "AB<" not in html and "AB&lt;" in html


# ── Every alert, one switch and a box per kind (owner, 2027-01-01) ──────────
def _row(state, path=None, **p):
    return {"user_id": "u1", "symbol": "NVDA", "expiration": "2027-01-08", "score": 78.0, "state": state,
            "structure": "sell_bull_put", "payload": {**({"path": path} if path else {}), **p}}


@pytest.mark.parametrize("row,kind", [
    (_row("ready"), "watchlist"), (_row("exit"), "watchlist"), (_row("trial", "news_trial"), "watchlist"),
    (_row("overnight", "overnight"), "overnight"), (_row("exit", "overnight"), "overnight"),
    (_row("bitcoin", "bitcoin"), "crypto")])
async def test_each_kind_follows_its_own_box_and_the_switch(wired, row, kind):
    cfg = wired["cfg"]
    assert alert_mail.kind_of(row) == kind
    for prefs, sent in (({}, 1), ({"email": {kind: True}}, 1), ({"email": {kind: False}}, 0),
                        ({"email": {k: False for k in alert_mail.KINDS if k != kind}}, 1)):
        cfg["prefs"], wired["sent"][:] = prefs, []
        assert (await alert_mail.mail_alert(row))[0] == ("sent" if sent else "off") and len(wired["sent"]) == sent
    cfg["notify_email"], cfg["prefs"], wired["sent"][:] = False, {"email": {kind: True}}, []
    assert (await alert_mail.mail_alert(row))[0] == "off" and not wired["sent"]


async def test_a_failed_email_is_tried_again_and_said(wired, monkeypatch):
    tries = []

    async def down(*a, **kw):
        tries.append(1)
        return len(tries) > 3
    monkeypatch.setattr(emailer, "send_email", down)
    alert_mail.mail_soon(_row("exit"))
    await alert_mail.drain()
    assert len(tries) == 3 and "did not take it" in alert_mail.fault_of("u1")
    alert_mail.mail_soon(_row("exit"))
    await alert_mail.drain()
    assert alert_mail.fault_of("u1") is None


async def test_no_answer_is_not_sent_twice_and_an_unwanted_kind_hides_no_fault(wired, monkeypatch):
    tries = []

    async def silent(*a, **kw):
        tries.append(1)
        return None
    monkeypatch.setattr(emailer, "send_email", silent)
    alert_mail.mail_soon(_row("exit"))
    await alert_mail.drain()
    assert len(tries) == 1 and "did not answer" in alert_mail.fault_of("u1")
    wired["cfg"]["prefs"] = {"email": {"overnight": False}}
    alert_mail.mail_soon(_row("overnight", "overnight"))
    await alert_mail.drain()
    assert "did not answer" in alert_mail.fault_of("u1")


async def test_an_alert_whose_write_gave_no_answer_is_mailed_if_it_is_there(wired, monkeypatch):
    made = []

    async def lost(table, row):
        made.append(row)
        return None
    monkeypatch.setattr(supabase_admin, "insert_unique", lost)
    row = {k: v for k, v in _row("exit").items()}
    wired["open_alert"]["rows"] = [{"id": "there"}]
    assert await sw._place_alert(row) is None
    await alert_mail.drain()
    assert len(wired["sent"]) == 1 and made[0]["id"]
    wired["open_alert"]["rows"], wired["sent"][:] = [], []
    await sw._place_alert(row)
    await alert_mail.drain()
    assert not wired["sent"]


def test_a_failed_goodbye_is_a_sent_mail(monkeypatch):
    import smtplib
    from types import SimpleNamespace

    class Server:
        bad = None

        def __init__(self, *a, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): raise smtplib.SMTPServerDisconnected("quit")
        def ehlo(self): pass
        def send_message(self, *a, **kw):
            if self.bad:
                raise self.bad
    monkeypatch.setattr(smtplib, "SMTP", Server)
    st = SimpleNamespace(smtp_host="h", smtp_port=1, smtp_use_ssl=False, smtp_starttls=False, smtp_user="", smtp_password="")
    send = lambda: emailer._send_smtp(st, "a@b.c", "s", "h", None, None, "X <x@y.z>")      # noqa: E731
    assert send() is True
    Server.__exit__ = lambda self, *a: None
    for bad, want in ((TimeoutError(), None), (smtplib.SMTPDataError(550, b"no"), False),
                      (smtplib.SMTPRecipientsRefused({}), False), (smtplib.SMTPServerDisconnected("x"), None)):
        Server.bad = bad
        assert send() is want


async def test_an_unreadable_setting_is_a_fault_not_a_no(wired, monkeypatch):
    async def none(*a, **kw):
        return None
    monkeypatch.setattr(supabase_admin, "select_many", none)
    how, why = await alert_mail.mail_alert(_row("exit"))
    assert how == "failed" and "could not be read" in why


def test_what_each_email_says():
    r = simmer_email.render_alert_email
    for row in (_row("exit"), {**_row("ready"), "payload": _ready()}):
        assert "Alert of Fri Jan 01, 09:30 PM ET" in r({**row, "created_at": "2027-01-02T02:30:00+00:00"})[1]
    assert r({**_row("exit"), "payload": ["odd"]})[0].startswith("Simmer · NVDA")
    s, h = r(_row("exit", exit={"from_structure": "bull_put", "reason": "Dropped <b>"}))
    assert s == "Simmer · NVDA: Bull Put Spread is off" and "Dropped &lt;b&gt;" in h
    s, h = r(_row("overnight", "overnight", one_liner="beat and raise"))
    assert s == "Simmer · NVDA overnight: sell a bull put (78/100)" and "beat and raise" in h
    s, h = r(_row("trial", side="call", strike=135, entry=2.5))
    assert s == "Simmer · NVDA test trade: long call 135 at $2.50" and "no order" in h
    s, h = r(_row("bitcoin", title="Bitcoin SELL at $46,000", text="Why: a\n- b"), app_url="https://x.test")
    assert s == "Simmer · Bitcoin SELL at $46,000" and "Why: a" in h and "- b" in h and "https://x.test" in h
    assert r({"user_id": "u1", "symbol": "X", "state": "odd", "payload": None})[0] == "Simmer · X: odd"


def test_only_known_boxes_are_saved():
    from fastapi import HTTPException
    from app.routes.simmer import sanitize_settings
    assert sanitize_settings({"prefs": {"email": {"crypto": False}}}) == {"prefs": {"email": {"crypto": False}}}
    for bad in ({}, {"email": {"stocks": True}}, {"email": {"crypto": "no"}}, "x", {"email": None}):
        with pytest.raises(HTTPException):
            sanitize_settings({"prefs": bad})


def test_no_log_names_the_whole_address(monkeypatch, caplog):
    import asyncio
    import smtplib
    from types import SimpleNamespace
    who, back = "Jane.Doe@example.com", "Cus.Tomer@example.org"

    def refuse(*a, **kw):
        raise smtplib.SMTPRecipientsRefused({who.lower(): (550, f"no such user, {back}".encode())})
    monkeypatch.setattr(smtplib, "SMTP", refuse)
    st = SimpleNamespace(smtp_host="h", smtp_port=1, smtp_use_ssl=False, smtp_starttls=False, smtp_user="",
                         smtp_password="", brevo_api_key="k", contact_from_email="X <x@y.z>")
    assert emailer._send_smtp(st, who, "s", "h", f"Cus <{back}>", None, "X <x@y.z>") is False

    class Http:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def post(self, *a, **kw): return SimpleNamespace(status_code=400, text=f"{who} or {back} is not valid")
    monkeypatch.setattr(emailer.httpx, "AsyncClient", Http)
    assert asyncio.run(emailer._send_brevo(st, who, "s", "h", f"Cus <{back}>", None, "X <x@y.z>")) is False

    async def broken(*a, **kw):
        raise RuntimeError(f"for {who}, {back}")
    Http.post = broken
    assert asyncio.run(emailer._send_brevo(st, who, "s", "h", f"Cus <{back}>", None, "X <x@y.z>")) is False
    monkeypatch.setattr(emailer, "get_settings", lambda: st)
    monkeypatch.setattr(emailer, "_provider", lambda s: "")
    assert asyncio.run(emailer.send_email(who, "s", "h")) is False
    said = caplog.text.lower()
    assert said.count("c***@example.org") == 3 and "cus.tomer" not in said
    assert said.count("j***@example.com") >= 5 and "jane.doe" not in said
