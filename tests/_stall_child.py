"""scheduler が固まる daemon (実 run_service・実 thread・実 instance lock)。

usage: _stall_child.py <root> <core_lock|main_blocked> <stall_sec> <exit_deadline_sec>
                        [no-dump-timer]

tick の中 (core_lock 保持中) のニュース取得を返らなくする。main_blocked はさらに
core_lock を待つ Mission を 1 本入れ、main の join が自分では終われない形にする。
外へ出る取得は全て失敗させる。
"""
from __future__ import annotations

import resource
import sys
import threading
from pathlib import Path
from unittest.mock import patch

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import yfinance  # noqa: E402

from agentic_fx import service as service_mod  # noqa: E402
from agentic_fx.datafeed.econ_calendar import CalendarFetch  # noqa: E402
from agentic_fx.ops import settings_view  # noqa: E402
from agentic_fx.runners.fake_runner import FakeRunner  # noqa: E402
from tests import inline_fetch  # noqa: E402
from tests.fetch_helpers import SyncFetch  # noqa: E402
from tests.store.test_rag import FakeEmbedding  # noqa: E402


def _offline(*_args, **_kwargs):
    raise ConnectionError("network is disabled in this test daemon")


def main() -> int:
    # 子 process では下の patch が効かない
    inline_fetch.install()
    settings_view._fetch = _offline
    root, mode = Path(sys.argv[1]), sys.argv[2]
    service_mod._WATCHDOG_INTERVAL_SEC = 0.2
    service_mod._scheduler_stall_limit_sec = lambda _settings: float(sys.argv[3])
    service_mod._STALL_EXIT_DEADLINE_SEC = float(sys.argv[4])
    if sys.argv[5:] == ["no-dump-timer"]:
        def unavailable(*_args, **_kwargs):
            raise ValueError("dump timer unavailable")
        service_mod.faulthandler.dump_traceback_later = unavailable
    original_build = service_mod.build_app

    def build_app(root_, *, settings, stop_event=None, **_kwargs):
        app = original_build(root_, settings=settings, runner=FakeRunner([]),
                             embedding_fn=FakeEmbedding(), stop_event=stop_event)
        app.scheduler.on_improve_tick = None

        def hang() -> None:
            if mode == "main_blocked":
                app.supervisor.try_submit("trade", trigger="cron", decision_bars={},
                                          signal_max_id=0)
            print("HANGING", flush=True)
            threading.Event().wait()
        app.scheduler.on_news_cycle = SyncFetch(hang)
        return app

    with patch("agentic_fx.datafeed.sources.yf_quote", _offline), \
         patch("agentic_fx.datafeed.sources.yf_bars", _offline), \
         patch("agentic_fx.datafeed.econ_calendar.fetch_ff_calendar",
               return_value=CalendarFetch(events=[], dropped=0)), \
         patch.object(yfinance, "download", _offline), \
         patch.object(yfinance, "Ticker", _offline), \
         patch.object(service_mod, "build_app", build_app):
        return service_mod.run_service(root, daemon=True)


if __name__ == "__main__":
    raise SystemExit(main())
