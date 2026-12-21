"""Off-hours, a backend with no snapshot (503 not_ready) is retried slowly."""
from datetime import datetime

from level_engine.clock import ET
from level_engine.config import LevelConfig
from level_engine.main import _in_session


def test_in_session_window():
    cfg = LevelConfig()
    assert _in_session(cfg, datetime(2026, 12, 21, 10, 0, tzinfo=ET))       # Monday
    assert not _in_session(cfg, datetime(2026, 12, 21, 20, 0, tzinfo=ET))   # evening
    assert not _in_session(cfg, datetime(2026, 12, 20, 12, 0, tzinfo=ET))   # Sunday
