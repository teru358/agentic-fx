"""``afx mcp``: 運用 API を読む stdio MCP server。書くのは 3 つだけ。``afx_confirm`` の決定
(確認画面で利用者が選んだときに限る)、``afx_improve_run`` の改善の指示の開始・続き・中止、
``afx_request`` の依頼の作成・取下げと件数を限った作業。

supervisor の鍵と ``ApiClient`` だけを使い、DB・設定・``plugins/`` は自分では開かない。
道具の失敗は固定の文を道具の応答にして返し、server は終わらない。stdout には
JSON-RPC の行だけを書く。
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import select
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, TextIO

import jsonschema

from agentic_fx.core import improve_repeat as ir
from agentic_fx.loops import approval_facts
from agentic_fx.plugin import loader
from agentic_fx.setup.settings_change import MCP_FIELDS
from agentic_fx.tools.mcp_shim import _SUPPORTED_PROTOCOL_VERSIONS, McpShimDispatcher
from agentic_fx.tools.registry import ToolDef, ToolRegistry

from . import keys, market_map_view, mcp_confirm, mcp_requests, redactor, supervise_view
from .client import (_JOB_ID, _TERMINAL_JOB_STATES, MESSAGES, RC_UNREACHABLE, ApiClient,
                     ClientError)
from .contracts import Principal

MAX_RESPONSE_BYTES = 32 * 1024
MAX_REQUEST_BYTES = 64 * 1024
# 応答の 1 行のうち、本文のほか (jsonrpc の枠と id) に見込む長さ
_ENVELOPE_BYTES = 512
_MAX_ID_CHARS = 128
_log = logging.getLogger(__name__)

UNKNOWN = "不明"
CONFIRM_TOOL = "afx_confirm"
_WRITE_TOOLS = frozenset({CONFIRM_TOOL, "afx_improve_run", "afx_request"})
CONFIRM_BUSY = "確認の途中です。確認画面が終わってから呼び直してください"
_REQUEST_ID = {"type": "string", "pattern": "^r[1-9][0-9]{0,17}$"}
_CONFIRM_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["id"],
    "properties": {"id": {"anyOf": [
        {"type": "integer", "minimum": 1, "maximum": 2 ** 63 - 1}, _REQUEST_ID]}}}
NO_WARNINGS_FIELD = "警告の欄が無い"

# 失敗の固定文: (何が起きているか, 次にすること)
_FAILURES = {
    "invalid_argument": ("引数が受け付けられません", "history と before の値を確かめてください"),
    "no_key": ("supervisor の鍵を読めません",
               "作業 root (--root) を確かめ、daemon を止めて `afx keys enroll supervisor` を"
               "実行してから起動し直すよう利用者に依頼してください"),
    "daemon_unreachable": ("afx の daemon に接続できません",
                           "daemon が動いているかの確認と起動を利用者に依頼してください"),
    "rejected_key": ("daemon が supervisor の鍵を受け付けません",
                     "鍵を登録・交換した後は daemon の再起動が要ります。利用者に依頼してください"),
    "forbidden": ("この読取の権限がありません",
                  "daemon の版と鍵の登録を利用者に確認してください"),
    "busy": ("daemon が混雑しているか停止中で、要求を受け付けません",
             "少し待ってから呼び直してください。続くなら利用者に知らせてください"),
    "old_daemon": ("daemon にこの読取の口がありません (版が古い可能性があります)",
                   "afx の更新と再起動を利用者に依頼してください"),
    "not_found": ("対象がありません", "引数の無い一覧で id を確かめてください"),
    "request_failed": ("daemon から結果を得られませんでした",
                       "少し待ってから呼び直してください。続くなら利用者に知らせてください"),
}
_CODE = re.compile(r"[a-z_]{1,40}")

IMPROVE_PATH = "/v1/supervise/improve"
IMPROVE_RUN_TOOL = "afx_improve_run"
# action ごとの引数: (必須, 任意)。action と seq はどれにも要る
_IMPROVE_ARGUMENTS = {
    "start": (("objective", "deadline_at"), ("max_runs", "runs", "backend", "model", "idle_limit")),
    "continue": ((), ("runs", "note")),
    "cancel": ((), ()),
}
_RUNS = {"type": "integer", "minimum": 1, "maximum": ir.MAX_RUNS}
_IMPROVE_RUN_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["action", "seq"],
    "properties": {
        "action": {"type": "string", "enum": list(_IMPROVE_ARGUMENTS)},
        "seq": {"type": "integer", "minimum": 0, "maximum": 2 ** 63 - 1},
        "objective": {"type": "string"}, "deadline_at": {"type": "string"},
        "max_runs": _RUNS, "runs": _RUNS, "idle_limit": _RUNS, "note": {"type": "string"},
        "backend": {"type": "string", "enum": ["codex", "claude", "opencode"]},
        "model": {"type": "string"}}}
# 指示の状態のうち、親の process が作る欄。ここに無い欄は untrusted_text へ分ける
_IMPROVE_KEYS = frozenset({
    "fetched_at", "seq", "directive", "running", "requested_runs", "last_stop_reason", "manual_runs_24h",
    "runs", "history", "omitted_runs", "value", "reason"})
_DIRECTIVE_KEYS = frozenset({
    "id", "state", "end_reason", "created_at", "deadline_at", "ended_at", "max_runs",
    "used_runs", "remaining_runs", "consecutive_failures", "idle_limit", "consecutive_idle", "backend", "model",
    "check_failures", "check_failure", "value", "reason"})
_RUN_KEYS = frozenset({
    "no", "state", "mission_id", "started_at", "finished_at", "failure", "candidates",
    "backend", "model", "trials"})
_CANDIDATE_KEYS = frozenset({"name", "kind", "stage", "passed"})
_UNKNOWN_KEYS = frozenset({"value", "reason"})
_HISTORY_OMITTED = "続きは返された before を history=true と共に渡してください"
_OLDER_RUNS_OMITTED = "新しい回から順に載せています。古い回は省きました"

# 何もしなかったと daemon が返したときの固定語: (何が起きているか, 次にすること)
_NOT_APPLIED = {
    "external_model": (
        "opencode の外部のモデルは選べません (内容が外へ送られるため)",
        "afx_config の一覧にあるローカルのモデルを選んでください"),
    "opencode_unverified": (
        "opencode の動作がまだ確かめられていません (improve.llama_swap_verified が false)",
        "端末での確認と設定を利用者に依頼するか、別の backend を選んでもらってください"),
    "opencode_endpoint": (
        "設定の llama_swap.base_url が、隔離した opencode のつなぐ先 (127.0.0.1:8080) と違います",
        "設定を利用者に確認するか、別の backend を選んでもらってください"),
    "market_open": (
        "取引判断もローカルのモデルを使うので、opencode の改善は閉場中しか始めません。"
        "次に市場が開くまでに終えられないので、始めていません",
        "閉場した後に始め直すか、別の backend を選ぶかを利用者に聞いてください"),
    "model_not_found": (
        "そのモデルは一覧にありません",
        "afx_config の一覧で名前を確かめ、利用者に選び直してもらってください"),
    "check_limit": (
        "選んだモデルの確認に 3 回落ちたので、この指示は続けられません",
        "check_failure の理由を利用者に伝え、action=cancel で中止して選び直すかを聞いてください"),
    "seq_mismatch": (
        "見た後に指示か回の状態が変わりました。何もしていません",
        "この state を読み、前に送った開始や続きが反映されていないかを確かめてください。"
        "まだ要るときだけ、今の seq を添えて呼び直します"),
    "no_active_directive": (
        "有効な指示がありません",
        "利用者が範囲 (目的と期限。回数は任意) を決めたときだけ action=start で始めてください"),
    "active_directive_exists": (
        "有効な指示がすでにあります (同時に 1 件)",
        "続けるなら action=continue。範囲を変えるには、利用者に確かめてから action=cancel し、"
        "走行中の回が終わってから始めます"),
    "improve_running": (
        "別の改善の job か、前の指示の回が走行中です",
        "終わってから afx_improve で確かめ、そのときの seq を添えて呼んでください"),
    "directive_ended": (
        "指示は終わっています。再開はできません",
        "end_reason を利用者に伝えてください。続けるには利用者が新しい範囲を決めて start します"),
}
_NOT_APPLIED_OTHER = ("daemon は何もしませんでした (この版が知らない理由です)",
                      "state を確かめ、理由の語を利用者に伝えてください")
# 受け付けられていないと分かる失敗。ここに無い理由語は _FAILURES の文を使う
_WRITE_FAILURES = {
    "forbidden": ("この操作の権限がありません",
                  "daemon の版と鍵の登録を利用者に確認してください"),
    "old_daemon": ("daemon にこの操作の口がありません (版が古い可能性があります)",
                   "afx の更新と再起動を利用者に依頼してください"),
    "invalid_argument": (
        "引数が受け付けられません",
        "形と範囲を直してください。start は objective・deadline_at (max_runs・runs・idle_limit は任意。"
        "backend と model は両方を渡すか、両方省く)、continue は runs と note (どちらも任意)、cancel は seq だけです。"
        "目的と補足に鍵・URL・path・長い番号に見える部分があると断られます。普通の文でも "
        "`+/-` や `5%/PF` の `/` は path に見えるので、言い換えてください"),
}
RESULT_UNKNOWN = "受け付けられたか不明。もう一度送らず `afx_improve` で確かめる"
# server が列挙した値を載せる欄。高エントロピーの判定だけを掛けない
_IDENTIFIER_KEYS = frozenset({"event"})
_HEX64 = re.compile(r"[0-9a-f]{64}")

REQUESTS_PATH = "/v1/supervise/requests"
TASKS_PATH = "/v1/supervise/tasks"
CONFIG_PATH = "/v1/supervise/config"
REQUEST_TOOL = "afx_request"
# 依頼の種類ごとの引数 (reason はどれにも要る)
_REQUEST_KINDS = {
    "strategy_stop": ("name",),
    "policy_add": ("text",),
    "policy_remove": ("policy_id",),
    "policy_replace": ("policy_id", "text"),
    "news_source_set": ("source_id", "enabled"),
    "news_source_add": ("name", "url"),
    "settings_apply": (),
}
# 省ける引数と、省いたときの値
_REQUEST_DEFAULTS = {"news_source_add": {"fetcher": "feed"}, "settings_apply": {"changes": None}}
# 取得の確認の job を待つ長さと間隔
NEWS_WAIT_SECONDS = 25.0
NEWS_POLL_SECONDS = 0.25
# 設定の反映の検査は 60 秒で打ち切られる。書込みの順番待ちの分を足す
SETTINGS_WAIT_SECONDS = 90.0
SETTINGS_POLL_SECONDS = 0.5
# action ごとの引数。create は種類で決まる
_REQUEST_ARGUMENTS = {
    "list": (), "create": None, "withdraw": ("id",), "backlog_add": ("text",),
    "backlog_reject": ("backlog_id",), "reevaluate": ("name",),
}
_POSITIVE = {"type": "integer", "minimum": 1, "maximum": 2 ** 62 - 1}
_REQUEST_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["action"],
    "properties": {
        "action": {"type": "string", "enum": list(_REQUEST_ARGUMENTS)},
        "kind": {"type": "string", "enum": list(_REQUEST_KINDS)},
        "name": {"type": "string"}, "text": {"type": "string"}, "reason": {"type": "string"},
        "policy_id": _POSITIVE, "source_id": _POSITIVE, "enabled": {"type": "boolean"},
        "url": {"type": "string"}, "fetcher": {"type": "string", "enum": ["feed", "web"]},
        "changes": {"type": ["object", "null"]},
        "backlog_id": _POSITIVE, "id": _REQUEST_ID}}
_REQUEST_KEYS = ("kind", "state", "origin", "created_at", "expires_at", "decided_at",
                 "decided_via", "finished_at", "outcome", "target", "stage")
_REQUEST_NOT_APPLIED = {
    "duplicate_text": ("同じ本文の方針がすでにあります", "今の方針を利用者に伝えてください"),
    "not_delivered": ("書き換えた方針が全部は渡りません",
                      "本文を短くするか、先に別の方針を消してください"),
    "already_waiting": ("同じ対象の依頼がすでに待っています。新しくは作っていません",
                        "request の id を利用者に伝えてください"),
    "too_many_waiting": ("待ちの依頼が上限に達しています",
                         "先に待ちの依頼を利用者に決めてもらうか、取り下げてください"),
    "target_not_found": ("対象がありません",
                         "afx_config か afx_strategies で対象を確かめてください"),
    "no_change": ("もうその状態です。何も変わらないので作っていません",
                  "今の状態を利用者に伝えてください"),
    "secret_text": ("本文に鍵のように見える部分があるので、依頼を作っていません",
                    "利用者の端末の `afx ctl` で消してください、と利用者に伝えてください"),
    "daily_limit": ("24 時間の件数の上限です", "時間を置く必要があることを利用者に伝えてください"),
    "invalid_state": ("今の状態ではできません", "対象の状態を確かめて利用者に伝えてください"),
    "busy": ("別の依頼の検査か再評価が走っています", "終わってから呼び直してください"),
    "not_allowed": (
        "MCP からは変えられない項目があるので、依頼を作っていません",
        "detail.paths の項目は config/settings.yaml を利用者に直接直してもらい、"
        "changes なしで頼んでください。changes で変えられる項目は detail.allowed です"),
    "account_currency": (
        "口座の通貨はこの方法では変えられません",
        "利用者に伝え、config/settings.yaml の account_currency を元の値に戻してもらってください"),
    "starting_balance": (
        "開始残高はこの方法では変えられません",
        "利用者に伝え、config/settings.yaml の paper.starting_balance を元の値に戻してもらってください"),
    "open_pair_missing": (
        "終わっていない注文がある通貨は pairs から外せません",
        "その通貨の注文が終わってから頼み直してください。今ほかの変更を反映するなら、"
        "利用者に pairs へ戻してもらってください"),
    "secret": (
        "鍵の形をした値があるので、依頼を作っていません",
        "値は会話に貼らず、鍵は .env に置いて設定から除くよう利用者に伝えてから頼み直してください"),
    "no_changes": (
        "稼働中の設定との違いがありません",
        "afx_config で今の値を利用者に伝えてください。file を直した場合は保存されたか確かめてもらってください"),
    "edit_refused": (
        "changes では設定 file を書き換えられません (理由の語は detail.code)",
        "file_changed なら検査の間に file が変わったので、もう一度頼んでください。ほかは "
        "config/settings.yaml を利用者に直接直してもらい、changes なしで頼んでください"),
    "check_failed": (
        "この内容では起動の検査に通らないので、依頼を作っていません",
        "detail.findings の指摘を利用者に伝え、直してから頼み直してください"),
    "model_not_found": (
        "指定のモデルは使えるモデルの一覧にありません",
        "detail.models を利用者に示して選び直してもらってください "
        "(detail.truncated が true なら一覧は途中まで)"),
    "external_model": (
        "opencode の外部モデル (opencode/…) は内容が外へ送られるので受けません",
        "afx_config の settings.models にあるモデルを利用者に選んでもらってください"),
    "not_under_systemd": (
        "afx が afx.service として動いていないので、ここからは反映できません",
        "利用者に設定 file を直して afx を起動し直してもらってください"),
    "unit_not_restarting": (
        "afx.service が反映の後に起こし直される設定になっていません",
        "利用者に unit の Restart・RestartPreventExitStatus・SuccessExitStatus を直してもらい、"
        "systemctl --user daemon-reload の後に頼み直してください"),
    "too_many_applies": (
        "設定の反映は 30 分に 3 回までです",
        "時間を置いてから頼み直す必要があることを利用者に伝えてください"),
    "diff_too_large": (
        "差分が大きすぎて、確認画面に全部を出せません",
        "changes の項目を分けて頼んでください。file の直接編集は、一部ずつ直して反映してもらってください"),
    "exchange_unsupported": (
        "この file system では changes で設定 file を入れ替えられません",
        "config/settings.yaml を利用者に直接直してもらい、changes なしで頼んでください"),
}
_REQUEST_CREATED = ("依頼を作りました。まだ何も変わっていません。決めるのは利用者です。"
                    "続けて afx_confirm に id を渡し、利用者に選んでもらってください")
# ニュース源の追加を断った理由の語: (何が起きているか, 次にすること)
_NEWS_NOT_APPLIED = {
    "secret_url": ("URL に鍵のように見える部分があるので、依頼を作っていません",
                   "利用者の端末の `afx news add` (URL は標準入力) で足してください、と伝えてください"),
    "private_address": ("公開の宛先ではないので、依頼を作っていません",
                        "利用者の端末の `afx news add` で足してください、と伝えてください"),
    "already_exists": ("同じ名前か URL のニュース源がもうあります",
                       "afx_config で確かめ、無効になっていれば kind=news_source_set で"
                       "有効にする依頼を案内してください"),
    "fetch_failed": ("取得できないので、依頼を作っていません",
                     "理由 (detail) を利用者に伝え、URL を確かめてください"),
    "busy": ("別の取得の確認が走っています", "終わってから呼び直してください"),
}
_NO_ARTICLES = {
    "feed": "取得方式を fetcher=web にして呼び直せます",
    "web": "記事の並ぶ別の URL を利用者に確かめてください",
}
# 確認の終わり方を一覧で読むときの語
_CHECK_STATES = {"checking": "確認中", "created": "依頼を作った", "refused": "断った",
                 "interrupted": "中断"}
NEWS_UNKNOWN = ("依頼を作れたか分かりません。もう一度送らず、`afx_request` の action=list の "
                "checks で確かめる")
NEWS_STILL_CHECKING = ("取得の確認が終わっていません。もう一度送らず、少し置いて "
                       "`afx_request` の action=list の checks で確かめる")
SETTINGS_UNKNOWN = ("設定の反映の依頼を作れたか分かりません。もう一度送らず、`afx_request` の "
                    "action=list に settings_apply の依頼があるか確かめる")
SETTINGS_STILL_CHECKING = ("設定の検査がまだ終わっていません。もう一度送らず、少し置いて "
                           "`afx_request` の action=list に settings_apply の依頼があるか確かめる。"
                           "2 分たっても無ければ、理由は分からないが頼み直せる "
                           "(まだ検査中なら busy と断られ、二重にはならない)")
_REQUEST_FAILURES = {
    "invalid_argument": ("引数が受け付けられません",
                         "action ごとの引数を確かめてください。文は短くし、鍵や長い番号に"
                         "見える部分があると断られます"),
    "invalid_state": ("今の状態ではできません。対象か afx の今の状態を読めませんでした",
                      "afx_strategies か afx_config で対象を確かめて、利用者に伝えてください"),
    "not_found": ("その番号の依頼はありません", "action=list で番号を確かめてください"),
}
_WITHDRAW_NOT_WAITING = ("待ちでない依頼は取り下げられません",
                         "action=list で状態を確かめてください")
REQUEST_UNKNOWN = ("受け付けられたか不明。もう一度送らず、`afx_request` の action=list "
                   "(課題は `afx_config`、再評価は `afx_approvals`) で確かめる")

# 承認の材料のうち、親の process が作る欄。ここに無い欄は untrusted_text へ分ける。
_TRUSTED_APPROVAL_KEYS = frozenset({
    "id", "kind", "status", "decided_by", "decided_at", "expires_at", "warnings",
    "gate_warnings", "gate_lines", "gate_unreadable", "similar_to", "scale_columns",
    "quality_matches", "quality_matches_omitted", "candidate_origin", "reevaluation",
    "deploy_phase", "evaluated_until", "in_sample", "holdout", "baseline", "rejudge_findings",
    "baseline_hash_warning", "base_check", "display_timezone", "excess", "excess_lines",
    "past_verdict_lines", "overlap_lines", "eval_timeframe", "base_interval",
})
_DROPPED_APPROVAL_KEYS = frozenset({"payload_sha256", "asserted_actor"})


class _Failed(Exception):
    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


# ------------------------------------------------------------ redaction

def clean(value: object, key: str | None = None, *, trusted: bool = True) -> object:
    """文字列を伏せ字に通す。``trusted`` の欄の欄名と識別子は、高エントロピーの判定を掛けない。"""
    if isinstance(value, dict):
        redact = redactor.redact_identifier if trusted else redactor.redact_strict
        return {redact(k): clean(v, k, trusted=trusted) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v, key, trusted=trusted) for v in value]
    if not isinstance(value, str):
        return value
    if key is not None and redactor.is_credential_key(key):
        return redactor.REDACTED
    if key is not None and "hash" in key and _HEX64.fullmatch(value):
        return value[:12]
    if trusted and (key in _IDENTIFIER_KEYS
                    or key == "name" and loader.is_canonical_plugin_name(value)):
        return redactor.redact_identifier(value)
    return redactor.redact_strict(value)


def approval_view(data: dict) -> dict:
    """承認 1 件の材料を、機械の記録と agent の書いた文に分ける。"""
    out: dict = {}
    untrusted: dict = {}
    for key, value in data.items():
        if key in _DROPPED_APPROVAL_KEYS:
            continue
        if key == "parent_facts":
            # 形の検査を通る表は固定語と数値だけなので、機械の記録として扱える
            try:
                approval_facts.validate_parent_facts(value)
            except approval_facts.FactsError:
                if value is not None:
                    untrusted[key] = clean(value, key, trusted=False)
            else:
                out[key] = clean(value, key)
        elif key in _TRUSTED_APPROVAL_KEYS:
            out[key] = clean(value, key)
        else:
            untrusted[redactor.redact_strict(key)] = clean(value, key, trusted=False)
    change = data.get("change")
    if isinstance(change, dict):
        name = change.get("name")
        if isinstance(name, str) and loader.is_canonical_plugin_name(name):
            out["name"] = redactor.redact_identifier(name)
    if "warnings" not in data:
        out["warnings_field"] = NO_WARNINGS_FIELD
    if untrusted:
        out["untrusted_text"] = untrusted
    return out


def improve_view(state: object) -> tuple[dict, dict]:
    """指示の状態を、機械の記録と、利用者や agent の書いた文 (目的・申し送り) に分ける。"""
    if not isinstance(state, dict):
        return {"value": UNKNOWN, "reason": "invalid_state"}, {}
    untrusted: dict = {}
    extra: dict = {}
    handover: list = []

    def split(row: dict, trusted: frozenset, prefix: str) -> dict:
        kept = {}
        for key, value in row.items():
            if key in trusted:
                kept[key] = (_setting_name(value) if key in ("backend", "model")
                             else clean(value, key))
            else:
                extra[redactor.redact_strict(prefix + key)] = clean(value, key, trusted=False)
        return kept

    def odd(value: object, where: str) -> dict:
        """契約と違う形の値は、書かれた文として扱う。"""
        extra[where] = clean(value, trusted=False)
        return {"value": UNKNOWN, "reason": "invalid_shape"}

    def rows_of(value: object, trusted: frozenset, where: str, each=None) -> object:
        """行の一覧。読めなかった欄の形 (object) と None はそのまま通す。"""
        if value is None:
            return None
        if isinstance(value, dict):
            return split(value, _UNKNOWN_KEYS, f"{where}.")
        if not isinstance(value, list):
            return odd(value, where)
        rows = []
        for index, row in enumerate(value):
            if not isinstance(row, dict):
                rows.append(odd(row, f"{where}.{index}"))
                continue
            row = dict(row)
            rows.append(each(row, index) if each else split(row, trusted, f"{where}.{index}."))
        return rows

    def structured(value, keys, where, children=None):
        if not isinstance(value, dict):
            return odd(value, where)
        value = dict(value)
        result = {}
        for key, handler in (children or {}).items():
            if key in value:
                result[key] = handler(value.pop(key), f"{where}.{key}")
        return {**split(value, frozenset(keys), f"{where}."), **result}

    def trial(value, where):
        def item(value, where):
            return structured(value, ("name", "pair", "timeframes", "versions", "mixed"), where, {
                "last": lambda v, w: structured(v, ("directions", "stop_width", "reward_ratio"), w),
                "levels": lambda v, w: structured(v, ("met", "near", "far", "few_trades"), w),
                "base": lambda v, w: structured(v, ("above", "below", "unknown"), w)})
        return structured(value, ("state", "omitted"), where, {
            "items": lambda v, w: rows_of(v, frozenset(), w, lambda row, index: item(row, f"{w}.{index}"))})

    def run_fields(run, where, keys):
        candidates = run.pop("candidates", None)
        trials = run.pop("trials", None)
        kept = split(run, keys, f"{where}.")
        if candidates is not None:
            kept["candidates"] = rows_of(candidates, _CANDIDATE_KEYS, f"{where}.candidates")
        if trials is not None:
            kept["trials"] = trial(trials, f"{where}.trials")
        return kept

    def one_run(run: dict, _index: int) -> dict:
        lines = run.pop("handover", None)
        number = clean(run.get("no"))
        kept = run_fields(run, f"runs.{number}", _RUN_KEYS)
        if lines:
            handover.append({"no": number, "mission_id": clean(run.get("mission_id")),
                             "lines": clean(lines, "handover", trusted=False)})
        return kept

    top = dict(state)
    nested: dict = {}
    if "directive" in top:
        directive = top.pop("directive")
        if isinstance(directive, dict):
            directive = dict(directive)
            if "objective" in directive:
                untrusted["objective"] = clean(directive.pop("objective"), "objective",
                                               trusted=False)
            nested["directive"] = split(directive, _DIRECTIVE_KEYS, "directive.")
        else:
            nested["directive"] = None if directive is None else odd(directive, "directive")
    if "runs" in top:
        nested["runs"] = rows_of(top.pop("runs"), _RUN_KEYS, "runs", one_run)
    if isinstance(top.get("history"), dict):
        history = top.pop("history")
        notes = []
        def history_run(row, _index):
            mission_id = row.get("mission_id")
            note = row.pop("note", None)
            notes.append({"mission_id": mission_id, "note": clean(note, trusted=False)})
            return run_fields(row, f"history.runs.{mission_id}",
                              frozenset(("mission_id", "finished_at")))
        history = dict(history)
        history_runs = rows_of(history.pop("runs", []), frozenset(), "history.runs", history_run)
        nested["history"] = {**split(history, frozenset(("before",)), "history."),
                             "runs": history_runs}
        untrusted["notes"] = notes
    out = {**split(top, _IMPROVE_KEYS, ""), **nested}
    if handover:
        untrusted["handover"] = handover
    if extra:
        untrusted["extra"] = extra
    return out, untrusted


# ------------------------------------------------------------ settings

_STAGE_WORDS = {"draining": "改善と取引判断が終わるのを待っている",
                "handed_off": "設定を確定し、再起動に入った"}


def _setting_name(value: object) -> object:
    """項目名・backend・モデル名などは名前の形ならそのまま出す。違えば伏せ字に通す。"""
    if isinstance(value, list):
        return [_setting_name(v) for v in value]
    if not isinstance(value, str):
        return clean(value)
    if mcp_requests.is_settings_name(value):
        return value
    return redactor.redact_strict(value)


def _fixed_text(value: object) -> object:
    """候補の値を含まない固定の文と項目名。知られた形の鍵だけを伏せる。"""
    if isinstance(value, dict):
        return {_fixed_text(k): _fixed_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_fixed_text(v) for v in value]
    if not isinstance(value, str):
        return value
    if mcp_requests.has_key(value):
        return redactor.REDACTED
    return approval_facts.display_text(value, 500)


def settings_view(settings: object) -> object:
    """``afx_config`` の ``settings``。全部の文字列を名前として扱う。"""
    if not isinstance(settings, dict):
        return clean(settings, "settings")
    out = clean(settings)
    values, models = settings.get("values"), settings.get("models")
    if isinstance(values, dict):
        out["values"] = {_setting_name(k): _setting_name(v) for k, v in values.items()}
    if isinstance(models, dict):
        out["models"] = {
            backend: ({**clean(row), "models": _setting_name(row["models"])}
                      if isinstance(row, dict) and isinstance(row.get("models"), list)
                      else clean(row))
            for backend, row in models.items()}
    return out


def health_view(data: dict) -> dict:
    out = clean(data)
    faults = data.get("current_faults")
    if isinstance(faults, list):
        for shown, fault in zip(out["current_faults"], faults):
            if isinstance(fault, dict) and fault.get("code") == "model_unavailable":
                for key in ("role", "backend", "model"):
                    if key in fault:
                        shown[key] = _setting_name(fault[key])
            if isinstance(fault, dict) and fault.get("code") == "settings_fallback":
                shown["reason"] = _fixed_text(fault.get("reason"))
    return out


def _settings_row(row: dict) -> dict:
    """一覧の設定の反映の行に足す欄。"""
    target, stage, outcome = row.get("target"), row.get("stage"), row.get("outcome")
    out: dict = {}
    if isinstance(target, dict):
        out["target"] = {key: _setting_name(value) for key, value in target.items()}
    if row.get("state") == "running" and stage in _STAGE_WORDS:
        out["stage_message"] = _STAGE_WORDS[stage]
    if outcome is not None:
        out["outcome_message"] = mcp_requests.outcome_text(
            row.get("state"), {"outcome": outcome, "status": row.get("state")})
    detail = row.get("detail")
    if isinstance(detail, dict) and detail.get("kept_file") is not None:
        out["kept_file"] = _setting_name(detail["kept_file"])
    if isinstance(detail, dict) and detail.get("start_error") is not None:
        out["start_error"] = _fixed_text(detail["start_error"])
    return out


# ------------------------------------------------------------ size

def _size(payload: dict) -> int:
    """応答の行に載る byte 数。本文は JSON の文字列としてもう一度 escape される。"""
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "replace")) + _ENVELOPE_BYTES


def _container(payload: dict, path: str) -> list | None:
    node: object = payload
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, list) else None


def _count(payload: dict, found: dict, totals: dict, narrow: str) -> None:
    """一覧の総数・表示数・省略の印を付ける。"""
    payload["total_items"] = totals
    payload["shown_items"] = {path: len(items) for path, items in found.items()}
    payload["truncated"] = any(
        totals[path] is None or len(items) < totals[path] for path, items in found.items())
    if payload["truncated"]:
        payload["narrow_by"] = narrow


def fit(payload: dict, lists: tuple[str, ...], narrow: str,
        totals: dict[str, object] | None = None) -> dict:
    """上限を超える応答は、一覧の末尾の項目か大きい欄を丸ごと外して、外したことを返す。

    ``totals`` を渡した一覧には、大きさに関係なく総数・表示数・省略の印を付ける。
    """
    if totals is not None:
        found = {path: items for path in totals
                 if (items := _container(payload, path)) is not None}
        if found:
            totals = {path: totals[path] for path in found}
            _count(payload, found, totals, narrow)
    if _size(payload) <= MAX_RESPONSE_BYTES:
        return payload
    payload = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
    found = {path: items for path in lists
             if (items := _container(payload, path)) is not None}
    totals = payload.get("total_items") or {path: len(items) for path, items in found.items()}
    # 後で足すと上限を超えて欄ごと落ちるので、表示数の欄は省く前から数に入れる
    payload.update(truncated=True, narrow_by=narrow, total_items=totals,
                   shown_items={path: len(items) for path, items in found.items()})
    while _size(payload) > MAX_RESPONSE_BYTES and any(found.values()):
        max(found.values(), key=lambda items: len(json.dumps(items, ensure_ascii=False))).pop()
    payload["shown_items"] = {path: len(items) for path, items in found.items()}
    omitted: list[str] = []
    keep = {"fetched_at", "id", "kind", "status", "name", "truncated", "narrow_by",
            "total_items", "shown_items", "warnings_field", "omitted_fields",
            "waiting_requests"}
    while _size(payload) > MAX_RESPONSE_BYTES:
        fields = [(None, key) for key in payload
                  if key not in keep | {"warnings", "untrusted_text"}]
        fields += [("untrusted_text", key) for key in payload.get("untrusted_text", ())]
        if not fields:
            # 警告の欄だけで上限を超える
            fields = [(None, key) for key in payload if key not in keep]
        if not fields:
            break
        parent, key = max(fields, key=lambda f: len(json.dumps(
            (payload[f[0]] if f[0] else payload)[f[1]], ensure_ascii=False)))
        del (payload[parent] if parent else payload)[key]
        omitted.append(f"{parent}.{key}" if parent else key)
        payload["omitted_fields"] = omitted
    return payload


# ------------------------------------------------------------ API

def _client(root: Path) -> ApiClient:
    try:
        keys.read_token(keys.key_dir(root), Principal.SUPERVISOR)
    except (keys.KeySetError, OSError, ValueError):
        raise _Failed("no_key") from None
    try:
        return ApiClient(root, Principal.SUPERVISOR)
    except ClientError:
        # 設定 file が壊れていると接続先が決まらない。文面は file の場所を含むので渡さない
        raise _Failed("daemon_unreachable") from None


class Reader:
    """supervisor の鍵で運用 API を読む。失敗は固定の理由語にする。"""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def get(self, path: str, params: dict | None = None) -> dict:
        client = _client(self._root)
        try:
            reply = client.request(
                "GET", path, params=params)
        except ClientError as err:
            # client の文面は socket や鍵の場所を含むので、理由語に置き換える
            for key, reason in (("unauthenticated", "rejected_key"), ("forbidden", "forbidden"),
                                ("unavailable", "busy")):
                if err.message == MESSAGES[key]:
                    raise _Failed(reason) from None
            raise _Failed("daemon_unreachable") from None
        if reply.data is None:
            code = reply.code if _CODE.fullmatch(reply.code or "") else None
            if code == "not_found":
                raise _Failed("not_found")
            raise _Failed("request_failed", code)
        return reply.data

    def improve_run(self, body: dict) -> dict | None:
        """改善の指示を 1 回だけ送る。受け付けられていないと分かれば ``_Failed``、
        受け付けられたか分からなければ None。"""
        client = _client(self._root)
        try:
            # 冪等 key は要るが、応答を失っても送り直さない
            reply = client.request("POST", IMPROVE_PATH, body=body, idempotent=True,
                                   resend=False)
        except ClientError as err:
            for key, reason in (("unauthenticated", "rejected_key"), ("forbidden", "forbidden"),
                                ("peer_rejected", "forbidden")):
                if err.message == MESSAGES[key]:
                    raise _Failed(reason) from None
            # 混雑や停止中の返事は、記録した後の読取で起きたものと区別できないので結果不明にする
            if (err.rc == RC_UNREACHABLE
                    and err.message not in (MESSAGES["lost"], MESSAGES["unavailable"])):
                raise _Failed("daemon_unreachable") from None
            return None
        if reply.data is None:
            reason = {"invalid_argument": "invalid_argument",
                      "payload_too_large": "invalid_argument",
                      "not_found": "old_daemon"}.get(reply.code)
            if reason is not None:
                raise _Failed(reason)
        return reply.data

    def request_write(self, path: str, body: dict) -> tuple[dict | None, str | None]:
        """依頼の書込みを 1 回だけ送る。戻りは (応答, 断られた理由)。どちらも None なら、
        受け付けられたか分からない。"""
        client = _client(self._root)
        try:
            # 冪等 key は要るが、応答を失っても送り直さない
            reply = client.request("POST", path, body=body, idempotent=True, resend=False)
        except ClientError as err:
            for key, reason in (("unauthenticated", "rejected_key"), ("forbidden", "forbidden"),
                                ("peer_rejected", "forbidden")):
                if err.message == MESSAGES[key]:
                    raise _Failed(reason) from None
            if (err.rc == RC_UNREACHABLE
                    and err.message not in (MESSAGES["lost"], MESSAGES["unavailable"])):
                raise _Failed("daemon_unreachable") from None
            return None, None
        if reply.data is not None:
            return reply.data, None
        reason = {"invalid_argument": "invalid_argument",
                  "payload_too_large": "invalid_argument",
                  "invalid_state": "invalid_state", "not_found": "not_found"}.get(reply.code)
        return None, reason

    def decide_request(self, number: int, decision: str,
                       digest: str) -> tuple[bool | None, str]:
        return mcp_requests.send_decision(_client(self._root), number, decision, digest)

    def decide(self, kind: str, approval_id: int, digest: str,
               name: str) -> tuple[bool | None, str]:
        """承認か却下を送る。"""
        return mcp_confirm.send_decision(_client(self._root), kind, approval_id, digest, name)


def _failure(exc: _Failed) -> dict:
    happened, next_step = _FAILURES[exc.reason]
    out = {"value": UNKNOWN, "reason": exc.reason, "message": happened, "next": next_step,
           "fetched_at": _now()}
    if exc.detail is not None:
        out["code"] = exc.detail
    return out


def _supervise(reader: Reader, path: str, params: dict | None = None) -> dict:
    try:
        return reader.get(path, params)
    except _Failed as exc:
        # 対象の id を持たない口の 404 は、daemon にその口が無いということ
        raise _Failed("old_daemon") if exc.reason == "not_found" else exc


def _not_sent(reason: str) -> dict:
    happened, next_step = _WRITE_FAILURES.get(reason) or _FAILURES[reason]
    return {"applied": False, "reason": reason, "message": happened, "next": next_step,
            "fetched_at": _now()}


def _result_unknown() -> dict:
    return {"applied": None, "reason": "result_unknown", "message": RESULT_UNKNOWN,
            "fetched_at": _now()}


def _belongs_to_run(item: dict, run: dict) -> bool:
    return ((item.get("mission_id") is not None and item.get("mission_id") == run.get("mission_id"))
            or ("no" in item and item.get("no") == run.get("no")))


def _fit_improve(payload: dict, path: str) -> dict:
    narrow = (_HISTORY_OMITTED if path == "history.runs" else _OLDER_RUNS_OMITTED)
    runs = _container(payload, path)
    if runs is None:
        return fit(payload, (), narrow)
    if _size(payload) <= MAX_RESPONSE_BYTES:
        return payload
    paired = "untrusted_text.notes" if path == "history.runs" else "untrusted_text.handover"
    found = {p: items for p in (path, paired) if (items := _container(payload, p)) is not None}
    totals = {p: len(items) for p, items in found.items()}
    total = len(runs)
    owner = payload.get("state", {}) if path == "state.runs" else payload
    base_omitted = owner.get("omitted_runs", 0)
    owner["omitted_runs"] = base_omitted
    payload.update(truncated=True, narrow_by=narrow, total_items=totals,
                   shown_items={p: len(items) for p, items in found.items()})
    while runs and _size(payload) > MAX_RESPONSE_BYTES:
        removed = runs.pop()
        untrusted = payload.get("untrusted_text", {})
        for key in ("handover", "notes"):
            if isinstance(untrusted.get(key), list):
                untrusted[key][:] = [item for item in untrusted[key] if not _belongs_to_run(item, removed)]
        if isinstance(untrusted.get("extra"), dict):
            prefix = (f"history.runs.{removed.get('mission_id')}." if path == "history.runs"
                      else f"runs.{removed.get('no')}.")
            untrusted["extra"] = {key: value for key, value in untrusted["extra"].items()
                                  if not key.startswith(prefix)}
        owner["omitted_runs"] = base_omitted + total - len(runs)
        payload["shown_items"] = {p: len(items) for p, items in found.items()}
        if path == "history.runs":
            # 1 件も残らないときは、外した回を飛ばして続きを読めるようにする
            numbers = [run["mission_id"] for run in runs if run.get("mission_id") is not None]
            payload["history"]["before"] = numbers[-1] if numbers else removed.get("mission_id")
    return fit(payload, (), narrow)


def _improve_result(data: object) -> dict:
    """POST の応答を道具の応答にする。``applied`` が真偽値でなければ結果不明。"""
    if not isinstance(data, dict) or not isinstance(data.get("applied"), bool):
        return _result_unknown()
    state, untrusted = improve_view(data.get("state"))
    out: dict = {"fetched_at": _now(), "applied": data["applied"]}
    if not data["applied"]:
        reason = data.get("reason")
        known = isinstance(reason, str) and reason in _NOT_APPLIED
        happened, next_step = _NOT_APPLIED[reason] if known else _NOT_APPLIED_OTHER
        out.update(reason=clean(reason), message=happened, next=next_step)
    out["state"] = state
    if untrusted:
        out["untrusted_text"] = untrusted
    return _fit_improve(out, "state.runs")


def request_view(row: object) -> tuple[dict, dict | None]:
    """依頼 1 件を、機械の記録と書かれた文 (理由) に分ける。番号は ``r12`` の形にする。"""
    if not isinstance(row, dict) or type(row.get("id")) is not int:
        return {"value": UNKNOWN, "reason": "invalid_shape"}, None
    number = mcp_requests.label(row["id"])
    out = {"id": number,
           **{key: clean(row.get(key), key) for key in _REQUEST_KEYS}}
    if row.get("kind") == "settings_apply":
        out |= _settings_row(row)
    reason = row.get("reason_text")
    written = None if reason is None else {
        "id": number, "reason": clean(reason, "reason_text", trusted=False)}
    return out, written


def waiting_line(data: dict) -> str:
    """待っている依頼を 1 行にする。固定の語と番号だけを出す。"""
    rows = [row for row in data["items"] if row["state"] == "waiting"]
    if not rows:
        return "待ちの依頼は無い"
    named = ", ".join(
        f"{mcp_requests.label(int(row['id']))} "
        f"{mcp_requests.KIND_WORDS.get(row['kind'], '種類不明')}" for row in rows)
    return f"待ちの依頼 {len(rows)} 件: {named} (中身は afx_request の action=list)"


def _request_refused(reason: str, action: str = "") -> dict:
    happened, next_step = (_REQUEST_FAILURES.get(reason) or _WRITE_FAILURES.get(reason)
                           or _FAILURES[reason])
    if (action, reason) == ("withdraw", "invalid_state"):
        happened, next_step = _WITHDRAW_NOT_WAITING
    return {"applied": False, "reason": reason, "message": happened, "next": next_step,
            "fetched_at": _now()}


def _request_unknown(message: str = REQUEST_UNKNOWN) -> dict:
    return {"applied": None, "reason": "result_unknown", "message": message,
            "fetched_at": _now()}


def _news_refusal(reason: object, fetcher: str, detail: object = None) -> dict:
    """ニュース源の追加を断られたときの道具の応答。"""
    if reason == "no_articles":
        happened, next_step = "記事が 0 件なので、依頼を作っていません", _NO_ARTICLES[fetcher]
    else:
        key = reason if isinstance(reason, str) else ""
        happened, next_step = (_NEWS_NOT_APPLIED.get(key) or _REQUEST_NOT_APPLIED.get(key)
                               or _NOT_APPLIED_OTHER)
    out = {"fetched_at": _now(), "applied": False, "reason": clean(reason),
           "message": happened, "next": next_step}
    if detail is not None:
        out["detail"] = clean(detail)
    return out


def _new_source_result(reader: Reader, request_id: int) -> dict:
    """作った依頼の番号と確かめた結果。見出しは外部の文として分ける。"""
    out: dict = {"fetched_at": _now(), "applied": True, "message": _REQUEST_CREATED,
                 "request": {"id": mcp_requests.label(request_id),
                             "kind": "news_source_add"}}
    try:
        detail = reader.get(f"{REQUESTS_PATH}/{request_id}")
        out["checked"] = clean(detail["checked"])
        headlines = [clean(row["text"], trusted=False) for row in detail["written"]
                     if row["label"].startswith("headline_")]
    except Exception:  # noqa: BLE001 - 依頼は作れているので、番号は返す
        _log.warning("mcp news result unavailable", exc_info=True)
        return out
    if headlines:
        out["untrusted_text"] = {"headlines": headlines}
    return out


def _settings_refusal(reason: object, detail: object = None) -> dict:
    return _request_result("create", {"created": False, "reason": reason,
                                      "detail": detail or None})


def _new_settings_result(request_id: int) -> dict:
    return {"fetched_at": _now(), "applied": True, "message": _REQUEST_CREATED,
            "request": {"id": mcp_requests.label(request_id), "kind": "settings_apply"}}


@dataclass(frozen=True)
class _Checked:
    """検査の job を待ってから結果が決まる依頼の、待つ長さと言い方。"""
    wait_sec: float
    poll_sec: float
    unknown: str
    still_checking: str
    refused: Callable[..., dict]
    created: Callable[[int], dict]


def _checked_kind(reader: Reader, body: dict) -> _Checked | None:
    if body["kind"] == "news_source_add":
        return _Checked(NEWS_WAIT_SECONDS, NEWS_POLL_SECONDS, NEWS_UNKNOWN, NEWS_STILL_CHECKING,
                        lambda reason, detail=None: _news_refusal(
                            reason, body["fetcher"], detail),
                        lambda request_id: _new_source_result(reader, request_id))
    if body["kind"] == "settings_apply":
        return _Checked(SETTINGS_WAIT_SECONDS, SETTINGS_POLL_SECONDS, SETTINGS_UNKNOWN,
                        SETTINGS_STILL_CHECKING, _settings_refusal, _new_settings_result)
    return None


def _create_checked(reader: Reader, body: dict, kind: _Checked) -> dict:
    """依頼を 1 回だけ送り、検査の job を待って 1 回の応答にまとめる。"""
    give_up = time.monotonic() + kind.wait_sec
    data, refused = reader.request_write(REQUESTS_PATH, body)
    if refused is not None:
        return _request_refused("old_daemon" if refused == "not_found" else refused)
    if data is None:
        return _request_unknown(kind.unknown)
    job_id = data.get("job_id")
    if job_id is None:
        if data.get("created") is not False:
            return _request_unknown(kind.unknown)
        out = kind.refused(data.get("reason"))
        if data.get("request") is not None:
            out["request"], written = request_view(data["request"])
            if written is not None:
                out["untrusted_text"] = {"reasons": [written]}
        return out
    try:
        if not isinstance(job_id, str) or _JOB_ID.fullmatch(job_id) is None:
            raise _Failed("request_failed")
        while True:
            job = reader.get(f"/v1/jobs/{job_id}")
            if job.get("state") in _TERMINAL_JOB_STATES:
                break
            if time.monotonic() >= give_up:
                return _request_unknown(kind.still_checking)
            time.sleep(kind.poll_sec)
        result = job["result"] if job.get("state") == "done" else None
        if result is None:
            return _request_unknown(kind.unknown)
        if result["created"] is True and type(result["request_id"]) is int:
            return kind.created(result["request_id"])
        if result["created"] is False:
            return kind.refused(result["reason"], result.get("detail"))
        return _request_unknown(kind.unknown)
    except Exception:  # noqa: BLE001 - 送った後なので「失敗」と言わない
        _log.warning("mcp request check result unavailable", exc_info=True)
        return _request_unknown(kind.unknown)


def _check_views(checks: object) -> list[dict]:
    views = []
    for row in checks if isinstance(checks, list) else []:
        if not isinstance(row, dict) or row.get("state") not in _CHECK_STATES:
            continue
        view = {"at": clean(row.get("at")), "state": _CHECK_STATES[row["state"]]}
        if row.get("reason") is not None:
            view["reason"] = clean(row["reason"])
        if type(row.get("request_id")) is int:
            view["request"] = mcp_requests.label(row["request_id"])
        views.append(view)
    return views


def _request_result(action: str, data: dict) -> dict:
    """POST の応答を道具の応答にする。形が違えば結果不明。"""
    out: dict = {"fetched_at": _now()}
    if action == "withdraw":
        view, written = request_view(data)
        if data.get("state") != "withdrawn":
            return _request_unknown()
        out |= {"applied": True, "request": view}
    else:
        applied = data.get("created" if action == "create" else "applied")
        if not isinstance(applied, bool):
            return _request_unknown()
        out["applied"] = applied
        written = None
        if not applied:
            reason = data.get("reason")
            happened, next_step = _REQUEST_NOT_APPLIED.get(
                reason if isinstance(reason, str) else "", _NOT_APPLIED_OTHER)
            out |= {"reason": clean(reason), "message": happened, "next": next_step}
            if isinstance(data.get("detail"), dict):
                out["detail"] = _fixed_text(data["detail"])
                for key in ("model", "models"):
                    if key in data["detail"]:
                        out["detail"][key] = _setting_name(data["detail"][key])
        elif action == "create":
            out["message"] = _REQUEST_CREATED
        if data.get("request") is not None:
            out["request"], written = request_view(data["request"])
        if data.get("ref") is not None:
            out["ref"] = clean(data["ref"])
    if written is not None:
        out["untrusted_text"] = {"reasons": [written]}
    return fit(out, ("detail.models", "detail.paths"), "一覧は途中までです")


def _market_result(data: dict) -> dict:
    """伏せ字に通す。固定の文は句点を含むので、元の字のまま返す。"""
    out = clean(data)
    holders = ((data, out), *((data.get(key), out.get(key)) for key in ("price_zones", "assets")))
    for source, target in holders:
        if isinstance(source, dict):
            target.update({key: value for key, value in source.items()
                           if isinstance(value, str) and value in market_map_view.FIXED_TEXTS})
    return fit(out, (), "応答が大きすぎるので欄を省きました")


class _Registry(ToolRegistry):
    def arguments_failure(self, name: str, error: str) -> str:
        # 検証の文面は値を引用する。目的と補足は応答に書き戻さない
        if name in (IMPROVE_RUN_TOOL, REQUEST_TOOL):
            error = "invalid arguments"
        return super().arguments_failure(name, error)


# ------------------------------------------------------------ tools

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_registry(reader: Reader) -> ToolRegistry:
    def health(hours: int = 24) -> dict:
        data = health_view(_supervise(reader, "/v1/supervise/health", {"hours": hours}))
        return fit(data, ("anomalies.items", "current_faults", "recent_decisions.items"),
                   "afx_health の hours を小さくしてください")

    def positions(pair: str | None = None) -> dict:
        data = clean(_supervise(reader, "/v1/supervise/positions",
                                None if pair is None else {"pair": pair}))
        return fit(data, ("positions",), "afx_positions の pair を指定してください",
                   {"positions": data.get("total")})

    def strategies(name: str | None = None) -> dict:
        data = clean(_supervise(reader, "/v1/supervise/strategies",
                                None if name is None else {"name": name}))
        return fit(data, ("strategies",), "afx_strategies の name を指定してください",
                   {"strategies": data.get("total")})

    def approvals(id: int | None = None) -> dict:  # noqa: A002 - 道具の引数名
        if id is None:
            fetched_at = _now()
            data = dict(reader.get("/v1/approvals", {"limit": 200}))
            if isinstance(data.get("approvals"), list):
                data["approvals"] = [
                    {k: v for k, v in row.items() if k not in _DROPPED_APPROVAL_KEYS}
                    if isinstance(row, dict) else row for row in data["approvals"]]
            data = clean(data)
            try:
                data["waiting_requests"] = waiting_line(_supervise(reader, REQUESTS_PATH))
            except _Failed as exc:
                data["waiting_requests"] = {"value": UNKNOWN, "reason": exc.reason}
            except Exception:  # noqa: BLE001 - 依頼が読めなくても承認の一覧は返す
                data["waiting_requests"] = {"value": UNKNOWN, "reason": "request_failed"}
            return fit({"fetched_at": fetched_at, **data}, ("approvals", "open_journals"),
                       "afx_approvals に id を指定してください",
                       {"approvals": data.get("total")})
        fetched_at = _now()
        view = approval_view(reader.get(f"/v1/approvals/{id}"))
        return fit({"fetched_at": fetched_at, **view}, (),
                   f"全文は利用者の端末の `afx ctl approval show {id}` で確認してください")

    def improve(history: bool = False, before: int | None = None) -> dict:
        if not supervise_view.valid_history_args(history, before):
            raise _Failed("invalid_argument")
        params = {"history": "true"} if history else None
        if before is not None:
            params["before"] = str(before)
        state, untrusted = improve_view(_supervise(reader, IMPROVE_PATH, params))
        data = {"fetched_at": _now(), **state}
        if untrusted:
            data["untrusted_text"] = untrusted
        return _fit_improve(data, "history.runs" if history else "runs")

    def improve_run(action: str, seq: int, **given) -> dict:
        required, optional = _IMPROVE_ARGUMENTS[action]
        if not set(required) <= set(given) <= set(required + optional):
            return _not_sent("invalid_argument")
        try:
            return _improve_result(reader.improve_run({"action": action, "seq": seq, **given}))
        except _Failed as exc:
            return _not_sent(exc.reason)
        except Exception:  # noqa: BLE001 - 送った後かもしれないので「失敗」と言わない
            _log.warning("mcp improve run failed", exc_info=True)
            return _result_unknown()

    def request(action: str, **given) -> dict:
        required = _REQUEST_ARGUMENTS[action]
        if required is None:
            kind = given.get("kind")
            required = None if kind is None else ("kind", "reason", *_REQUEST_KINDS[kind])
            given = {**_REQUEST_DEFAULTS.get(kind, {}), **given}
            required = None if required is None else (*required, *_REQUEST_DEFAULTS.get(kind, {}))
        if required is None or set(given) != set(required):
            return _request_refused("invalid_argument")
        if action == "list":
            return guarded(request_list)()
        checked = _checked_kind(reader, given) if action == "create" else None
        if checked is not None:
            try:
                return _create_checked(reader, given, checked)
            except _Failed as exc:
                return _request_refused(exc.reason, action)
            except Exception:  # noqa: BLE001 - 送った後かもしれないので「失敗」と言わない
                _log.warning("mcp checked request failed", exc_info=True)
                return _request_unknown(checked.unknown)
        if action == "create":
            path, body = REQUESTS_PATH, given
        elif action == "withdraw":
            path, body = f"{REQUESTS_PATH}/{int(given['id'][1:])}/withdraw", {}
        else:
            path, body = TASKS_PATH, {"action": action, **given}
        try:
            data, refused = reader.request_write(path, body)
            if refused is not None:
                # id を持たない口の 404 は、daemon にその口が無いということ
                if refused == "not_found" and action != "withdraw":
                    refused = "old_daemon"
                return _request_refused(refused, action)
            return _request_unknown() if data is None else _request_result(action, data)
        except _Failed as exc:
            return _request_refused(exc.reason, action)
        except Exception:  # noqa: BLE001 - 送った後かもしれないので「失敗」と言わない
            _log.warning("mcp request write failed", exc_info=True)
            return _request_unknown()

    def request_list() -> dict:
        data = _supervise(reader, REQUESTS_PATH)
        views = [request_view(row) for row in data["items"]]
        out = {"fetched_at": _now(), "waiting": clean(data.get("waiting")),
               "waiting_limit": clean(data.get("waiting_limit")),
               "requests": [view for view, _ in views]}
        if "checks" in data:
            out["checks"] = _check_views(data["checks"])
        reasons = [written for _, written in views if written is not None]
        if reasons:
            out["untrusted_text"] = {"reasons": reasons}
        return fit(out, ("requests", "untrusted_text.reasons"),
                   "新しいものから順に省きました", {"requests": len(views)})

    def market() -> dict:
        return _market_result(_supervise(reader, "/v1/supervise/market"))

    def config() -> dict:
        data = _supervise(reader, CONFIG_PATH)
        out: dict = {"fetched_at": _now()}
        written: dict = {}
        totals: dict = {}
        for key, value in data.items():
            if key in ("policies", "backlog") and isinstance(value, list):
                rows = clean(value, key, trusted=False)
                if key == "policies":
                    for row, raw in zip(rows, value):
                        if isinstance(raw, dict) and isinstance(raw.get("text"), str):
                            row["text"] = redactor.written_form(raw["text"])
                written[key] = rows
                totals[f"untrusted_text.{key}"] = data.get(f"{key}_total")
            elif key == "settings":
                out[key] = settings_view(value)
            elif not key.endswith("_total"):
                out[key] = clean(value, key)
        if written:
            out["untrusted_text"] = written
        if "news_sources" in out:
            totals["news_sources"] = data.get("news_sources_total")
        settings = out.get("settings")
        backends = settings.get("models") if isinstance(settings, dict) else None
        model_lists = {f"settings.models.{name}.models": len(row["models"])
                       for name, row in (backends or {}).items()
                       if isinstance(row, dict) and isinstance(row.get("models"), list)}
        out = fit(out, ("untrusted_text.backlog", "untrusted_text.policies", "news_sources",
                        *model_lists),
                  "全部は利用者の端末の `afx ctl` と `afx news list` で確かめてください", totals)
        for path, total in model_lists.items():
            shown = _container(out, path)
            if shown is not None and len(shown) < total:
                out["settings"]["models"][path.split(".")[2]]["truncated"] = True
        return out

    def guarded(func):
        def call(**arguments):
            try:
                return func(**arguments)
            except _Failed as exc:
                return _failure(exc)
            except Exception:  # noqa: BLE001 - 例外の文面 (path を含み得る) は返さない
                _log.warning("mcp tool failed", exc_info=True)
                return _failure(_Failed("request_failed"))
        return call

    def schema(**properties) -> dict:
        return {"type": "object", "properties": properties, "additionalProperties": False}

    registry = _Registry()
    registry.register_all([
        ToolDef("afx_health",
                "afx の稼働・データ・口座記録・直近の取引判断・今の障害・時間内の異常の集計・直近の決定。"
                "障害の settings_not_applied は設定 file が未反映、model_unavailable は選んだモデルが使えない、"
                "settings_fallback は設定 file で起動できず、最後に動いた設定で動いている。"
                "new_trades_stopped が true なら新しい取引を止め、建玉の保護だけを続けている",
                schema(hours={"type": "integer", "minimum": 1, "maximum": 168}), guarded(health)),
        ToolDef("afx_positions", "建玉と待機中の注文ごとの SL/TP、保護の進み具合、元の戦略と版の違い",
                schema(pair={"type": "string", "maxLength": 16}), guarded(positions)),
        ToolDef("afx_strategies", "配備中の戦略ごとの前方成績・週次評価・直近の再評価と、"
                "通貨ごとの最後に判定した時刻・判定できない理由 (live_evaluation)",
                schema(name={"type": "string", "maxLength": 64}), guarded(strategies)),
        ToolDef("afx_approvals",
                "引数なしは承認待ちの一覧、id を指定すると 1 件の材料 (読むだけ。決定はできない)",
                schema(id={"type": "integer", "minimum": 1, "maximum": 2 ** 63 - 1}),
                guarded(approvals)),
        ToolDef("afx_improve",
                "改善の監理の指示 (残りの回数・期限)、各回の結果・失敗の理由・申し送り。"
                "idle_limit と consecutive_idle で空振りの設定と連続回数を返す。"
                "試した内容と床までの距離、条件なしとの比較の版数を最新の指示について返す。床は目的の目標とは違う。"
                "history で過去の回を読み、一覧に無くても未試行とは限らない。"
                "目的に距離や合否を書かない。seq は afx_improve_run に添える",
                schema(history={"type": "boolean"}, before={"type": "integer", "minimum": 1, "maximum": 2 ** 63 - 1}), guarded(improve)),
        ToolDef(IMPROVE_RUN_TOOL,
                "改善の監理の開始 (start)・続き (continue)・中止 (cancel)。"
                "開始は利用者が範囲 (目的と期限。回数は任意) を決めたときだけ呼ぶ。"
                "backend (codex・claude・opencode) と model は、利用者が選んだときだけ両方渡す。"
                "省けば設定の値で走る。選んだ値は指示に固定され、設定と週次の改善は変わらない。"
                "目的は 1,000 字まで、期限は 7 日以内で offset 付きの ISO 8601、"
                "max_runs (指示の回数) と runs (今走らせる回数) は任意で 1〜1000。"
                "max_runs を省けば期限まで、runs を省けば指示の残りを全部走らせる。"
                "ただし 1 回の呼び出しで次の回を始めるのは 24 時間まで (走行中の回は最後まで走る)。"
                "期限がそれより先の指示は残るので、continue で続きを頼む。"
                "有効な指示は 1 件で、目的・期限・回数は後から変えられない。"
                "連続 2 回の失敗や枠切れで指示は終わる。idle_limit は任意で 1〜1000。"
                "指定すると空振りがその回数続けば終わり、省けば空振りでは止めない。"
                "seq は直前に見た値を添える。結果が不明なら送り直さず afx_improve で確かめる",
                _IMPROVE_RUN_SCHEMA, improve_run),
        ToolDef("afx_market",
                "相場の見取り図の最新: 主な通貨の強弱の順、銘柄ごとの日足・4 時間足・1 時間足の流れ、"
                "取引の多い価格帯 (近似。建玉ではない)。今の状態の説明で、予測ではなく未採点。"
                "state が「古い」なら強弱は出ない",
                schema(), guarded(market)),
        ToolDef("afx_config",
                "取引方針・ニュース源 (URL は出ない。freshness は最後に取得できた時点で更新が止まって"
                "いるか、newest_at は最新の記事の時刻)・改善の課題の今の内容と、settings (file が反映済みか、"
                "変えてよい項目の稼働中の値、backend ごとのモデル一覧)。依頼の対象を選ぶために読む",
                schema(), guarded(config)),
        ToolDef(REQUEST_TOOL,
                "利用者の確認を待つ依頼の一覧 (list)・作成 (create)・取下げ (withdraw) と、"
                "確認なしの作業 (backlog_add・backlog_reject は合わせて 24 時間に 20 件、"
                "reevaluate は 3 件)。create の kind と引数: 新しいニュース源の追加は "
                "news_source_add (name, url, fetcher。fetcher は feed か web で既定は feed。"
                "afx が 1 回取得して確かめてから作る。鍵を含む URL は受けない)、"
                "登録済みの源の切替は news_source_set (source_id, enabled)、ほかに "
                "strategy_stop (name)・policy_add (text)・policy_remove (policy_id)・"
                "policy_replace (policy_id, text は直した後の全文)。"
                "設定の反映は settings_apply (changes は項目と値の object。省略か null で、"
                "直接編集した file をそのまま反映する)。changes で変えられる項目は "
                + "・".join(sorted(MCP_FIELDS))
                + "。risk と pairs は file を直接直してから changes なしで頼む。"
                "どれにも reason が要る。依頼を作っても何も変わらず、決めるのは利用者 "
                "(afx_confirm。ニュース源の追加と設定の反映のほかは Discord でも)。"
                "作れたら続けて afx_confirm を呼ぶ。結果が不明なら送り直さず list で確かめる "
                "(取得の確認は checks)",
                _REQUEST_SCHEMA, request),
        # 呼出しは serve が受ける (答えを待つ間、共通の処理の lock を持たないため)
        ToolDef(CONFIRM_TOOL,
                "承認待ち 1 件 (id は数) か待ちの依頼 1 件 (id は r12 の形) を確認画面に出し、"
                "利用者が選んだ承認か却下を送る。"
                "依頼は、利用者に頼まれて作った直後に呼ぶ。plugin の承認は、利用者が決めると"
                "言ったときだけ呼ぶ。答えを渡す引数は無い",
                _CONFIRM_SCHEMA, lambda **_arguments: None),
    ])
    return registry


# ------------------------------------------------------------ JSON-RPC

def _error(rpc_id: object, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


class _Client:
    """``initialize`` で相手が名乗った内容。"""

    elicits = False
    wide = False
    one_step = False

    def read(self, params: dict) -> None:
        capabilities = params.get("capabilities")
        elicitation = capabilities.get("elicitation") if isinstance(capabilities, dict) else None
        # 旧い版は空の object、新しい版は対応する方式を列挙する
        self.elicits = isinstance(elicitation, dict) and (
            not elicitation or "form" in elicitation)
        info = params.get("clientInfo")
        name = info.get("name") if isinstance(info, dict) else None
        self.wide = isinstance(name, str) and name in mcp_confirm.WIDE_CLIENTS
        version = info.get("version") if isinstance(info, dict) else None
        self.one_step = (isinstance(name, str) and isinstance(version, str)
                         and version in mcp_confirm.ONE_STEP_CLIENTS.get(name, ()))


@dataclass(frozen=True)
class _ConfirmCall:
    rpc_id: object
    arguments: object


def _tool_result(rpc_id: object, payload: dict) -> dict:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return {"jsonrpc": "2.0", "id": rpc_id,
            "result": {"content": [{"type": "text", "text": text}]}}


def handle(line: bytes, dispatcher: McpShimDispatcher, client: _Client | None = None, *,
           busy: bool = False) -> dict | _ConfirmCall | None:
    """要求 1 行の応答。通知と、こちらへの応答には None。``busy`` は確認の途中。"""
    try:
        request = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return _error(None, -32700, "parse error")
    if not isinstance(request, dict):
        return _error(None, -32600, "invalid request")
    rpc_id = request.get("id")
    method = request.get("method")
    if method is None and ("result" in request or "error" in request):
        return None
    if request.get("jsonrpc") != "2.0":
        return _error(None, -32600, "invalid request")
    if isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int, type(None))) or (
            len(str(rpc_id)) > _MAX_ID_CHARS):
        return _error(None, -32600, "invalid request")
    if not isinstance(method, str):
        return _error(rpc_id, -32600, "invalid request")
    if "id" not in request:
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    params = request.get("params")
    if params is not None and not isinstance(params, dict):
        return _error(rpc_id, -32602, "invalid params")
    if method == "initialize":
        requested = (params or {}).get("protocolVersion")
        if isinstance(requested, str) and requested not in _SUPPORTED_PROTOCOL_VERSIONS:
            # 知らない版には、こちらが対応する最新の版を返して相手に選ばせる
            request = {**request, "params": {**params,
                                             "protocolVersion": _SUPPORTED_PROTOCOL_VERSIONS[-1]}}
    if method == "tools/call":
        if busy:
            return _tool_result(rpc_id, {"sent": False, "message": CONFIRM_BUSY})
        if (params or {}).get("name") == CONFIRM_TOOL:
            return _ConfirmCall(rpc_id, params.get("arguments") or {})
    answers: list[dict] = []
    try:
        dispatcher.respond(request, answers.append)
    except Exception:  # noqa: BLE001 - 1 件の失敗で server を落とさない
        _log.warning("mcp request failed", exc_info=True)
        return _error(rpc_id, -32603, "internal error")
    if method == "tools/list" and "result" in answers[0]:
        for tool in answers[0]["result"]["tools"]:
            tool["annotations"] = {"readOnlyHint": tool["name"] not in _WRITE_TOOLS}
    if method == "initialize" and client is not None and "result" in answers[0]:
        client.read(params or {})
    return answers[0]


class _Lines:
    """1 つの受信バッファで読む行の列。待ち時間は行の途中でも守る。"""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        try:
            self._fd: int | None = stream.fileno()
        except (AttributeError, OSError, ValueError):
            self._fd = None
        self._buffer = bytearray()
        self._discarding = self._eof = False

    @property
    def pending(self) -> bool:
        """行になっていない受信の残りがあるか。"""
        return bool(self._buffer) or self._discarding

    def next(self, timeout: float | None) -> tuple[str, bytes]:
        """("line"・"too_large"・"eof"・"timeout", 行)。``timeout`` が 0 なら今読める分だけ。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            end = self._buffer.find(b"\n")
            if end >= 0:
                line = bytes(self._buffer[:end + 1])
                del self._buffer[:end + 1]
                return self._complete(line, len(line) > MAX_REQUEST_BYTES + 1)
            if len(self._buffer) > MAX_REQUEST_BYTES:
                self._discarding = True
                self._buffer.clear()
            if self._eof:
                if self._buffer or self._discarding:
                    line = bytes(self._buffer)
                    self._buffer.clear()
                    return self._complete(line, False)
                return "eof", b""
            if not self._fill(deadline):
                return "timeout", b""

    def _complete(self, line: bytes, too_large: bool) -> tuple[str, bytes]:
        if self._discarding or too_large:
            self._discarding = False
            return "too_large", b""
        return "line", line

    def _fill(self, deadline: float | None) -> bool:
        if self._fd is None:
            chunk = self._stream.read(65536)
        else:
            if deadline is not None:
                # select は fd が大きいと使えないので poll で待つ
                poller = select.poll()
                poller.register(self._fd, select.POLLIN)
                if not poller.poll(max(0.0, deadline - time.monotonic()) * 1000):
                    return False
            chunk = os.read(self._fd, 65536)
        if chunk:
            self._buffer += chunk
        else:
            self._eof = True
        return True


