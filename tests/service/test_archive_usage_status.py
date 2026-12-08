"""起動時に数えた archive の容量が、daemon の status 応答から CLI の表示まで届く。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from agentic_fx.config import load_settings as _load_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.ops import client
from agentic_fx.plugin import switch
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import build_app
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import _init

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
WARNING = "archive の容量が目安を超えています"
INCOMPLETE = "archive の容量を数えきれませんでした"


def _app(root: Path):
    return build_app(
        root, settings=_load_settings(Path(root) / "config" / "settings.yaml"),
        runner=FakeRunner([]), clock=FixedClock(NOW), embedding_fn=FakeEmbedding())


def _set_threshold(root: Path, value: int) -> None:
    path = root / "config" / "settings.yaml"
    text = path.read_text(encoding="utf-8")
    assert "archive_max_bytes: 209715200" in text
    path.write_text(text.replace("archive_max_bytes: 209715200",
                                 f"archive_max_bytes: {value}", 1), encoding="utf-8")


def _final(root: Path, mission: int, digest: str, size: int) -> Path:
    final = root / "plugins" / "_archive" / str(mission) / digest
    final.mkdir(parents=True)
    (final / "plugin.py").write_bytes(b"x" * size)
    return final


def test_under_the_threshold_status_carries_the_numbers_and_prints_no_warning(tmp_path):
    _init(tmp_path)
    _final(tmp_path, 1, "a" * 64, 500)
    app = _app(tmp_path)
    try:
        status = app.ops._status_provider()
        assert status["archive"] == {
            "total_bytes": 500, "finals": 1, "missions": 1,
            "threshold_bytes": 209715200, "over": False,
            "measured_at": NOW.isoformat(), "measure_failures": 0}
        text = client.format_status(status)
        assert WARNING not in text and INCOMPLETE not in text
    finally:
        app.close()


def test_over_the_threshold_writes_activity_and_status_prints_the_warning_line(tmp_path):
    _init(tmp_path)
    _set_threshold(tmp_path, 100)
    _final(tmp_path, 1, "a" * 64, 500)
    _final(tmp_path, 2, "b" * 64, 300)
    app = _app(tmp_path)
    try:
        status = app.ops._status_provider()
        assert status["archive"]["over"] is True
        assert status["archive"]["total_bytes"] == 800
        text = client.format_status(status)
        warning = next(line for line in text.splitlines() if WARNING in line)
        for fragment in ("800 B", "目安 100 B", "final 2 件", "mission 2 件",
                         "2026-12-07 12:00:00 +00:00"):
            assert fragment in warning, warning
        assert "手で消さないでください" in warning
        activity = (tmp_path / "logs" / "activity.log").read_text(encoding="utf-8")
        assert "archive_over_threshold" in activity and "total_bytes=800" in activity
        assert (tmp_path / "plugins" / "_archive" / "1" / ("a" * 64)).is_dir()
    finally:
        app.close()


def test_the_warning_survives_the_ops_status_call_and_a_json_round_trip(tmp_path):
    import json

    from tests.ops.conftest import OPERATOR
    _init(tmp_path)
    _set_threshold(tmp_path, 100)
    _final(tmp_path, 1, "a" * 64, 500)
    app = _app(tmp_path)
    try:
        wire = json.loads(json.dumps(app.ops.status(OPERATOR)))
        assert wire["archive"]["over"] is True
        assert WARNING in client.format_status(wire)
    finally:
        app.close()


def test_a_measurement_failure_reaches_the_status_line(tmp_path, monkeypatch):
    _init(tmp_path)
    _final(tmp_path, 1, "a" * 64, 500)
    real_lstat = switch.os.lstat

    def failing(path, *args, **kwargs):
        if str(path).endswith("/plugin.py"):
            raise PermissionError("injected")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(switch.os, "lstat", failing)
    app = _app(tmp_path)
    monkeypatch.setattr(switch.os, "lstat", real_lstat)
    try:
        status = app.ops._status_provider()
        assert status["archive"]["measure_failures"] >= 1
        assert status["archive"]["over"] is False
        text = client.format_status(status)
        assert INCOMPLETE in text and "集計は不完全" in text and WARNING not in text
        assert "起動時 2026-12-07 12:00:00 +00:00 の値" in text
    finally:
        app.close()


def test_a_sweep_that_fails_still_leaves_the_real_measurement_in_status(tmp_path, monkeypatch):
    _init(tmp_path)
    _set_threshold(tmp_path, 100)
    _final(tmp_path, 1, "a" * 64, 500)

    def boom(*args, **kwargs):
        raise RuntimeError("sweep broke")

    monkeypatch.setattr(switch, "sweep_orphans", boom)
    app = _app(tmp_path)
    try:
        status = app.ops._status_provider()
        assert status["archive"]["total_bytes"] == 500
        assert status["archive"]["over"] is True
        assert status["archive"]["measure_failures"] == 0
        text = client.format_status(status)
        assert WARNING in text and INCOMPLETE not in text
        activity = (tmp_path / "logs" / "activity.log").read_text(encoding="utf-8")
        assert "plugin_sweep_failed" in activity and "archive_over_threshold" in activity
    finally:
        app.close()


def test_a_late_stage_failure_inside_the_sweep_does_not_discard_the_measurement(tmp_path, monkeypatch):
    _init(tmp_path)
    _set_threshold(tmp_path, 100)
    _final(tmp_path, 1, "a" * 64, 500)
    real_locked = switch._sweep_orphans_locked

    def late_failure(*args, **kwargs):
        real_locked(*args, **kwargs)
        raise PermissionError("lock sweep broke")

    monkeypatch.setattr(switch, "_sweep_orphans_locked", late_failure)
    app = _app(tmp_path)
    try:
        status = app.ops._status_provider()
        assert status["archive"]["total_bytes"] == 500 and status["archive"]["over"] is True
        assert status["archive"]["measure_failures"] == 0
    finally:
        app.close()


def test_a_measurement_that_itself_raises_is_shown_as_a_failure(tmp_path, monkeypatch):
    _init(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("measure broke")

    (tmp_path / "plugins").mkdir(exist_ok=True)
    monkeypatch.setattr(switch, "measure_archive", boom)
    app = _app(tmp_path)
    try:
        status = app.ops._status_provider()
        assert status["archive"]["measure_failures"] == 1
        assert INCOMPLETE in client.format_status(status)
        activity = (tmp_path / "logs" / "activity.log").read_text(encoding="utf-8")
        assert "archive_measure_failed" in activity
    finally:
        app.close()


def test_a_zero_threshold_with_an_empty_archive_does_not_warn(tmp_path):
    _init(tmp_path)
    _set_threshold(tmp_path, 0)
    (tmp_path / "plugins" / "_archive").mkdir(parents=True)
    app = _app(tmp_path)
    try:
        status = app.ops._status_provider()
        assert status["archive"]["over"] is False
        assert WARNING not in client.format_status(status)
        activity = tmp_path / "logs" / "activity.log"
        assert not activity.exists() or "archive_over_threshold" not in activity.read_text(encoding="utf-8")
    finally:
        app.close()


def test_the_warning_says_the_numbers_are_the_values_at_startup(tmp_path):
    _init(tmp_path)
    _set_threshold(tmp_path, 100)
    _final(tmp_path, 1, "a" * 64, 500)
    app = _app(tmp_path)
    try:
        text = client.format_status(app.ops._status_provider())
        warning = next(line for line in text.splitlines() if WARNING in line)
        assert "起動時 2026-12-07 12:00:00 +00:00 の値" in warning, warning
    finally:
        app.close()


def test_status_has_no_archive_section_when_there_is_no_plugins_dir(tmp_path):
    _init(tmp_path)
    app = _app(tmp_path)
    try:
        assert "archive" not in app.ops._status_provider()
    finally:
        app.close()


def test_the_formatter_ignores_a_malformed_archive_section():
    for section in ("x", 5, {"over": "yes", "measure_failures": "3"}, {"over": True}):
        text = client.format_status({"archive": section})
        assert INCOMPLETE not in text
    assert WARNING in client.format_status({"archive": {"over": True}})
