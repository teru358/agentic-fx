"""起動画面の最後の行は、操作 API の listener を開いた後に、起動の種類と API の可否で選ぶ。"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_fx import service as service_mod
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import ApiRuntime, build_splash, splash_footer

API_UNAVAILABLE = ("操作 API は使えません。承認と保護の回復はできません。"
                   "`api.enabled` か logs/activity.log の理由を直して再起動してください")


def _app(api):
    return SimpleNamespace(api=api)


def _running():
    return ApiRuntime(server=object(), flush_stop=threading.Event(),
                      flush_thread=threading.Thread())


@pytest.mark.parametrize("api,daemon,expected", [
    (_running(), True, "操作は `afx ctl`、停止・起動は systemctl --user"),
    (_running(), False, "help で一覧。終了は Ctrl-C"),
    (None, True, API_UNAVAILABLE),
    (None, False, API_UNAVAILABLE + "。終了は Ctrl-C"),
])
def test_the_last_line_follows_the_start_kind_and_the_api(api, daemon, expected):
    line = splash_footer(_app(api), daemon=daemon)
    assert line == expected
    assert "stop で終了" not in line


def test_the_unavailable_line_does_not_point_at_ctl():
    assert "afx ctl" not in splash_footer(_app(None), daemon=True)


def test_build_splash_no_longer_carries_the_last_line(tmp_path):
    from tests.test_service_app import _seam_app
    app = _seam_app(tmp_path, FakeRunner([]))
    text = build_splash(app)
    assert "stop で終了" not in text and "コマンドは help" not in text
    assert "help で一覧" not in text and "systemctl --user" not in text


@pytest.mark.parametrize("daemon", [True, False])
def test_run_service_prints_the_last_line_after_the_listener_is_opened(tmp_path, daemon):
    from tests.test_service_app import _seam_app, _no_real_network
    app = _seam_app(tmp_path, FakeRunner([]))
    stop_event = threading.Event()
    stop_event.set()
    order: list[str] = []

    def fake_start_ops_api(a, root):
        order.append("listener")
        a.api = _running()

    def spy_print(*args, **kwargs):
        text = " ".join(str(arg) for arg in args)
        if "操作は `afx ctl`" in text or "help で一覧" in text:
            order.append("footer")

    with _no_real_network(), \
         patch.object(service_mod, "build_app", return_value=app), \
         patch.object(service_mod, "start_ops_api", side_effect=fake_start_ops_api), \
         patch.object(service_mod, "stop_ops_api"), \
         patch("agentic_fx.service.print", side_effect=spy_print, create=True), \
         patch("agentic_fx.shell.run_shell"):
        assert service_mod.run_service(tmp_path, daemon=daemon, _stop_event=stop_event) == 0
    assert order == ["listener", "footer"]


def test_run_service_says_the_api_is_unavailable_when_the_listener_did_not_open(tmp_path):
    from tests.test_service_app import _seam_app, _no_real_network
    app = _seam_app(tmp_path, FakeRunner([]))
    stop_event = threading.Event()
    stop_event.set()
    printed: list[str] = []

    def spy_print(*args, **kwargs):
        printed.append(" ".join(str(arg) for arg in args))

    with _no_real_network(), \
         patch.object(service_mod, "build_app", return_value=app), \
         patch.object(service_mod, "start_ops_api"), \
         patch.object(service_mod, "stop_ops_api"), \
         patch("agentic_fx.service.print", side_effect=spy_print, create=True), \
         patch("agentic_fx.shell.run_shell"):
        assert service_mod.run_service(tmp_path, daemon=True, _stop_event=stop_event) == 0
    assert API_UNAVAILABLE in printed
