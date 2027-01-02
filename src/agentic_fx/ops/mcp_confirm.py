"""``afx_confirm``: 確認画面に出す質問と、答えに応じた決定の送信。

質問の文は承認の詳細だけから afx が作り、ハーネスや LLM の文は混ぜない。
確認画面との通信は呼び出し元が ``channel`` で渡す。
"""
from __future__ import annotations

import functools
import io
import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from agentic_fx.cli_surface import _display_width
from agentic_fx.commands import Commands
from agentic_fx.loops import approval_facts
from agentic_fx.loops.approval_facts import display_text
from agentic_fx.plugin import base_identity, history_reasons, loader

from agentic_fx import metric_words, overlap_view
from agentic_fx.backtest.metrics import FREQUENCY_DISPLAY_KEYS
from . import (approval_warnings, base_view, change_limits, client, excess_view, past_verdict_view,
               redactor, reevaluation_view)

_log = logging.getLogger(__name__)

# 最初の質問から数える期限
CONFIRM_TIMEOUT_SEC = 600.0
# 1 画面の上限。全部が見えると分かっているハーネスだけ文字数で広く取る
NARROW_COLUMNS = 220
# 欄の無い画面を使ってよいハーネスの名乗りと版。Decline が選ばれた状態で開き、文が切れない
# ことを harness/check_confirm_screen.py で確かめた版だけを足す
ONE_STEP_CLIENTS = {"claude-code": frozenset({"2.1.358"})}
EMPTY_SCHEMA = {"type": "object", "properties": {}}
WIDE_CLIENTS = frozenset({"codex-mcp-client", "opencode"})
WIDE_CHARS = 1200
# 成績と比較で 8 画面、上乗せの行と警告で 4 画面
MAX_MATERIAL_SCREENS = 12
# 材料の画面にも必須の選択肢を持たせる (欄の無い質問を画面に出さず accept するハーネスがある)
STOP, NEXT = "やめる", "続ける"
_MATERIAL_SCHEMA = {"type": "object", "required": ["next"], "properties": {
    "next": {"type": "string", "title": "材料", "enum": [STOP, NEXT]}}}

HOLD, REJECT, APPROVE = "まだ決めない", "却下する", "承認して配備する"
NOT_SENT = "この呼出しからは決定を送っていません"
UNKNOWN_RESULT = "結果不明です。`afx_approvals` で確かめてください"
NO_SCREEN = ("このハーネスは確認画面に対応していません。Discord か端末 (`afx ctl`) で"
             "決めるよう利用者に伝えてください。" + NOT_SENT)
UPDATE_NEEDED = "afx の更新と再起動が要ります"
INTERRUPTED = "呼出しの取消しか切断があったか、届いた入力を読み切れませんでした"
MATERIALS_CHANGED = ("承認の直前の再判定で新しい重複が見つかったため、配備せず待ちに戻しました。"
                     "もう一度呼ぶと、内容を見直して決められます")

OLD_DAEMON = "daemon が承認の材料を返しません (" + UPDATE_NEEDED + ")"
BAD_WARNINGS = "警告を読めません"
BAD_REJUDGE = "再判定の結果を読めません"
BAD_CHANGE = "変更内容を読めません"
OMITTED_CHANGE = "設定の差に省略があります"
BAD_BASE = "土台を読めません"
STALE_BASE = "土台が配備中の版と合わず、このままでは配備できません"
STALE_EVIDENCE = "評価の証跡が古く、このままでは配備できません"
BAD_METRICS = "成績を読めません"
BAD_EXCESS = "上乗せを読めません"
BAD_REEVALUATION = "再評価の比較を読めません"
SHORTENED = "表示で縮めた項目があります"
_REEVALUATION_HEAD = "再評価の依頼です。"
FREQUENCY_OMITTED = "取引の頻度は画面の上限のため省略"
TOO_LONG = f"材料が {MAX_MATERIAL_SCREENS} 画面を超えます"
# 中身は全部見えていて、配備できないだけの理由。ほかの理由は、読めないか省いたもの
_NOT_DEPLOYABLE = frozenset({STALE_BASE, STALE_EVIDENCE})

_KIND_WORDS = {"duplicate": "完全な重複", "monotone": "単調変換", "unjudged": "判定できない"}
_BASE_STATES = frozenset({
    base_identity.STATE_MATCH, base_identity.STATE_MISMATCH, base_identity.STATE_NONE_BUT_LIVE,
    base_identity.STATE_UNREADABLE, base_identity.STATE_LEGACY, base_identity.STATE_UNCHECKED})
