"""指示に選んだ backend とモデルを、回を始める前に確かめて、その回の「選択」を作る。

確認は `submit_repeat` の thread で、改善どうしの排他を持ったまま行う。途中で止めるときも、
試験の worker の回収まで待ってから戻る。合格も不合格も、共有の判定には残さない
(選んだモデルの不合格が、同じ backend の週次の改善を止めないようにする)。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agentic_fx.core import improve_admission, improve_choice
from agentic_fx.core import improve_repeat as ir
from agentic_fx.core.improve_gate import STOP_GATE_ERROR
from agentic_fx.egress import policy
from agentic_fx.setup import time_limit
from agentic_fx.setup.preflight import PreflightFailure

if TYPE_CHECKING:
    import httpx

    from agentic_fx.config import RunnerSettings, Settings
    from agentic_fx.core.contracts import Clock
    from agentic_fx.core.improve_gate import DirectiveGate

_log = logging.getLogger("agentic_fx.improve_run_check")

#: 外からの打ち切りと期限を見直す間隔
_POLL_SEC = 0.2


@dataclass(frozen=True)
class RunSelection:
    """1 回の改善が読む設定の写しと、隔離の判定の部品。"""

    settings: "Settings"
    admission: improve_admission.ImproveAdmission


@dataclass(frozen=True)
class CheckResult:
    """`selection` (合格)・`stopped` (外からの打ち切り)・`failure` (不合格) のどれか 1 つ。"""

    selection: RunSelection | None = None
    stopped: str | None = None
    failure: str | None = None


class _Failed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Cut(threading.Event):
    """確認の打ち切り。確認の後に回の中で判定をやり直す場合もあるので、afx の停止も含める。"""

    def __init__(self, stop_event: threading.Event) -> None:
        super().__init__()
        self._stopping = stop_event

    def is_set(self) -> bool:
        return super().is_set() or self._stopping.is_set()


def _with_runner(settings: "Settings", runner: "RunnerSettings") -> "Settings":
    # 全体を書き出して読み直すと、書き出しから外してある秘密の URL が消える
    return settings.model_copy(update={"runner": runner})


def _limited_get(url: str, *, params: dict, timeout: float) -> "httpx.Response":
    import httpx

    return time_limit.get(str(httpx.URL(url, params=params)), timeout=timeout)


class RunCheck:
    """1 つの job の間だけ使う。自己試験の合格は、fingerprint が同じ間だけ覚える。"""

    def __init__(self, *, settings: "Settings", root: Path, backend: str, model: str,
                 stop_event: threading.Event) -> None:
        self._settings, self._root = settings, root
        self._backend, self._model = backend, model
        self._cut = _Cut(stop_event)
        self._exhausted = False
        # 登録済みの fingerprint でも、選んだモデルは必ず 1 度動かす
        self._admission = improve_admission.ImproveAdmission(
            canary=lambda ctx: self._probe("run_canary", ctx),
            selftest=lambda ctx: self._probe("run_selftest", ctx),
            supported=frozenset, stop_event=self._cut)

    def _probe(self, name: str, ctx) -> improve_admission.ProbeOutcome:
        """canary か自己試験。起動の失敗や、道具を呼ばずに答えただけのことがあるので、
        一時の不合格なら 1 度だけ試し直す。"""
        from agentic_fx.core import improve_canary

        probe = getattr(improve_canary, name)
        outcome = probe(ctx, settings=ctx.settings, root=self._root)
        if (not outcome.ok and outcome.transient and not outcome.exhausted
                and not self._cut.is_set()):
            outcome = probe(ctx, settings=ctx.settings, root=self._root)
        self._exhausted = outcome.exhausted
        return outcome

    def run(self, external: Callable[[], str | None]) -> CheckResult:
        """`external` は外からの打ち切りの理由。期限切れと重なれば、外を優先する。"""
        limit = time_limit.Limit(improve_choice.CHECK_LIMIT_SEC)
        done = threading.Event()
        outside: list[str] = []

        def watch() -> None:
            while not done.wait(_POLL_SEC):
                reason = external()
                if reason is not None:
                    # 受付は閉じた後に開き直されることがあるので、切った理由を残す
                    outside.append(reason)
                    self._cut.set()
                    return
                if limit.left() <= 0:
                    self._cut.set()

        watcher = threading.Thread(target=watch, daemon=True, name="afx-improve-run-check")
        watcher.start()
        selection, failure = None, None
        try:
            selection = self._check()
        except _Failed as exc:
            failure = exc.reason
        finally:
            done.set()
            watcher.join()
        stopped = outside[0] if outside else external()
        if stopped is not None:
            return CheckResult(stopped=stopped)
        if failure is None and (self._cut.is_set() or limit.left() <= 0):
            # 合格と同時に期限が切れた。切れた部品では、回の中の判定が通らない
            failure = improve_choice.STOP_MODEL_CHECK_FAILED
        if failure is not None:
            _log.warning("improve run check failed: backend=%s reason=%s", self._backend, failure)
            return CheckResult(failure=failure)
        return CheckResult(selection=selection)

    def _check(self) -> RunSelection:
        try:
            with time_limit.within(time_limit.Limit(improve_choice.CHECK_LIMIT_SEC,
                                                    self._cut)) as limit:
                settings = self._resolved()
                limit.check()
        except Exception as exc:  # noqa: BLE001  確かめられないものは通さない
            _log.warning("improve run check: backend=%s is not usable (%s)", self._backend,
                         exc if isinstance(exc, PreflightFailure) else type(exc).__name__)
            raise _Failed(improve_choice.STOP_BACKEND_UNAVAILABLE) from None
        choice = improve_admission.choose_for_mission(settings, self._root,
                                                      admission=self._admission)
        if choice.refusal is not None:
            _log.warning("improve run check: isolation refused backend=%s (%s) %s", self._backend,
                         choice.refusal, choice.decision.detail if choice.decision else "")
            raise _Failed(self._refusal_reason(choice.refusal))
        return RunSelection(settings, self._admission)

    def _resolved(self) -> "Settings":
        from agentic_fx import service

        base = self._settings.runner
        chosen = base.improve.model_copy(update={"backend": self._backend, "model": self._model})
        findings: list = []
        # opencode の文脈長はまだ分からないので、runner の検証は文脈長を入れた後に行う
        settings = service._check_cli_backend(
            _with_runner(self._settings, base.model_copy(update={"improve": chosen})),
            which="improve", findings=findings, check_secret_env=True)
        if findings:
            raise PreflightFailure(findings[0].code, findings[0].message)
        runner = settings.runner.model_dump()
        if self._backend == "opencode":
            if not improve_choice.opencode_endpoint_matches(settings):
                # 指示を作った後に設定が変わることがある
                raise PreflightFailure(
                    "connect_error", "llama_swap.base_url differs from the isolated endpoint")
            context = service._fetch_model_ctx(policy.LLAMA_SWAP_URL, self._model,
                                               service._COLD_LOAD_TIMEOUT, get=_limited_get)
            if context is None:
                raise PreflightFailure("connect_error", "llama-swap did not return the context size")
            runner["opencode"]["context_limit"] = context
        return _with_runner(settings, type(base).model_validate(runner))

    def _refusal_reason(self, refusal: str) -> str:
        host = improve_admission.current_host()
        if host is None or not host.mission_allowed():
            # 後始末の失敗は自己試験の不合格としても出るので、先に見る
            return improve_choice.STOP_SANDBOX_UNAVAILABLE
        if refusal == improve_admission.REASON_SELFTEST and self._exhausted:
            return improve_choice.STOP_QUOTA_EXHAUSTED
        if refusal in (improve_admission.REASON_SELFTEST, improve_admission.REASON_STOPPING):
            # 合図による中断は期限切れだけがここまで来る (外からの打ち切りは呼び出し元が先に採る)
            return improve_choice.STOP_MODEL_CHECK_FAILED
        if refusal == improve_admission.REASON_ARTIFACT:
            return improve_choice.STOP_BACKEND_UNAVAILABLE
        return improve_choice.STOP_SANDBOX_UNAVAILABLE


class RunPreparation:
    """指示の回を予約する前に通る。job ごとに 1 つ作る。"""

    def __init__(self, *, gate: "DirectiveGate", settings: "Settings", root: Path,
                 clock: "Clock", stop_event: threading.Event) -> None:
        self._gate, self._settings, self._root = gate, settings, root
        self._clock, self._stop_event = clock, stop_event
        self._check: RunCheck | None = None

    def select(self, stop: Callable[[], str | None]
               ) -> tuple[RunSelection | None, str | None]:
        """(回の選択, 始めない理由)。設定に従う指示なら、どちらも None。"""
        try:
            return self._select(stop)
        except Exception:  # noqa: BLE001
            _log.exception("improve run preparation failed")
            return None, STOP_GATE_ERROR

    def _select(self, stop) -> tuple[RunSelection | None, str | None]:
        chosen = self._gate.choice()
        if chosen is None:
            return None, None
        # 予約できない指示のために、長い確認を始めない
        refused = self._gate.refusal()
        if refused is not None:
            return None, refused
        backend, model = chosen
        # 2 回目以降も、CLI が変わっていれば試験をやり直すので、その分の時間を見込む
        if not self._market_allows(backend, checked=False):
            return None, improve_choice.STOP_MARKET_OPEN
        if self._check is None:
            self._check = RunCheck(settings=self._settings, root=self._root, backend=backend,
                                   model=model, stop_event=self._stop_event)

        def external() -> str | None:
            reason = stop()
            if reason is None and self._gate.past_deadline():
                return ir.STOP_DEADLINE
            return reason

        result = self._check.run(external)
        if result.stopped is not None:
            if result.stopped == ir.STOP_DEADLINE:
                # 指示の期限なら、指示もここで終える
                return None, self._gate.refusal() or result.stopped
            return None, result.stopped
        if result.failure is not None:
            return None, self._gate.record_check_failure(result.failure) or result.failure
        if not self._market_allows(backend, checked=True):
            return None, improve_choice.STOP_MARKET_OPEN
        stopped = external()
        if stopped is not None:
            return None, stopped
        return result.selection, None

    def _market_allows(self, backend: str, *, checked: bool) -> bool:
        return improve_choice.market_allows(self._settings, backend, self._clock.now(),
                                            checked=checked)
