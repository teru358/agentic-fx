"""ツールレジストリ — 1 定義から OpenAI スキーマ / 素関数の 2 形態 (MCP は Phase 2 で追加)。"""
from __future__ import annotations

import copy
import inspect
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

import jsonschema

from agentic_fx._safe_error import safe_error_text, safe_text

_log = logging.getLogger("agentic_fx.tools")

# 失敗の応答の `fault`。原因を知っている発生箇所だけが付ける。
FAULT_BUDGET = "budget"
FAULT_ARGUMENTS = "arguments"
FAULT_CANDIDATE = "candidate"
FAULT_HARNESS = "harness"
UNKNOWN_FAULT_NOTE = "原因は特定できていません"
HARNESS_FAULT_NOTE = ("afx 側の障害です。候補の欠陥や恒久の制約の証拠ではありません。"
                      "事実として記録しないでください")
_MAX_AVAILABLE_NAMES = 10


def harness_fault(*, retryable: bool, next_action: str,
                  now: datetime | None = None) -> dict:
    """afx 側の障害の応答に足す欄。時刻の欄は、期間端点を剥がす遮断の
    禁止キー (`now` など) と重ならない名前にする。"""
    return {"fault": FAULT_HARNESS, "fault_note": HARNESS_FAULT_NOTE,
            "occurred_at": (now or datetime.now(timezone.utc)).isoformat(
                timespec="seconds"),
            "retryable": retryable, "next_action": next_action}


def available_names(names) -> list[str]:
    """名前が見つからない応答に添える、使える名前。"""
    return sorted(names)[:_MAX_AVAILABLE_NAMES]


def _required_arguments(schema: dict) -> dict:
    """引数の間違いに添える、必須の引数と型 (schema から作る)。"""
    properties = schema.get("properties", {})
    described = {}
    for key in schema.get("required", []):
        spec = properties.get(key, {})
        if "anyOf" in spec:
            forms = " | ".join(
                "{" + ", ".join(branch.get("required", [])) + "}"
                for branch in spec["anyOf"])
            described[key] = f"object: {forms}"
        else:
            described[key] = spec.get("type", "any")
    return described


@dataclass(frozen=True, slots=True)
class ToolDef:
    name: str
    description: str
    parameters: dict
    func: Callable[..., object]