_REFRESH_REASONS = frozenset({history_reasons.EVIDENCE_REFRESH_REQUIRED,
                              history_reasons.REPLAY_RULES_REFRESH_REQUIRED})
_HEX64 = re.compile(r"[0-9a-f]{64}")
# 改行として扱われうる文字は空白にする
_BREAKS = str.maketrans({ch: " " for ch in "\n\r\t\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"})
_SLASHES = redactor.SLASHES
_INVISIBLE = redactor.INVISIBLE
_FILLERS = redactor.FILLERS
# 絵文字か文字かの見た目だけを選ぶ印
_EMOJI_STYLE = frozenset("\ufe0e\ufe0f")
# 数字がそのまま同じ数字になる変換と、大きさや位置で意味を持つ数字の変換
_SAME_DIGITS = frozenset({"<wide>", "<narrow>", "<font>"})
_SMALL_DIGITS = frozenset({"<super>", "<sub>", "<fraction>"})
_SEPARATOR = " ／ "
_PREFIX_ROOM = len("999/999 ")
_CLAIM_HEAD = "agent の申告 (未検証)"
_CLAIM_CAPS = (1000, 500, 200, 80, 0)


# ------------------------------------------------------------ text

def _safe(value: str, redact: Callable[[str], str] = redactor.redact_identifier) -> str:
    """1 項目の中身。見えない文字は伏せ字の検出の前に除く (後で除くと秘密が繋がる)。"""
    text = unicodedata.normalize("NFC", value.translate(_BREAKS))
    text = "".join(ch for ch in text
                   if ch not in _FILLERS and unicodedata.category(ch) not in _INVISIBLE)
    return " ".join(redact(text).translate(_SLASHES).split())


def _spells_digit(ch: str) -> bool:
    return any("0" <= part <= "9" for part in unicodedata.normalize("NFKC", ch))


def misreads(value: str) -> bool:
    """表示すると文字が消えるか、数が別の数に読めるか (1½ は 11/2、10² は 102 になる)。

    句点や全角の英数のように、字の形だけが変わるものは含めない。"""
    # 見た目の印は表示で消え、両側の字が隣り合う
    text = "".join(ch for ch in unicodedata.normalize("NFC", value) if ch not in _EMOJI_STYLE)
    for at, ch in enumerate(text):
        if ch in _FILLERS or unicodedata.category(ch) in _INVISIBLE:
            return True
        form = unicodedata.decomposition(ch).partition(" ")[0]
        if not form.startswith("<") or form in _SAME_DIGITS or not _spells_digit(ch):
            continue
        if form in _SMALL_DIGITS or any(map(_spells_digit, text[max(at - 1, 0):at]
                                            + text[at + 1:at + 2])):
            return True
    return False


def _oversize(value: str) -> bool:
    """伏せ字の部品が全文を伏せる長さ。"""
    return len(value.encode("utf-8", "replace")) > change_limits.MAX_REDACT_VALUE_BYTES


# ------------------------------------------------------------ materials

class _Material:
    def __init__(self) -> None:
        self.items: list[tuple[str, bool]] = []  # (本文, 申告か)
        self.blockers: list[str] = []
        # 参考の行。画面の上限に収まる分だけを出し、承認の可否は変えない
        self.optional: list[str] = []
        self.evaluation: list[str] = []   # 評価の番号の行。必ず出す
        self.unshown = 0                  # 長すぎて出さない参考の行の数

    def reference(self, shown: int) -> list[str]:
        """参考の行。`shown` 行だけ出し、残りがあれば省いた数を添える。"""
        left = len(self.optional) - shown + self.unshown
        note = [overlap_view.omitted_line(left)] if left else []
        return self.evaluation + self.optional[:shown] + note

    def add(self, line: str, redact=redactor.redact_identifier) -> None:
        if _oversize(line):
            self.block(SHORTENED)
        self.items.append((_safe(line, redact), False))

    def block(self, reason: str) -> None:
        if reason not in self.blockers:
            self.blockers.append(reason)


