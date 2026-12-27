"""対話起動 (``afx`` を端末で起動した形、``--daemon`` なし) の子 process。

usage: _interactive_child.py <root> <mode>

実 run_service・実 signal・実 build_app・実 listener で動かす。外部へ出る取得 (価格・
ニュース・経済指標) だけを失敗させ、runner と embedding を fake にする。端末 (stdin) は
親が用意した疑似端末で、起動したらそれを制御端末にして、親が送る Ctrl-C・Ctrl-D が
本物の SIGINT・EOF になるようにする。停止処理の各段は <root>/shell-events.txt に 1 行ずつ残す。

mode:
  plain              何も足さない
  slow_ask           `ask` が 2 秒かかる (命令の実行中の停止要求を見る)
  mission_ignores_stop  本物の ask の経路 (_SupervisorAsk → supervisor) を通り、Mission の
                     側 (TradeLoop.ask_once) だけが停止要求を無視し、停止処理が supervisor の停止に
                     入るまで返らない (入らなければ 30 秒で返る)
  int_in_splash      起動画面を出す途中で自分に SIGINT (起動画面・診断 thread より前に届く形)
  int_after_threads  listener を開いた直後に自分に SIGINT (各 thread の起動より後)
  int_in_close       app.close の中で自分に SIGINT (停止処理の途中の 2 回目)
"""
from __future__ import annotations

import fcntl
import os
import resource
import signal
import sys
import termios
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import yfinance  # noqa: E402

from agentic_fx import service as service_mod  # noqa: E402
from agentic_fx.datafeed.econ_calendar import CalendarFetch  # noqa: E402
from agentic_fx.ops import settings_view  # noqa: E402
from agentic_fx.runners.fake_runner import FakeRunner  # noqa: E402
from tests import inline_fetch  # noqa: E402
from tests.store.test_rag import FakeEmbedding  # noqa: E402


def _offline(*_args, **_kwargs):
    raise ConnectionError("network is disabled in this test process")


def main() -> int:
    # 子 process では下の patch が効かない
    inline_fetch.install()
    settings_view._fetch = _offline
    root, mode = Path(sys.argv[1]), sys.argv[2]
    events = root / "shell-events.txt"

    def note(line: str) -> None:
        with events.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    # 親が渡した疑似端末を制御端末にする (start_new_session で新しい session の先頭になっている)。
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    original_build = service_mod.build_app
    original_stop_api = service_mod.stop_ops_api
    original_start_api = service_mod.start_ops_api
    original_splash = service_mod.build_splash

    def build_app(root_, *, settings, stop_event=None, **_kwargs):
        app = original_build(root_, settings=settings, runner=FakeRunner([]),
                             embedding_fn=FakeEmbedding(), stop_event=stop_event)
        app.scheduler.on_improve_tick = None
        real_shutdown = app.supervisor.shutdown
        real_close = app.close

        def shutdown(*args, **kwargs):
            note("supervisor_shutdown")
            return real_shutdown(*args, **kwargs)

        def close(*args, **kwargs):
            note("app_close_started")
            if mode == "int_in_close":
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.3)
            result = real_close(*args, **kwargs)
            note("app_close_finished")
            return result

        app.supervisor.shutdown = shutdown
        app.close = close
        if mode == "slow_ask":
            def ask_once(question):
                note("ask_started")
                time.sleep(2.0)
                note("ask_returned")
                return "ask-answer-text"
            app.commands.trade_loop = SimpleNamespace(ask_once=ask_once)
        if mode == "mission_ignores_stop":
            from agentic_fx.loops.trade_loop import TradeLoop

            def mission_ask_once(self, question):
                note("mission_ask_started")
                end = time.monotonic() + 30.0
                while (time.monotonic() < end and "supervisor_shutdown"
                       not in events.read_text(encoding="utf-8").splitlines()):
                    time.sleep(0.05)
                note("mission_ask_returned")
                return "late-answer"
            TradeLoop.ask_once = mission_ask_once
        return app

    def stop_ops_api(app):
        note("stop_ops_api")
        return original_stop_api(app)

    def start_ops_api(app, root_):
        original_start_api(app, root_)
        note("api_started")
        if mode == "int_after_threads":
            os.kill(os.getpid(), signal.SIGINT)

    def build_splash(app):
        text = original_splash(app)
        if mode == "int_in_splash":
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.3)
        return text

    with patch("agentic_fx.datafeed.fetchers.fetch_feed", return_value=[]), \
         patch("agentic_fx.datafeed.fetchers.fetch_web", return_value=[]), \
         patch("agentic_fx.datafeed.econ_calendar.fetch_ff_calendar",
               return_value=CalendarFetch(events=[], dropped=0)), \
         patch.object(yfinance, "download", _offline), \
         patch.object(yfinance, "Ticker", _offline), \
         patch.object(service_mod, "build_app", build_app), \
         patch.object(service_mod, "stop_ops_api", stop_ops_api), \
         patch.object(service_mod, "start_ops_api", start_ops_api), \
         patch.object(service_mod, "build_splash", build_splash):
        return service_mod.run_service(root, daemon=False)


if __name__ == "__main__":
    raise SystemExit(main())
