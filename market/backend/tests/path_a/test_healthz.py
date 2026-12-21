"""/healthz shows Path A2's state in the simmer role — labels only, nothing sensitive."""
from types import SimpleNamespace

from app import main


async def test_healthz_reports_path_a_in_simmer_role(monkeypatch):
    monkeypatch.setattr(main, "ROLE", "simmer")
    monkeypatch.setattr(main.app.state, "path_a_intake", object(), raising=False)
    monkeypatch.setattr(main.app.state, "path_a_feed", "off", raising=False)
    monkeypatch.setattr(main.app.state, "path_a_loop", SimpleNamespace(_running=True), raising=False)
    out = await main.healthz()
    assert out["path_a"] == {"wired": True, "running": True, "feed": "off"}


async def test_healthz_has_no_path_a_in_core_role(monkeypatch):
    monkeypatch.setattr(main, "ROLE", "core")
    out = await main.healthz()
    assert "path_a" not in out