def _warnings(material: _Material, detail: dict) -> None:
    before = len(material.items)
    if "warnings" not in detail:
        material.block(OLD_DAEMON)
    else:
        view = detail["warnings"]
        if not isinstance(view, list):
            material.block(BAD_WARNINGS)
        # 専用の欄でも出す相手の行は、検査だけして描かない
        dedicated = _finding_texts(detail)
        drawn = []
        for item in view if isinstance(view, list) else []:
            text = item.get("text") if isinstance(item, dict) else None
            if (not isinstance(text, str) or not text
                    or item.get("code") == approval_warnings.UNREADABLE):
                material.block(BAD_WARNINGS)
            elif (text.endswith(approval_facts.TRUNCATION_SUFFIX)
                  or len(display_text(text, 1 << 20)) > approval_warnings.DETAIL_LIMIT + 100):
                material.block(SHORTENED)
            if not (isinstance(item, dict) and item.get("code") == approval_warnings.REJUDGE_FINDING
                    and isinstance(text, str) and text in dedicated):
                drawn.append(item)
        for line in approval_warnings.lines(drawn if isinstance(view, list) else view):
            material.add(line)
    _rejudge(material, detail)
    _gate(material, detail)
    for line in base_view.lines(detail.get("base_check")):
        material.add(line)
    base = detail.get("base_check")
    state = base.get("state") if isinstance(base, dict) else None
    if state not in _BASE_STATES:
        material.block(BAD_BASE)
    elif state in base_view.WARNING_STATES:
        material.block(STALE_BASE)
    reason = detail.get("reason")
    if isinstance(reason, str) and reason:
        known = history_reasons.text_for(reason)
        if known is None:
            material.add("履歴の理由: " + reason, redactor.redact_strict)
        else:
            material.add("履歴の理由: " + known)
        if reason in _REFRESH_REASONS:
            material.block(STALE_EVIDENCE)
    if len(material.items) == before and not material.blockers:
        material.add("警告: なし")


def _finding(found: object) -> tuple[str | None, str] | None:
    """再判定の 1 件の (相手の名前, 種類)。形が違えば None。名前が None は候補の側。"""
    if not isinstance(found, dict) or "name" not in found:
        return None
    name, kind = found["name"], found.get("kind")
    named = isinstance(name, str) and bool(
        approval_facts.GATE_NAME_PATTERN.match(name)
        or approval_facts.GATE_PENDING_PATTERN.match(name))
    if not (isinstance(kind, str) and kind in _KIND_WORDS
            and (named or name is None and kind == "unjudged")):
        return None
    return name, kind


def _finding_texts(detail: dict) -> set[str]:
    findings = detail.get("rejudge_findings")
    if not isinstance(findings, list):
        return set()
    return {approval_facts.rejudge_line({"name": found[0], "kind": found[1]})
            for found in map(_finding, findings) if found is not None}


def _rejudge(material: _Material, detail: dict) -> None:
    if "rejudge_findings" not in detail:
        material.block(OLD_DAEMON)
        return
    findings = detail["rejudge_findings"]
    if not isinstance(findings, list):
        material.block(BAD_REJUDGE)
        material.add("警告: " + BAD_REJUDGE)
        return
    for found in map(_finding, findings):
        if found is None:
            material.block(BAD_REJUDGE)
            material.add("警告: " + BAD_REJUDGE)
            continue
        name, kind = found
        target = "候補の出力" if name is None else f"相手 {name}"
        material.add(f"警告: 承認前の再判定 {target}: {_KIND_WORDS[kind]}")


def _gate(material: _Material, detail: dict) -> None:
    """`warnings` に無い重複・照合の行。"""
    if detail.get("gate_unreadable"):
        material.block(BAD_WARNINGS)
    omitted = detail.get("quality_matches_omitted")
    if omitted:
        material.block(SHORTENED)
    lines = detail.get("gate_lines", [])
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        material.block(BAD_WARNINGS)
        return
    shown = {item.get("text") for item in detail.get("warnings") or []
             if isinstance(item, dict) and isinstance(item.get("text"), str)} if isinstance(
                 detail.get("warnings"), list) else set()
    for line in lines:
        if line not in shown:
            material.add(line)


def _is_diff_row(item: dict) -> bool:
    """設定の差の 1 行。無い側の値は null で、両側とも無い行は作られない。"""
    if not {"key", "old", "new"} <= item.keys():
        return False
    values = (item["old"], item["new"])
    return (isinstance(item["key"], str) and bool(item["key"])
            and all(v is None or isinstance(v, str) for v in values)
            and values != (None, None))