class _Session:
    def __init__(self, root: Path, stdin: BinaryIO, stdout: TextIO) -> None:
        self._reader = Reader(root)
        registry = build_registry(self._reader)
        self._dispatcher = McpShimDispatcher(registry=registry, allowed=registry.names())
        self._lines = _Lines(stdin)
        self._stdout = stdout
        self._client = _Client()
        self._calling: object = None
        self._cancelled = self._closed = False

    def run(self) -> None:
        while True:
            state, line = self._lines.next(None)
            if state == "eof":
                return
            response = self._answer(state, line, busy=False)
            if isinstance(response, _ConfirmCall):
                response = self._confirm(response)
            self._write(response)

    def _answer(self, state: str, line: bytes, *, busy: bool):
        if state == "too_large":
            return _error(None, -32600, "request too large")
        if not line.strip():
            return None
        return handle(line, self._dispatcher, self._client, busy=busy)

    def _write(self, message: dict | None) -> None:
        if message is None:
            return
        text = json.dumps(message, ensure_ascii=False)
        if len(text.encode("utf-8", "replace")) > MAX_RESPONSE_BYTES:
            text = json.dumps(_error(message.get("id"), -32603, "response too large"))
        # 孤立した surrogate は書けないので置き換える
        self._stdout.write(text.encode("utf-8", "replace").decode("utf-8") + "\n")
        self._stdout.flush()

    # ---- 確認の途中

    def _confirm(self, call: _ConfirmCall) -> dict:
        try:
            jsonschema.validate(call.arguments, _CONFIRM_SCHEMA)
        except jsonschema.ValidationError:
            return _tool_result(call.rpc_id, {"error": "invalid arguments"})
        given = call.arguments["id"]
        self._calling, self._cancelled = call.rpc_id, False
        try:
            if isinstance(given, str):
                number = int(given[1:])
                result = mcp_requests.confirm(
                    number, read=lambda: self._reader.get(f"{REQUESTS_PATH}/{number}"),
                    decide=self._reader.decide_request, channel=self)
            else:
                approval_id = int(given)
                result = mcp_confirm.confirm(
                    approval_id,
                    read=lambda: self._reader.get(f"/v1/approvals/{approval_id}"),
                    decide=self._reader.decide, channel=self)
        except _Failed as exc:
            result = {**_failure(exc), "sent": False, "note": mcp_confirm.NOT_SENT}
        except BrokenPipeError:
            raise
        except Exception:  # noqa: BLE001 - 送信の後の失敗は confirm の中で受ける
            _log.warning("mcp confirm failed", exc_info=True)
            result = {**_failure(_Failed("request_failed")), "sent": False,
                      "note": mcp_confirm.NOT_SENT}
        return _tool_result(call.rpc_id, {"fetched_at": _now(), **result})

    @property
    def elicits(self) -> bool:
        return self._client.elicits

    @property
    def wide(self) -> bool:
        return self._client.wide

    @property
    def one_step(self) -> bool:
        return self._client.one_step

    def ask(self, message: str, schema: dict, deadline: float) -> tuple[str, object]:
        """質問を 1 つ出して答えを待つ。("answer"・"cancelled"・"eof"・"timeout", result)。"""
        question_id = "afx-confirm-" + secrets.token_hex(8)
        self._write({"jsonrpc": "2.0", "id": question_id, "method": "elicitation/create",
                     "params": {"message": message, "requestedSchema": schema}})
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._withdraw(question_id, "timeout")
            state, line = self._lines.next(remaining)
            reply = self._during(state, line, question_id)
            if self._cancelled:
                return self._withdraw(question_id, "cancelled")
            if self._closed:
                return "eof", None
            if reply is not None:
                if time.monotonic() >= deadline:
                    return self._withdraw(question_id, "timeout")
                # 外枠が壊れた応答は、答えとして読まない
                if reply.get("jsonrpc") != "2.0" or ("result" in reply and "error" in reply):
                    return "answer", None
                return "answer", reply.get("result")

    def _withdraw(self, question_id: str, state: str) -> tuple[str, None]:
        """待つのをやめた質問を知らせて、ハーネスの画面を閉じられるようにする。"""
        reason = "時間切れです" if state == "timeout" else "呼出しが取り消されました"
        try:
            self._write({"jsonrpc": "2.0", "method": "notifications/cancelled",
                         "params": {"requestId": question_id, "reason": reason}})
        except (OSError, ValueError):
            _log.warning("mcp confirm: the question could not be withdrawn")
        return state, None

    def interrupted(self) -> bool:
        """届いている行を読み、取消しか切断があったか、読み切れない入力が残るかを返す。"""
        for _ in range(1000):
            state, line = self._lines.next(0)
            if state == "timeout":
                return self._cancelled or self._closed or self._lines.pending
            self._during(state, line, None)
            if self._closed:
                break
        return True

    def _during(self, state: str, line: bytes, question_id: str | None) -> dict | None:
        """確認の途中に届いた 1 件を処理する。出した質問への応答だけを返す。"""
        if state == "eof":
            self._closed = True
            return None
        if state == "timeout":
            return None
        try:
            message = json.loads(line.decode("utf-8")) if state == "line" else None
        except (ValueError, RecursionError):
            message = None
        if isinstance(message, dict):
            method = message.get("method")
            if method is None and ("result" in message or "error" in message):
                return message if (question_id is not None
                                   and message.get("id") == question_id) else None
            if method == "notifications/cancelled" and "id" not in message:
                params = message.get("params")
                target = params.get("requestId") if isinstance(params, dict) else None
                # 1 と "1" と true は別の番号
                if type(target) is type(self._calling) and target == self._calling:
                    self._cancelled = True
                return None
        self._write(self._answer(state, line, busy=True))
        return None


def serve(root: Path, stdin: BinaryIO, stdout: TextIO) -> None:
    _Session(root, stdin, stdout).run()


def main(root: Path) -> int:
    out = sys.stdout
    # 道具の実行中の print が JSON-RPC に混ざらないようにする
    sys.stdout = sys.stderr

    def stop(_signum, _frame):
        raise SystemExit(0)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        serve(root, sys.stdin.buffer, out)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)
        sys.stdout = out
    return 0
