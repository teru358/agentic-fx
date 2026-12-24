"""異常終了の後の再開の知らせと、止まったときの知らせ (afx-alert)。"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from agentic_fx import alert
from agentic_fx import service as service_mod
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.store import alert_state, run_marker
from agentic_fx.store.db import connect, init_db
from tests.test_service_app import _no_real_network, _seam_app

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


def _start(conn, now, run_id="r"):
    return run_marker.mark_started(conn, now, run_id)


def _clean(conn, now, run_id="r"):
    run_marker.mark_clean(conn, now, run_id)


def _state(conn):
    return json.loads(alert_state.get(conn, alert_state.SERVICE_RUN_KEY))


def test_first_start_and_start_after_a_clean_stop_say_nothing(conn):
    assert _start(conn, NOW) is None
    _clean(conn, NOW)
    assert _start(conn, NOW + timedelta(minutes=1)) is None


def test_abnormal_end_is_told_once_an_hour_with_the_count_in_between(conn):
    _start(conn, NOW)
    assert _start(conn, NOW + timedelta(minutes=1)) == 0
    assert _start(conn, NOW + timedelta(minutes=2)) is None
    assert _start(conn, NOW + timedelta(minutes=60)) is None
    assert _start(conn, NOW + timedelta(minutes=61)) == 2
    assert _state(conn)["suppressed"] == 0


def test_clean_stop_keeps_the_hourly_limit(conn):
    _start(conn, NOW)
    assert _start(conn, NOW) == 0
    _clean(conn, NOW)
    _start(conn, NOW + timedelta(minutes=5))
    assert _start(conn, NOW + timedelta(minutes=6)) is None


def test_clock_set_back_does_not_silence_the_notice(conn):
    _start(conn, NOW)
    assert _start(conn, NOW) == 0
    assert _start(conn, NOW - timedelta(days=1)) == 0


@pytest.mark.parametrize("raw", [
    "not json", "[]", "null", '{"running": true, "notified_at": 5, "suppressed": "x"}',
    '{"running": true, "notified_at": "2026-01-01T00:00:00", "suppressed": -3}'])
def test_broken_marker_never_raises(conn, raw):
    alert_state.set(conn, alert_state.SERVICE_RUN_KEY, raw, now=NOW)
    assert _start(conn, NOW) in (None, 0)
    assert _state(conn)["running"] is True


def test_only_the_run_that_wrote_the_marker_can_clear_it(conn):
    _start(conn, NOW, "old")
    _start(conn, NOW, "new")
    _clean(conn, NOW, "old")
    assert _state(conn)["running"] is True
    _clean(conn, NOW, "new")
    assert _state(conn)["running"] is False



# ---- run_service の配線 ----------------------------------------------


def _run(tmp_path, app, **patches):
    stop_event = threading.Event()
    stop_event.set()
    sent: list[str] = []
    app.notifier.send = sent.append
    with _no_real_network(), \
         patch.object(service_mod, "build_app", return_value=app), \
         patch.object(service_mod.signal, "signal"):
        code = service_mod.run_service(tmp_path, daemon=True, _stop_event=stop_event)
    return code, [t for t in sent if "再開しました" in t]


def _marker(tmp_path):
    c = connect(tmp_path / "data" / "agentic.db")
    try:
        return _state(c)
    finally:
        c.close()


def _app(tmp_path):
    from agentic_fx.service import build_app
    from tests.test_service_app import _build_app_settings
    return build_app(tmp_path, settings=_build_app_settings(tmp_path / "config" / "settings.yaml"),
                     runner=FakeRunner([]),
                     embedding_fn=__import__("tests.store.test_rag", fromlist=["x"]).FakeEmbedding())


def test_clean_stop_clears_the_marker_and_the_next_start_is_quiet(tmp_path):
    code, notices = _run(tmp_path, _seam_app(tmp_path, FakeRunner([])))
    assert (code, notices) == (0, [])
    assert _marker(tmp_path)["running"] is False
    code, notices = _run(tmp_path, _app(tmp_path))
    assert (code, notices) == (0, [])


def test_fatal_stop_leaves_the_marker_and_the_next_start_tells_once(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    app.fatal_reason = "scheduler thread is stalled"
    code, _ = _run(tmp_path, app)
    assert code == 1 and _marker(tmp_path)["running"] is True
    code, notices = _run(tmp_path, _app(tmp_path))
    assert code == 0
    assert notices == ["[agentic-fx] 異常終了の後に再開しました。"
                       "ハーネスで「afx の状態を見て」と頼んでください"]


def test_notice_carries_the_suppressed_count():
    from unittest.mock import MagicMock
    app = MagicMock()
    service_mod._notify_resumed(app, 3)
    assert "(前の知らせの後にも 3 回)" in app.notifier.send.call_args.args[0]


def test_marker_failure_does_not_stop_the_start(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    with patch.object(run_marker, "mark_started", side_effect=RuntimeError("db broken")), \
         patch.object(run_marker, "mark_clean", side_effect=RuntimeError("db broken")):
        code, notices = _run(tmp_path, app)
    assert (code, notices) == (0, [])


def test_the_marker_is_cleared_while_the_instance_lock_is_still_held(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    order: list[str] = []
    close, clear = app.instance_lock.close, run_marker.mark_clean
    app.instance_lock.close = lambda: (order.append("unlock"), close())[1]
    with patch.object(run_marker, "mark_clean",
                      side_effect=lambda *a: (order.append("clean"), clear(*a))[1]):
        code, _ = _run(tmp_path, app)
    assert code == 0 and order == ["clean", "unlock"]


def _run_with_stuck_scheduler(tmp_path, how):
    """停止の待ちが時間切れになる run。`how` は停止を起こしたもの。"""
    app = _seam_app(tmp_path, FakeRunner([]))
    release, stop_event = threading.Event(), threading.Event()
    handlers: dict = {}

    def stuck(_app):
        if how == "signal":
            handlers[service_mod.signal.SIGTERM]()
        elif how == "internal":
            stop_event.set()
        elif how == "signal_and_fatal":
            app.fatal_reason = "boom"
            handlers[service_mod.signal.SIGINT]()
        release.wait(60)
    try:
        with _no_real_network(), \
             patch.object(service_mod, "build_app", return_value=app), \
             patch.object(service_mod.signal, "signal",
                          side_effect=lambda num, fn: handlers.__setitem__(num, fn)), \
             patch.object(service_mod, "_SCHEDULER_JOIN_TIMEOUT_SEC", 0.2), \
             patch.object(service_mod, "_scheduler_tick_once", lambda _app: None), \
             patch.object(service_mod, "_sweep_improve_notices", stuck):
            return service_mod.run_service(tmp_path, daemon=True, _stop_event=stop_event)
    finally:
        release.set()


@pytest.mark.parametrize("how, running", [
    ("signal", False), ("internal", True), ("signal_and_fatal", True)])
def test_only_a_requested_stop_clears_the_marker_after_a_timeout(tmp_path, how, running):
    assert _run_with_stuck_scheduler(tmp_path, how) == 1
    assert _marker(tmp_path)["running"] is running


def test_keyboard_interrupt_in_the_daemon_wait_is_a_requested_stop(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    release = threading.Event()

    class _Interrupted(threading.Event):
        raised = False

        def wait(self, timeout=None):
            if threading.current_thread() is threading.main_thread() and not self.raised:
                self.raised = True
                assert entered.wait(30)
                raise KeyboardInterrupt
            return super().wait(timeout)
    entered = threading.Event()

    def stuck(_app):
        entered.set()
        release.wait(60)
    try:
        with _no_real_network(), \
             patch.object(service_mod, "build_app", return_value=app), \
             patch.object(service_mod.signal, "signal"), \
             patch.object(service_mod, "_SCHEDULER_JOIN_TIMEOUT_SEC", 0.2), \
             patch.object(service_mod, "_scheduler_tick_once", lambda _app: None), \
             patch.object(service_mod, "_sweep_improve_notices", stuck):
            code = service_mod.run_service(tmp_path, daemon=True, _stop_event=_Interrupted())
    finally:
        release.set()
    assert code == 1 and _marker(tmp_path)["running"] is False


@pytest.mark.parametrize("by_user, running", [(True, False), (False, True)])
def test_interactive_quit_is_a_requested_stop(tmp_path, by_user, running):
    app = _seam_app(tmp_path, FakeRunner([]))
    release, entered = threading.Event(), threading.Event()

    def stuck(_app):
        entered.set()
        release.wait(60)

    def shell(_commands, stop_event):
        assert entered.wait(30)
        stop_event.set()
        return by_user
    try:
        with _no_real_network(), \
             patch.object(service_mod, "build_app", return_value=app), \
             patch.object(service_mod.signal, "signal"), \
             patch.object(service_mod, "_SCHEDULER_JOIN_TIMEOUT_SEC", 0.2), \
             patch.object(service_mod, "_scheduler_tick_once", lambda _app: None), \
             patch.object(service_mod, "_sweep_improve_notices", stuck), \
             patch("agentic_fx.shell.run_shell", shell):
            code = service_mod.run_service(tmp_path, daemon=False,
                                           _stop_event=threading.Event())
    finally:
        release.set()
    assert code == 1 and _marker(tmp_path)["running"] is running


# ---- afx-alert -------------------------------------------------------


class _Sink:
    """受けた本文を file に書く偽の webhook。"""

    def __init__(self, path: Path, statuses=()) -> None:
        sink_path, pending = path, list(statuses)

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                with sink_path.open("a", encoding="utf-8") as f:
                    f.write(body.decode() + "\n")
                self.send_response(pending.pop(0) if pending else 204)
                self.end_headers()

            def log_message(self, *_a):
                pass
        self.path = path
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.token = "-".join(("canary", "hook", str(self.server.server_port)))
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/{self.token}"

    def bodies(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def sink(tmp_path):
    s = _Sink(tmp_path / "sink.jsonl")
    yield s
    s.close()


def _root(tmp_path, settings: str | None, env: str | None) -> Path:
    root = tmp_path / "root"
    (root / "config").mkdir(parents=True)
    if settings is not None:
        (root / "config" / "settings.yaml").write_text(settings, encoding="utf-8")
    if env is not None:
        (root / ".env").write_text(env, encoding="utf-8")
    return root


def _alert(root: Path, env: dict | None = None):
    """unit と同じ起動の形 (隔離 mode で file を直接走らせる)。"""
    return subprocess.run(
        [sys.executable, "-I", str(Path(alert.__file__)), str(root)],
        capture_output=True, text=True, timeout=60, env=env or {}, cwd="/")


ON = "discord:\n  enabled: true\n"


def test_sends_one_line_from_the_dotenv_url(tmp_path, sink):
    root = _root(tmp_path, ON, f"DISCORD_WEBHOOK_URL={sink.url}\n")
    result = _alert(root)
    assert (result.returncode, result.stderr) == (0, "afx-alert: sent\n")
    assert sink.bodies() == [{"content": alert.MESSAGE}]
    assert "\n" not in alert.MESSAGE and str(root) not in alert.MESSAGE


def test_environment_url_wins_like_the_daemon(tmp_path, sink):
    root = _root(tmp_path, ON, "DISCORD_WEBHOOK_URL=http://127.0.0.1:1/unused\n")
    assert _alert(root, {"DISCORD_WEBHOOK_URL": sink.url}).returncode == 0
    assert len(sink.bodies()) == 1


@pytest.mark.parametrize("settings", [
    "discord:\n  enabled: true\nunknown_section: 1\nschema_version: 999\n",
    "discord:\n  # note\n  enabled: true\nbroken: [\n",
])
def test_sends_even_when_the_settings_are_broken_for_the_daemon(tmp_path, sink, settings):
    root = _root(tmp_path, settings, f"DISCORD_WEBHOOK_URL={sink.url}\n")
    assert _alert(root).returncode == 0
    assert len(sink.bodies()) == 1


@pytest.mark.parametrize("settings, word, code", [
    ("discord:\n  enabled: false\n", "webhook_disabled", 0),
    ("discord:\n  enabled: false\nbroken: [\n", "config_unreadable", 1),
    ("broken: [\nother:\n  enabled: true\n", "config_unreadable", 1),
    (None, "config_unreadable", 1),
])
def test_does_not_send_unless_enabled(tmp_path, sink, settings, word, code):
    root = _root(tmp_path, settings, f"DISCORD_WEBHOOK_URL={sink.url}\n")
    result = _alert(root)
    assert (result.returncode, result.stderr) == (code, f"afx-alert: {word}\n")
    assert sink.bodies() == []


def test_without_url_leaves_a_fixed_word(tmp_path):
    result = _alert(_root(tmp_path, ON, None))
    assert (result.returncode, result.stderr) == (0, "afx-alert: webhook_not_set\n")


def test_failure_is_retried_a_bounded_number_of_times_without_leaking_the_url(
        tmp_path, capsys, monkeypatch):
    failing = _Sink(tmp_path / "sink.jsonl", statuses=[500] * 10)
    try:
        monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
        root = _root(tmp_path, ON, f"DISCORD_WEBHOOK_URL={failing.url}\n")
        monkeypatch.setattr(alert, "_RETRY_WAIT_SEC", 0)
        assert alert.main(["alert.py", str(root)]) == 1
        assert len(failing.bodies()) == 3
        out = capsys.readouterr()
        assert out.err == "afx-alert: send_failed\n" and failing.token not in out.out
    finally:
        failing.close()


def test_retry_succeeds_and_waits_between_attempts(tmp_path):
    flaky = _Sink(tmp_path / "sink.jsonl", statuses=[500])
    try:
        waits: list[float] = []
        assert alert.send(flaky.url, sleep=waits.append) is True
        assert waits == [alert._RETRY_WAIT_SEC] and len(flaky.bodies()) == 2
    finally:
        flaky.close()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_a_failure_and_is_not_followed(tmp_path, status):
    followed: list[str] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            followed.append(self.command)
            self.send_response(200)
            self.end_headers()
        do_POST = do_GET

        def log_message(self, *_a):
            pass
    target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Target)

    class Redirect(Target):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/page")
            self.end_headers()
    front = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    for server in (target, front):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        token = "-".join(("canary", "redirect", str(front.server_port)))
        url = f"http://127.0.0.1:{front.server_port}/api/{token}"
        root = _root(tmp_path, ON, f"DISCORD_WEBHOOK_URL={url}\n")
        result = _alert(root)
        assert (result.returncode, result.stderr) == (1, "afx-alert: send_failed\n")
        assert followed == []
    finally:
        for server in (target, front):
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize("environ, dotenv", [
    ({"HOOK_BASE": "http://env.invalid"},
     "HOOK_BASE=http://file.invalid\nDISCORD_WEBHOOK_URL=${HOOK_BASE}/hook\n"),
    ({}, "HOOK_BASE=http://file.invalid\nDISCORD_WEBHOOK_URL=${HOOK_BASE}/hook\n"),
    ({"PYTHON_DOTENV_DISABLED": "1"}, "DISCORD_WEBHOOK_URL=http://file.invalid/hook\n"),
    ({"DISCORD_WEBHOOK_URL": ""}, "DISCORD_WEBHOOK_URL=http://file.invalid/hook\n"),
])
def test_dotenv_is_read_by_the_same_rule_as_the_daemon(tmp_path, environ, dotenv):
    from agentic_fx.config import load_env_file
    (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
    with patch.dict(os.environ, environ, clear=True):
        load_env_file(tmp_path / ".env")
        expected = os.environ.get("DISCORD_WEBHOOK_URL") or None
    with patch.dict(os.environ, environ, clear=True):
        assert alert.webhook_url(tmp_path) == expected
        assert dict(os.environ) == environ


def test_malformed_url_is_a_failure_without_text(capsys):
    token = "-".join(("canary", "not", "a", "url"))
    assert alert.send(token, sleep=lambda _s: None) is False
    assert token not in capsys.readouterr().err


@pytest.mark.parametrize("settings", ["discord: {}\n", "discord:\n", "pairs: []\n"])
def test_a_missing_enabled_is_the_default_off(tmp_path, sink, settings):
    root = _root(tmp_path, settings, f"DISCORD_WEBHOOK_URL={sink.url}\n")
    result = _alert(root)
    assert (result.returncode, result.stderr) == (0, "afx-alert: webhook_disabled\n")
    assert sink.bodies() == []