def _change(material: _Material, change: object, tz: str) -> None:
    if not isinstance(change, dict) or not client._change_is_well_formed(change):
        material.block(BAD_CHANGE)
        material.add("設定の差: " + BAD_CHANGE)
        return
    cls = change.get("classification")
    if "reason" not in change or change["reason"] is not None or cls not in (
            change_limits.CLASS_NEW, change_limits.CLASS_UPDATED, change_limits.CLASS_SAME):
        material.block(BAD_CHANGE)
    params = change.get("params")
    items = params.get("items") if isinstance(params, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        material.block(BAD_CHANGE)
        items = []
    else:
        if (any(type(params.get(key)) is not int or params[key] != 0
                for key in ("omitted", "invalid_keys", "flatten_omitted"))
                or "reason" not in params or params["reason"] is not None
                or len(items) > change_limits.PARAMS_DIFF_MAX):
            material.block(OMITTED_CHANGE)
        if not all(map(_is_diff_row, items)):
            material.block(BAD_CHANGE)
        for item in items:
            for value in (item.get("key"), item.get("old"), item.get("new")):
                if isinstance(value, str) and (
                        _oversize(value) or len(display_text(redactor.redact_value(value), 1 << 20))
                        > change_limits.PARAM_VALUE_CHARS):
                    material.block(SHORTENED)
    # 見出し・対象・計算時刻の 3 行は使わない (計算時刻は読み直すたびに変わる)
    lines = [line.strip() for line in client.format_change_lines(change, tz)[3:]
             if line != "params の差分:"]
    if cls == change_limits.CLASS_NEW:
        material.add("設定の差: 前版なし")
    elif not lines:
        material.add("設定の差: なし")
    for line in lines:
        material.add("設定 " + line)


def _is_metrics_row(row: object) -> bool:
    """画面に出す指標が全部ある行。null になるのは、取引 0 件の pf と avg_r、損失が無いときの pf。"""
    return (isinstance(row, dict) and {"pf", "avg_r"} <= row.keys()
            and type(row.get("trades")) is int and row["trades"] >= 0
            and (row["trades"] == 0 or row["avg_r"] is not None)
            and row.get("max_drawdown") is not None)


def _metrics_readable(value: object) -> bool:
    if not isinstance(value, dict) or not value:
        return False
    rows = [value] if Commands._is_single_metrics(value) else list(value.values())
    return all(map(_is_metrics_row, rows)) and not any(
        approval_facts.INVALID_FORMAT_TEXT in line
        for line in Commands._metrics_lines("", value))


def _covers_every_row(rows: list[dict], results: tuple[object, ...]) -> bool:
    """今回の成績に出る pair と区間の組が全部、重複なく比較の行にあるか。"""
    scopes = reevaluation_view.SCOPES
    keys = [(row.get("pair"), row.get("scope")) for row in rows]
    if not all(isinstance(pair, str) and isinstance(scope, str) and scope in scopes
               for pair, scope in keys):
        return False
    # 1 pair だけの平らな成績は pair の名前を持たないので、行の側の 1 pair を対象にする
    pairs = {pair for value in results
             if isinstance(value, dict) and value and not Commands._is_single_metrics(value)
             for pair in value}
    if not pairs:
        pairs = {pair for pair, _scope in keys}
        if len(pairs) != 1:
            return False
    return (len(set(keys)) == len(keys)
            and {(pair, scope) for pair in pairs for scope in scopes} <= set(keys))


def _without_spread(value: object) -> object:
    if not isinstance(value, dict):
        return value
    return {key: _without_spread(item) for key, item in value.items()
            if not str(key).startswith("spread_")}


def _results(material: _Material, detail: dict, kind: object, tz: str) -> None:
    if kind in ("indicator", "signal"):
        material.add("成績: 対象外 (取引の成績はありません)")
        return
    reevaluation = detail.get("candidate_origin") == reevaluation_view.ORIGIN
    value = detail.get("in_sample")
    if not _metrics_readable(value):
        material.block(BAD_METRICS)
    # 再評価は比較の行に spread の代用の本数が出るので、ここでは繰り返さない
    timeframe = metric_words.timeframe_text(detail.get("eval_timeframe"),
                                            detail.get("base_interval"))
    if timeframe is not None:
        material.add("成績 " + timeframe)
    for line in Commands._metrics_lines(
            "in_sample", _without_spread(value) if reevaluation else value,
            detail.get("eval_timeframe")):
        material.add("成績 " + line)
    _excess(material, detail)
    _past_verdict(material, detail)
    _overlap(material, detail)
    if reevaluation:
        # 比較は holdout の数値も出す
        holdout = detail.get("holdout")
        if holdout and not _metrics_readable(holdout):
            material.block(BAD_METRICS)
        view = detail.get("reevaluation")
        rows = view.get("rows") if isinstance(view, dict) else None
        if not (isinstance(rows, list) and rows and all(isinstance(r, dict) for r in rows)
                and _covers_every_row(rows, (value, holdout))):
            material.block(BAD_REEVALUATION)
        warned = {text.removeprefix(_REEVALUATION_HEAD) for text, _ in material.items}
        for line in reevaluation_view.lines(view, lambda v: client._when(v, tz)):
            # 警告と冒頭で出した文は繰り返さない (画面が増えるほど選ぶ回数が増える)
            if warned.isdisjoint((_safe(line, redactor.redact_identifier),
                                  _safe("警告: " + line, redactor.redact_identifier))):
                material.add(line)


def _excess(material: _Material, detail: dict) -> None:
    lines = detail.get("excess_lines", [])
    if not (isinstance(lines, list) and all(isinstance(line, str) for line in lines)):
        material.block(BAD_EXCESS)
        return
    for line in lines:
        if line == excess_view.UNREADABLE_LINE:
            material.block(BAD_EXCESS)
        material.add(line)


def _past_verdict(material: _Material, detail: dict) -> None:
    """参考の記録なので、読めなくても承認は止めない。"""
    lines = detail.get("past_verdict_lines", [])
    if not (isinstance(lines, list) and all(isinstance(line, str) for line in lines)):
        lines = [past_verdict_view.UNREADABLE_LINE]
    for line in lines:
        material.add(line)


def _overlap(material: _Material, detail: dict) -> None:
    """参考の表示なので、読めなくても長くても承認は止めない。"""
    lines = detail.get("overlap_lines", [])
    if not (isinstance(lines, list) and all(isinstance(line, str) for line in lines)):
        lines = [overlap_view.UNREADABLE_LINE]
    if lines and lines[0].startswith("評価の番号") and not _oversize(lines[0]):
        material.evaluation = [_safe(lines[0], redactor.redact_identifier)]
        lines = lines[1:]
    material.optional += [_safe(line, redactor.redact_identifier)
                          for line in lines if not _oversize(line)]
    material.unshown = sum(1 for line in lines if _oversize(line))


def _claims(detail: dict) -> list[str]:
    """agent の書いた文の行。既存の整形が付ける見出しで選ぶ。"""
    lines = detail.get("facts_lines")
    return [line.strip() for line in lines
            if isinstance(line, str) and line.startswith(("  自己申告", "  引用"))
            ] if isinstance(lines, list) else []


def _without_frequency(value: object) -> object:
    """取引の頻度と時間足の材料を除いた写し。"""
    if isinstance(value, dict):
        return {key: _without_frequency(item) for key, item in value.items()
                if key not in (*FREQUENCY_DISPLAY_KEYS, "eval_timeframe")}
    return [_without_frequency(item) for item in value] if isinstance(value, list) else value


def _materials(approval_id: int, detail: dict, *,
               omitted: bool = False) -> tuple[_Material, str, str]:
    material = _Material()
    tz = client._tz_of(detail)
    change = detail.get("change")
    change = change if isinstance(change, dict) else {}
    name = change.get("name")
    if not (isinstance(name, str) and loader.is_canonical_plugin_name(name)):
        material.block(BAD_CHANGE)
        name = "-"
    else:
        name = redactor.redact_identifier(name)
    kind = change.get("kind")
    if kind not in change_limits.PLUGIN_KINDS:
        material.block(BAD_CHANGE)
        kind = None
    cls = change.get("classification")
    label = change_limits.CLASS_LABELS.get(cls) if isinstance(cls, str) else None
    material.items.append((f"承認依頼 #{approval_id} {kind or '種類不明'} {name} "
                           f"({label or '分類不明'})", False))
    if detail.get("candidate_origin") == reevaluation_view.ORIGIN:
        material.items.append((_REEVALUATION_HEAD + reevaluation_view.reject_warning(name), False))
    _warnings(material, detail)
    _change(material, detail.get("change"), tz)
    _results(material, detail, kind, tz)
    if omitted:
        material.add(FREQUENCY_OMITTED)
    expires = detail.get("expires_at")
    material.add("期限: " + (client._when(expires, tz) if isinstance(expires, str) else "なし"))
    return material, name, tz


# ------------------------------------------------------------ screens

def paginate(items: list[tuple[str, bool | str]], limit: int,
             measure: Callable[[str], int]) -> list[str]:
    """項目を画面に詰める。1 画面を超える項目だけを分け、続きには続きと分かる頭を付ける。

    2 つ目の値は agent の申告かどうか。文字列なら、それを続きの頭にする。"""
    budget = limit - _PREFIX_ROOM
    pages: list[str] = []
    current = ""
    for text, claim in items:
        if current and measure(current + _SEPARATOR + text) <= budget:
            current += _SEPARATOR + text
            continue
        if current:
            pages.append(current)
        head = claim if isinstance(claim, str) else (
            f"{_CLAIM_HEAD}の続き: " if claim else "(続き) ")
        while measure(text) > budget:
            cut, used = 0, 0
            while used + measure(text[cut]) <= budget:
                used += measure(text[cut])
                cut += 1
            pages.append(text[:cut])
            text = head + text[cut:]
        current = text
    if current:
        pages.append(current)
    return pages


def _claim_items(claims: list[str], cap: int | None) -> list[tuple[str, bool]]:
    out = []
    for line in claims:
        text = _safe(line, redactor.redact_strict)
        if cap is not None and len(text) > cap:
            text = text[:cap] + "…(省略)"
        out.append((f"{_CLAIM_HEAD} {text}", True))
    return out


@dataclass(frozen=True)
class Question:
    screens: tuple[str, ...]  # 最後の画面で決定を聞く
    choices: tuple[str, ...]
    name: str
    # 欄の無い画面 (Accept / Decline だけ) にするか。最後と途中で別に決める
    empty_final: bool = False
    empty_material: bool = False


class _Built(NamedTuple):
    question: Question
    blockers: tuple[str, ...]
    claim_cap: int | None   # agent の申告を縮めた長さ。None は全文
    optional_shown: int     # 参考の行を出せた数


def build_question(approval_id: int, detail: dict, *, wide: bool,
                   one_step: bool = False) -> Question:
    """取引の頻度と時間足は補助の表示。そのせいで承認・却下を選べなくなったり、ほかの材料が
    減ったりするときは、多く出す形から順に試して、追加分を先に落とす。"""
    build = functools.partial(_build, approval_id, wide=wide, one_step=one_step)
    plain = {key: _without_frequency(value) for key, value in detail.items()
             if key not in ("eval_timeframe", "base_interval")}
    base = build(plain)
    if plain == detail or TOO_LONG in base.blockers:
        return base.question
    # 全部 → 比較の行の頻度を外す → 全部外して省略の 1 行。どれも駄目なら追加なし
    rows_plain = {**detail, "reevaluation": plain.get("reevaluation")}
    for candidate, omitted in ((detail, False), (rows_plain, False), (plain, True)):
        built = build(candidate, omitted=omitted)
        if (built.blockers == base.blockers and built.claim_cap == base.claim_cap
                and built.optional_shown >= base.optional_shown):
            return built.question
    return base.question


def _build(approval_id: int, detail: dict, *, wide: bool, one_step: bool,
           omitted: bool = False) -> _Built:
    material, name, _tz = _materials(approval_id, detail, omitted=omitted)
    limit, measure = (WIDE_CHARS, len) if wide else (NARROW_COLUMNS, _display_width)
    claims = _claims(detail)
    full = f"全文: afx ctl approval show {approval_id}"

    # 再評価の却下は配備の停止になるので、読めない・省いたときは却下も出さない
    reevaluation = detail.get("candidate_origin") == reevaluation_view.ORIGIN

    def holds_only() -> bool:
        return reevaluation and any(b not in _NOT_DEPLOYABLE for b in material.blockers)

    def pages(cap: int | None, shown: int | None = None) -> list[str]:
        items = list(material.items)
        if shown is not None:
            items += [(line, False) for line in material.reference(shown)]
        if material.blockers:
            what = "承認と却下" if holds_only() else "承認"
            items.insert(1, (f"{what}は選べません: " + "、".join(material.blockers), False))
        return paginate(items + _claim_items(claims, cap) + [(full, False)], limit, measure)

    screens, used = pages(None), None
    if len(screens) > MAX_MATERIAL_SCREENS:
        for cap in _CLAIM_CAPS:
            shorter = pages(cap)
            if len(shorter) <= MAX_MATERIAL_SCREENS:
                screens, used = shorter, cap
                break
        else:
            material.block(TOO_LONG)
            screens = pages(None)
    # 承認の可否は上で決めた。参考の行は収まる分だけを足し、1 行も収まらなくても
    # 評価の番号と省いた数は出す
    for shown in range(len(material.optional), -1, -1):
        grown = pages(used, shown)
        if len(grown) <= MAX_MATERIAL_SCREENS or shown == 0:
            screens = grown
            break
    last = f"承認依頼 #{approval_id} {name} をどうしますか"
    if holds_only():
        last += " (承認と却下は選べません)"
        choices = (HOLD,)
    elif material.blockers:
        last += " (承認は選べません)"
        choices = (HOLD, REJECT)
    else:
        choices = (HOLD, REJECT, APPROVE)
    question = Question(numbered(with_decision(screens, last, limit, measure)), choices, name,
                        empty_material=one_step)
    return _Built(question, tuple(material.blockers), used, shown)


def with_decision(screens: list[str], question: str, limit: int,
                  measure: Callable[[str], int], *, alone: str = "どうしますか") -> list[str]:
    """最後の材料に問いが入れば同じ画面に置く。画面が 1 つだけなら、短い ``alone`` を使う。"""
    pages = list(screens)
    text = alone if len(pages) == 1 else question
    if pages and measure(pages[-1] + _SEPARATOR + text) <= limit - _PREFIX_ROOM:
        pages[-1] += _SEPARATOR + text
    else:
        pages.append(question)
    return pages


def numbered(screens: list[str]) -> tuple[str, ...]:
    return tuple(f"{n}/{len(screens)} {text}" for n, text in enumerate(screens, 1))


# ------------------------------------------------------------ decision

_DECIDE_PATH = re.compile(r"/v1/approvals/[0-9]+/(approve|reject)")


class _Decision(client.Runner):
    """`afx ctl` と同じ送信・待ち・結果の文を使う。POST できるのは承認と却下だけ。"""

    def approve(self, approval_id: int, digest: str, name: str) -> int:
        return self._decide("approve", approval_id, {"payload_sha256": digest}, name=name)

    def reject(self, approval_id: int, digest: str, name: str) -> int:
        return self._decide("reject", approval_id, {"payload_sha256": digest}, name=name)

    def __init__(self, api: client.ApiClient) -> None:
        self.out = io.StringIO()
        super().__init__(api, stdin=io.StringIO(), stdout=self.out, stderr=io.StringIO())
        self.reply: client.Reply | None = None
        self.job: dict | None = None

    def _post(self, path: str, body: dict | None = None, *, idempotent: bool = False):
        if _DECIDE_PATH.fullmatch(path) is None:
            raise ValueError("not a decision path")
        # 応答を失っても送り直さない
        self.reply = self.api.request("POST", path, body=body, idempotent=False)
        return self.reply

    def _poll(self, accepted: dict, kind: str) -> dict | None:
        self.job = super()._poll(accepted, kind)
        return self.job


def send_decision(api: client.ApiClient, kind: str, approval_id: int, digest: str,
                  name: str) -> tuple[bool | None, str]:
    """決定を送って結果を待つ。戻り値の 1 つ目は、受け付けられた (True)・
    受け付けられていない (False)・分からない (None)。"""
    if kind not in ("approve", "reject"):
        raise ValueError("not a decision")
    runner = None
    try:
        runner = _Decision(api)
        send = runner.approve if kind == "approve" else runner.reject
        rc = send(approval_id, digest, name)
    except client.ClientError as exc:
        return _failed(runner, exc)
    except Exception:  # noqa: BLE001 - 送った後かもしれないので「送っていない」と言わない
        _log.warning("decision failed", exc_info=True)
        return None, UNKNOWN_RESULT
    if rc != client.RC_OK:  # 待ちの期限切れ
        return None, UNKNOWN_RESULT
    lines = [line for line in runner.out.getvalue().splitlines()
             if not line.endswith("を受理しました")]
    return True, "\n".join(lines)


def _failed(runner: _Decision | None, exc: client.ClientError) -> tuple[bool | None, str]:
    reply = None if runner is None else runner.reply
    if runner is not None and runner.job is not None:
        if runner.job.get("result_code") == "internal":
            return None, UNKNOWN_RESULT
        result = runner.job.get("result")
        if isinstance(result, dict) and result.get("reason") == "materials_changed":
            return True, MATERIALS_CHANGED
        return True, exc.message
    if reply is not None:
        if reply.data is None and reply.code != "outcome_unknown":
            return False, exc.message
        return None, UNKNOWN_RESULT
    # POST の応答が無い。403 と接続の失敗は受け付けられていない
    if exc.message == client.MESSAGES["forbidden"]:
        return False, "この鍵には決定の権限がありません。" + UPDATE_NEEDED
    if exc.rc == client.RC_UNREACHABLE and exc.message != client.MESSAGES["lost"]:
        return False, "daemon に送れませんでした"
    return None, UNKNOWN_RESULT



# ------------------------------------------------------------ flow

def ask_screens(question: Question, channel) -> tuple[str | None, str | None]:
    """材料の画面を順に出し、最後に決定を聞く。戻りは (選ばれた決定, 送らない理由)。"""
    deadline = time.monotonic() + CONFIRM_TIMEOUT_SEC
    for index, message in enumerate(question.screens):
        final = index == len(question.screens) - 1
        empty = question.empty_final if final else question.empty_material
        schema = EMPTY_SCHEMA if empty else _MATERIAL_SCHEMA
        if final and not empty:
            schema = {"type": "object", "required": ["decision"], "properties": {
                "decision": {"type": "string", "title": "決定", "enum": list(question.choices)}}}
        state, answer = channel.ask(message, schema, deadline)
        if state != "answer":
            return None, {"timeout": "時間切れです", "cancelled": "呼出しが取り消されました",
                          "eof": "接続が切れました"}[state]
        if not isinstance(answer, dict) or answer.get("action") != "accept":
            return None, "確認画面が取り消されたか、辞退されました"
        content = answer.get("content")
        if empty:
            if "content" in answer and (not isinstance(content, dict) or content):
                return None, "確認画面の答えの形が違います"
            if final:
                return question.choices[-1], None
            continue
        if not final and not (isinstance(content, dict) and content.get("next") == NEXT):
            return None, f"材料の画面で「{NEXT}」が選ばれませんでした"
    content = answer.get("content")
    decision = content.get("decision") if isinstance(content, dict) else None
    if decision not in question.choices or decision == HOLD:
        return None, "承認も却下も選ばれていません"
    return decision, None


def confirm(approval_id: int, *, read: Callable[[], dict],
            decide: Callable[[str, int, str, str], tuple[bool | None, str]], channel) -> dict:
    """``read`` は承認の詳細を読み、``decide`` は ``send_decision`` の形で決定を送る。
    ``channel`` は確認画面との通信。戻り値の ``sent`` は ``decide`` の 1 つ目と同じ 3 値。"""
    def out(message: str, sent: bool | None = False, **extra) -> dict:
        return {"id": approval_id, "sent": sent, "message": message, **extra}

    def not_sent(why: str, **extra) -> dict:
        return out(f"{why}。{NOT_SENT}", **extra)

    detail = read()
    status = detail.get("status")
    if status != "pending":
        return not_sent("この依頼は待ちではありません (決定済みなど)",
                        status=display_text(status))
    if detail.get("kind") != "plugin":
        return not_sent("plugin の承認ではありません", status=status)
    if not channel.elicits:
        return out(NO_SCREEN, status=status)
    digest = detail.get("payload_sha256")
    if not (isinstance(digest, str) and _HEX64.fullmatch(digest)):
        return not_sent(OLD_DAEMON)
    question = build_question(approval_id, detail, wide=channel.wide, one_step=channel.one_step)
    if channel.interrupted():
        return not_sent(INTERRUPTED)

    decision, why = ask_screens(question, channel)
    if why is not None:
        return not_sent(why)

    again = read()
    if again.get("status") != "pending":
        return not_sent("先に決定済みになりました", status=display_text(again.get("status")))
    if (again.get("payload_sha256") != digest
            or build_question(approval_id, again, wide=channel.wide,
                              one_step=channel.one_step) != question):
        return not_sent("見せた後に内容が変わりました")
    if channel.interrupted():
        return not_sent(INTERRUPTED)

    kind = "approve" if decision == APPROVE else "reject"
    sent, message = decide(kind, approval_id, digest, question.name)
    if sent is not None:
        return out(message if sent else f"{message}。{NOT_SENT}", sent)
    try:
        current = read().get("status")
    except Exception:  # noqa: BLE001 - 状態も読めなければ結果不明のまま返す
        current = None
    if current is not None and current != "pending":
        return out("送信の結果は受け取れませんでしたが、依頼は待ちではなくなっています", None,
                   status=display_text(current))
    return out(UNKNOWN_RESULT, None)