class ToolRegistry:
    def __init__(self, *, on_execute: Callable[[], None] | None = None,
                 on_result: Callable[[str, bool, str | None], None] | None = None,
                 explain_faults: bool = False,
                 on_budget_refusal: Callable[[str, str], None] | None = None) -> None:
        # explain_faults は改善ループの registry だけ。取引判断の応答は変えない。
        # on_budget_refusal は予算の拒否を on_result の代わりに受ける
        # (表示の errors に数えないため)。
        self._explain_faults = explain_faults
        self._on_budget_refusal = on_budget_refusal
        self._tools: dict[str, ToolDef] = {}
        self._on_execute = on_execute
        # run8 是正 [tool-exception-bypasses-refusal-streak] (2026-09-09): tool の
        # 例外 / 引数不正 / `{"error": …}` 応答は LLM に返して継続する設計だが、
        # それを誰も数えていなかったため、壊れた tool の反復 (293 回・23 分) を
        # refusal streak が止められなかった。許可済み tool の実行結果ごとに
        # (name, ok, error) を通知する。error は失敗種別の識別子 (`exception` /
        # `invalid_args` / tool が返した error 文字列) — codex 是正束レビュー
        # Important 1: 業務エラー (loader_rejected / no_history 等) を種別ごとに
        # 分けて数える。許可外の名前は tool 呼び出しでないので通知しない。
        # hook の例外は握る (Important 2: execute は例外を送出しない契約 —
        # dispatcher / LocalRunner がそれを前提にしている)。
        self._on_result = on_result

    def register(self, tool: ToolDef) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool: {tool.name}")
        self._tools[tool.name] = tool

    def register_all(self, tools: list[ToolDef]) -> None:
        for t in tools:
            self.register(t)

    def names(self) -> list[str]:
        return list(self._tools)

    def openai_tools(self, allowed: list[str]) -> list[dict]:
        return [{"type": "function",
                 "function": {"name": t.name, "description": t.description,
                              "parameters": copy.deepcopy(t.parameters)}}
                for n, t in self._tools.items() if n in allowed]

    def execute(self, name: str, arguments: dict, allowed: list[str]) -> str:
        if self._on_execute is not None:
            try:
                self._on_execute()
            except Exception:  # noqa: BLE001 — 観測フックは実行を止めない
                _log.warning("on_execute hook raised", exc_info=True)
        # F2: check isinstance first to avoid TypeError on unhashable name
        if not isinstance(name, str):
            return self._failure(
                {"error": f"tool name must be str, got {type(name).__name__!r}"},
                fault=FAULT_ARGUMENTS)
        if name not in allowed or name not in self._tools:
            return self._failure(
                {"error": f"tool {name!r} not allowed"}, fault=FAULT_ARGUMENTS,
                available=available_names(n for n in self._tools if n in allowed))
        tool = self._tools[name]
        invalid = self._validate_arguments(name, tool, arguments)
        if invalid is not None:
            return invalid
        return self._invoke(name, tool, arguments)

    def _validate_arguments(self, name: str, tool: ToolDef,
                            arguments: dict) -> str | None:
        # F1: Catch Exception to handle SchemaError and ValidationError
        try:
            jsonschema.validate(arguments, tool.parameters)
        except Exception as e:
            try:
                msg = safe_text(e.message if hasattr(e, "message") else str(e))
            except Exception:
                msg = type(e).__name__
            self._notify_result(name, False, "invalid_args")
            payload = {"error": f"invalid arguments: {msg}"}
            if isinstance(e, jsonschema.ValidationError):
                return self.arguments_failure(name, payload["error"])
            if isinstance(e, jsonschema.SchemaError):
                return self._failure(payload, **harness_fault(
                    retryable=False,
                    next_action="この道具は使わず、他の作業を続けてください"))
            return self._failure(payload)
        return None

    def arguments_failure(self, name: str, error: str) -> str:
        """呼び方の間違いの応答。必須の引数と型を添える。"""
        tool = self._tools.get(name)
        extra = {}
        if tool is not None:
            extra["expected_arguments"] = _required_arguments(tool.parameters)
        return self._failure({"error": error}, fault=FAULT_ARGUMENTS, **extra)

    def _failure(self, payload: dict, **explanation: object) -> str:
        """registry 自身が作る失敗の応答。"""
        if self._explain_faults:
            payload = {**payload, **explanation}
            if "fault" not in payload:
                payload["fault_note"] = UNKNOWN_FAULT_NOTE
        return json.dumps(payload, ensure_ascii=False)

    def _invoke(self, name: str, tool: ToolDef, arguments: dict) -> str:
        """検証済みの呼出しを実行する。LLM に返す文字列を返す。"""
        try:
            result = tool.func(**arguments)
        except Exception as e:  # noqa: BLE001 — LLM に返して継続
            # F3, F4: guard formatting, use safe_error_text
            try:
                error_msg = safe_error_text(e)
            except Exception:
                error_msg = type(e).__name__
            _log.warning("tool %s failed: %s", name, error_msg)
            self._notify_result(name, False, "exception")
            # `tool_fault` は例外を投げた側が原因を知っているときに付ける欄
            explanation = getattr(e, "tool_fault", None)
            if not explanation and not self._accepts(tool, arguments):
                return self.arguments_failure(name, error_msg)
            return self._failure({"error": error_msg}, **(explanation or {}))
        if (self._explain_faults and isinstance(result, dict)
                and ("error" in result or result.get("passed") is False)
                and "fault" not in result):
            result = {**result, "fault_note": UNKNOWN_FAULT_NOTE}
        try:
            payload = json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as e:
            # 直列化できない戻り値は「届かない結果」— 成功として streak を戻さない
            # (codex Minor 4)。LLM には error として返す。
            self._notify_result(name, False, "exception")
            return self._failure(
                {"error": f"unserializable tool result: {type(e).__name__}"},
                **harness_fault(
                    retryable=False,
                    next_action="この道具は使わず、他の作業を続けてください"))
        if isinstance(result, dict) and "error" in result:
            if (self._on_budget_refusal is not None
                    and result.get("fault") == FAULT_BUDGET):
                self._notify_budget_refusal(name, str(result["error"]))
            else:
                self._notify_result(name, False, str(result["error"]))
            return payload
        self._notify_result(name, True, None)
        return payload

    @staticmethod
    def _accepts(tool: ToolDef, arguments: dict) -> bool:
        """関数がこの引数の組を受け取れるか (schema に無い余分な引数の判別)。"""
        try:
            inspect.signature(tool.func).bind(**arguments)
        except TypeError:
            return False
        except ValueError:  # signature が取れない
            return True
        return True

    def _notify_budget_refusal(self, name: str, error: str) -> None:
        try:
            self._on_budget_refusal(name, error)
        except Exception:  # noqa: BLE001 — 観測フックは実行を止めない
            _log.warning("on_budget_refusal hook raised", exc_info=True)

    def _notify_result(self, name: str, ok: bool, error: str | None) -> None:
        if self._on_result is None:
            return
        try:
            self._on_result(name, ok, error)
        except Exception:  # noqa: BLE001 — 観測フックは実行を止めない
            _log.warning("on_result hook raised", exc_info=True)

    def func(self, name: str) -> Callable[..., object]:
        return self._tools[name].func
