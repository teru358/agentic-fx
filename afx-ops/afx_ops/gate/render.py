"""gate が外部へ出してよい固定文字列と View model。"""
from __future__ import annotations

import functools
import math
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple

from afx_ops import base_text, display_time, history_text, reevaluation_text
from afx_ops.display_zone import zone_of
from afx_ops.notify.payload import encode_event
from afx_ops import warning_text as warnings_text
from afx_ops.warning_text import WARNINGS_UNREADABLE

from afx_ops.metric_words import (frequency_items, metric_items, timeframe_text,
                                  without_frequency)

from .state import ApprovalRecord
from .types import ViewComponent, ViewModel, encode_custom_id, is_request


@dataclass(frozen=True, slots=True)
class RenderedEvent:
    content: str
    mentions: tuple[str, ...]


def footer(approval_id: int, payload_sha256: str, generation: int) -> str:
    """投稿の識別子。世代は、その投稿を出した時点の View 世代 (過去世代の投稿と区別する)。"""
    return f"{footer_identity(approval_id, payload_sha256)}{generation}"


def footer_identity(approval_id: int, payload_sha256: str) -> str:
    """世代を除いた承認の識別 (世代の前までの固定部分)。"""
    return f"{footer_number(approval_id)}{payload_sha256}:"


def footer_number(key: int) -> str:
    """hash を除いた識別 (本文の出し直し前の投稿を番号だけで照合する)。"""
    return f"afx-request:{-key}:" if is_request(key) else f"afx-approval:{key}:"


_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_SAFE_EVENT_VALUE = re.compile(r"[A-Za-z0-9_.:+\-]{0,64}\Z")

# 表示面の上限と固定文。daemon 側の定義 (change_limits) と値を揃える (afx-ops は本体を import しない)
SUMMARY_CHARS = 300
BODY_CHARS = 2000
PARAM_VALUE_CHARS = 80
PARAM_ROWS = 10
PERFORMANCE_ROWS = 4
_MARK = "…"

CLASS_LABELS = {"new": "新規", "updated": "更新", "same": "同一版", "unknown": "不明"}
KIND_LABELS = {"strategy": "戦略", "indicator": "指標", "signal": "シグナル"}
REASON_TEXT = {
    "unavailable": "変更内容を取得できません",
    "hash_mismatch": "内容を検証できません",
    "too_large": "内容を検証できません",
    "unsafe_source": "内容を検証できません",
    "redacted": "機微情報の可能性があるためローカルで確認してください",
    "detail_unavailable": "詳細を取得できません",
    "legacy_payload": "旧形式のため要約なし",
}
STATUS_LABELS = {"approved": "承認済み", "rejected": "却下", "expired": "失効", "invalidated": "無効"}
OMITTED_NOTE = "…(一部省略)"
# 承認の警告は落とさない段落。1 件の上限と合計の上限で、本文の上限に必ず収まる大きさにする
WARNING_CHARS = 400
WARNING_TOTAL_CHARS = 1300
EXCESS_CHARS = 200
# 重なりの相手の行は、名前と末尾の承認の番号を切らない長さ
OVERLAP_CHARS = 400
WARNINGS_MORE = "警告: ほかに {count} 件あります。web か `afx ctl` で確かめてから承認してください"

_REMOVED = frozenset({"Cc", "Cf", "Cs"})
# Discord の markdown と記法を無効化する単位。@ は後ろに空白を足し (mention 記法を成立させない)、
# 他は直前に \ を置く。< は <@ <# <:> <t:> など山括弧で始まる記法全般を壊す
_ESCAPES = {"@": "@ "}
_ESCAPES.update({ch: "\\" + ch for ch in "\\*_~|`>#[]()<:/"})


def _clean_inline(value: object) -> str:
    """1 行の値: 改行・タブは空白にし、Cc / Cf / Cs を除いて空白を畳む。"""
    if type(value) is not str:
        return ""
    text = value.translate({ord("\r"): " ", ord("\n"): " ", ord("\t"): " "})
    text = "".join(ch for ch in text if unicodedata.category(ch) not in _REMOVED)
    return " ".join(text.split())


def escape_discord(value: object) -> str:
    """非信頼値を Discord の本文に置ける形にする (整形、mention 記法・markdown・コードフェンス・
    URL の autolink の無効化)。文字は足すだけで、ゼロ幅文字は使わない。"""
    return "".join(_ESCAPES.get(ch, ch) for ch in _clean_inline(value))


def plugin_name_or_none(value: object) -> str | None:
    """plugin 名として安全に表示できる値だけを返す。"""
    return value if type(value) is str and _NAME.fullmatch(value) else None


def cut_escaped(value: object, limit: int) -> str:
    """整形 → escape → 表示上限の順。上限は escape 後の文字数で、escape の単位 (``\\*`` など)
    の途中では切らない。切ったときは末尾に「…」を付け、全体で limit を超えない。"""
    pieces = [_ESCAPES.get(ch, ch) for ch in _clean_inline(value)]
    if sum(len(p) for p in pieces) <= limit:
        return "".join(pieces)
    out: list[str] = []
    used = 0
    for piece in pieces:
        if used + len(piece) > limit - len(_MARK):
            break
        out.append(piece)
        used += len(piece)
    return "".join(out) + _MARK


def _number(value: object) -> str | None:
    if type(value) is int and not isinstance(value, bool):
        return str(value)
    if type(value) is float and math.isfinite(value):
        return f"{value:.4g}"
    return None


def _moment(value: object, tz: str = "UTC") -> str | None:
    """ISO 8601 の時刻を、表示 tz に換算した分までの固定形 (`YYYY-MM-DD HH:MM ±HH:MM`) にする。

    offset の無い時刻は換算せず分まで。読めなければ None (出さない)。
    """
    if type(value) is not str or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.strftime("%Y-%m-%d %H:%M")
    shown = display_time.convert_or_raw(parsed, tz, display_time.PRECISION_MINUTE,
                                        raw="", utc_fallback=True)
    return shown or None


def _hashable_str(value: object) -> bool:
    return type(value) is str


def notice_heading(category: str, what: str, *, number: str = "", target: str = "") -> str:
    """知らせの見出し。1 行目は種別、2 行目は `番号 対象 - 実施内容`。無い語は省く。

    `target` と `what` の非信頼値は、呼び出し側が escape して渡す。
    """
    subject = " ".join(word for word in (number, target) if word)
    line = " - ".join(word for word in (subject, what) if word)
    return f"[{category}]\n{_defuse_line_start(line)}"


def _approval_headings(approval_id: int, change: object, state: str,
                       reevaluation: bool = False) -> tuple[str, str]:
    """承認の投稿の見出し (通常, 短い形)。短い形は状態の語を省き、1 行の見出しより長くしない。"""
    number = f"#{approval_id}"
    if type(change) is not dict:
        return (notice_heading("承認", state, number=number),
                notice_heading("承認", "", number=number))
    kind = KIND_LABELS.get(change.get("kind"), "plugin") if _hashable_str(change.get("kind")) else "plugin"
    name = change.get("name")
    name = escape_discord(name) if type(name) is str and _NAME.fullmatch(name) else "(名前不明)"
    classification = change.get("classification")
    label = CLASS_LABELS.get(classification, CLASS_LABELS["unknown"]) if _hashable_str(
        classification) else CLASS_LABELS["unknown"]
    if reevaluation:
        label = f"{reevaluation_text.HEADING}・{label}"
    target = f"{kind} {name}"
    return (notice_heading("承認", f"{state} ({label})", number=number, target=target),
            notice_heading("承認", "", number=number, target=f"{target} ({label})"))


def _card_state(data: object) -> str:
    """投稿の見出しに出す状態。正本を読めないときは待ちとも言わない。"""
    if type(data) is not dict:
        return "状態を確認できません"
    state = data.get("status")
    if state is None or state == "pending":
        return "承認待ち"
    return STATUS_LABELS.get(state, "状態不明") if type(state) is str else "状態不明"


_LIST_MARK = re.compile(r"(?:([-+])|(\d+)([.)]))(?=\s|\Z)")


def _defuse_line_start(text: str) -> str:
    """行頭の箇条書き・番号リストの記法 (``- `` ``+`` ``1. ``) を成立させない (記号の前に \\ を置く)。"""
    found = _LIST_MARK.match(text)
    if found is None:
        return text
    if found.group(1):
        return "\\" + text
    return found.group(2) + "\\" + text[len(found.group(2)):]


def _params_paragraph(change: dict) -> str | None:
    params = change.get("params")
    if type(params) is not dict:
        return None
    if change.get("classification") == "new":
        return "変更: 前版なし"
    lines: list[str] = []
    items = params.get("items") if type(params.get("items")) is list else []
    for item in items[:PARAM_ROWS]:
        if type(item) is not dict:
            continue
        old, new = item.get("old"), item.get("new")
        old_text = "(なし)" if old is None else cut_escaped(old, PARAM_VALUE_CHARS)
        new_text = "(なし)" if new is None else cut_escaped(new, PARAM_VALUE_CHARS)
        key = cut_escaped(item.get("key"), PARAM_VALUE_CHARS)
        lines.append(f"{_defuse_line_start(key)}: {old_text} → {new_text}")
    extra = max(0, len(items) - PARAM_ROWS)
    omitted = params.get("omitted")
    extra += omitted if type(omitted) is int and 0 < omitted < 10 ** 9 else 0
    if extra:
        lines.append(f"ほか {extra} 件")
    if params.get("reason") == "redacted":
        lines.append(REASON_TEXT["redacted"])
    return "変更:\n" + "\n".join(lines) if lines else None


def _performance_paragraph(change: dict, data: dict) -> str:
    performance = change.get("performance")
    rows = performance.get("in_sample") if type(performance) is dict else None
    rows = rows if type(rows) is list else []
    lines: list[str] = []
    for row in rows[:PERFORMANCE_ROWS]:
        if type(row) is not dict:
            continue
        parts = [escape_discord(row["pair"])] if type(row.get("pair")) is str else []
        for label, key in (("trades", "trades"), ("PF", "pf"), ("avg R", "avg_r")):
            shown = _number(row.get(key))
            parts.append(f"{label} {shown if shown is not None else '-'}")
        parts += metric_items(row)
        parts += frequency_items(row, data.get("eval_timeframe"))
        lines.append(" / ".join(parts))
    if len(rows) > PERFORMANCE_ROWS:
        lines.append(f"ほか {len(rows) - PERFORMANCE_ROWS} 件")
    if not lines:
        return "成績 (in-sample): なし"
    timeframe = timeframe_text(data.get("eval_timeframe"), data.get("base_interval"))
    head = "成績 (in-sample)" + (f" {timeframe}" if timeframe else "")
    return head + ":\n" + "\n".join(lines)


def _claim_paragraph(change: dict) -> str | None:
    summary = change.get("summary")
    if type(summary) is not str or not _clean_inline(summary):
        return None
    return "agent の申告 (未検証):\n> " + cut_escaped(summary, SUMMARY_CHARS)


def _second_time(value: str, tz: str) -> str:
    return display_time.convert_or_raw(value, tz, display_time.PRECISION_SECOND,
                                       raw=value, utc_fallback=True)


def _reevaluation_parts(data: dict, tz: str, note: str = "") -> list[tuple[str, int]]:
    """再評価の依頼の段落 (前回 → 今回)。再評価でなければ空。"""
    described = reevaluation_text.describe(data, lambda value: _second_time(value, tz))
    if described is None:
        return []
    parts = [("\n".join([escape_discord(described.heading)]
                        + [cut_escaped(note, 200) for note in described.notes]), 0)]
    if described.rows:
        timeframe = timeframe_text(data.get("eval_timeframe"), data.get("base_interval"))
        head = "前回 → 今回" + (f" ({timeframe})" if timeframe else "")
        parts.append((head + ":\n" + "\n".join(
            cut_escaped(f"{label}: {text}", _REEVALUATION_ROW_CHARS)
            for label, text in described.rows[:12]) + note, 3))
    return parts


def _guide(approval_id: int) -> str:
    return f"詳細: web の承認 #{approval_id} / `afx ctl approval {approval_id}`"


def _assemble(parts: list[tuple[str, int]]) -> str:
    """段落 (空行区切り、表示順) を組み、完成本文が BODY_CHARS を超えるうちは優先度の低い段落を
    1 つずつ落とす。``parts`` の数値は残す優先度 (0 = 常に残す、大きいほど先に落とす)。

    escape で長さが増えるので、上限は完成した本文に対して最後に掛ける。落としたときは末尾に
    省略の印を足す (印も上限に含める)。
    """
    kept = list(parts)
    dropped = False
    while True:
        body = "\n\n".join([text for text, _ in kept] + ([OMITTED_NOTE] if dropped else []))
        droppable = [i for i, (_, rank) in enumerate(kept) if rank > 0]
        if len(body) <= BODY_CHARS:
            return body
        if not droppable:
            return _cut_heading(kept, dropped)
        # 同順位は後ろから落とす
        kept.pop(max(droppable, key=lambda i: (kept[i][1], i)))
        dropped = True


def _escape_units(text: str) -> list[str]:
    """escape 済みの文字列を、escape の単位 (``\\*`` や ``@ ``) を割らない断片に分ける。"""
    units: list[str] = []
    i = 0
    while i < len(text):
        step = 2 if text[i] in "\\@" and i + 1 < len(text) else 1
        units.append(text[i:i + step])
        i += step
    return units


def _cut_heading(kept: list[tuple[str, int]], dropped: bool) -> str:
    """残せる段落だけで上限を超えるとき: 操作案内など見出し以外は残し、見出しを escape の単位で切る。"""
    rest = "".join("\n\n" + text for text, _ in kept[1:]) + ("\n\n" + OMITTED_NOTE if dropped else "")
    # 種別の行と番号は残す
    keep = kept[0][0].split(" ", 1)[0]
    budget = BODY_CHARS - len(rest) - len(_MARK)
    if budget < len(keep):
        rest = "".join("\n\n" + text for text, _ in kept[1:])
        budget = BODY_CHARS - len(rest) - len(_MARK)
    if budget < len(keep):
        room = max(0, BODY_CHARS - len(keep) - len(_MARK))
        return (keep + _MARK + rest[len(rest) - room:])[:BODY_CHARS]
    head: list[str] = []
    used = 0
    for unit in _escape_units(kept[0][0]):
        if used + len(unit) > budget:
            break
        head.append(unit)
        used += len(unit)
    return "".join(head) + _MARK + rest


def _detail_parts(detail: object) -> tuple[dict | None, str | None]:
    """(detail, 代替の reason code)。detail が取れない / 旧形式なら code を返す。"""
    if not isinstance(detail, dict):
        return None, "detail_unavailable"
    if type(detail.get("change")) is not dict:
        return detail, "legacy_payload"
    return detail, None


# daemon の `warnings` のうち、承認の直前の再判定で止めた相手の行の code
REJUDGE_FINDING = "rejudge_finding"
FINDINGS_HIDDEN_NOTE = ("再判定で止めた相手をこのカードに全部出せないため、承認のボタンを外しています。"
                        "端末の `afx ctl approval {id}` で全件を確かめ、承認は "
                        "`afx ctl --as approver approve {id}` で行ってください")


def findings_hidden(data: object) -> bool:
    """再判定で止めた相手のうち、カードの警告に全文が出ないものが 1 件でもあるか。
    欄を読めないときも、見せたとは数えない。欄の無い応答は対象外。"""
    if type(data) is not dict or "rejudge_findings" not in data:
        return False
    found = data["rejudge_findings"]
    if type(found) is not list:
        return True
    if not found:
        return False
    view = data.get("warnings")
    if type(view) is not list:
        return True
    full = sum(1 for item in view[:len(_fitting_warnings(view))]
               if type(item) is dict and item.get("code") == REJUDGE_FINDING
               and type(item.get("text")) is str and item["text"]
               and len(escape_discord(item["text"])) <= WARNING_CHARS)
    return full < len(found)


def _fitting_warnings(view: list) -> list[str]:
    """カードに出す警告の行 (先頭から合計の上限まで)。"""
    lines: list[str] = []
    used = 0
    for item in view:
        text = item.get("text") if type(item) is dict else None
        line = (cut_escaped(text, WARNING_CHARS)
                if type(text) is str and text else escape_discord(WARNINGS_UNREADABLE))
        used += len(line) + 1
        if used > WARNING_TOTAL_CHARS:
            break
        lines.append(line)
    return lines


def warning_lines(data: object) -> list[str]:
    """daemon が作った `warnings` の表示行。壊れた形は「読めない」を出し、警告なしに見せない。"""
    if type(data) is not dict or "warnings" not in data:
        return []
    view = data["warnings"]
    if type(view) is not list:
        return [escape_discord(WARNINGS_UNREADABLE)]
    lines = _fitting_warnings(view)
    if len(view) > len(lines):
        lines.append(escape_discord(WARNINGS_MORE.format(count=len(view) - len(lines))))
    return lines


def _fallback(approval_id: int, code: str, data: object = None) -> str:
    heading = _approval_headings(approval_id, None, _card_state(data))[0]
    return "\n".join([heading, *warning_lines(data), REASON_TEXT[code]])


MATERIALS_HIDDEN_NOTE = ("読めないか省いた項目があるため、承認のボタンを外しています。"
                         "端末の `afx ctl approval {id}` で全部を確かめてください")
MATERIALS_HIDDEN_REEVALUATION_NOTE = (
    "読めないか省いた項目があるため、承認と却下 (= 配備の停止) のボタンを外しています。"
    "端末の `afx ctl approval {id}` で全部を確かめてください")
_REEVALUATION_ROW_CHARS = 400
_DAEMON_CUT = "…(省略)"
_SHOWN_CLASSES = frozenset({"new", "updated", "same"})


def _too_long(value: object, limit: int) -> bool:
    return len(escape_discord(value)) > limit


def _params_incomplete(change: dict) -> bool:
    if change.get("classification") == "new":
        return False
    params = change.get("params")
    items = params.get("items") if type(params) is dict else None
    if type(items) is not list or len(items) > PARAM_ROWS or params.get("reason") is not None:
        return True
    if any(params.get(key) not in (None, 0)
           for key in ("omitted", "invalid_keys", "flatten_omitted")):
        return True
    for item in items:
        if type(item) is not dict or type(item.get("key")) is not str:
            return True
        values = (item.get("old"), item.get("new"))
        if (values == (None, None) or any(v is not None and type(v) is not str for v in values)
                or any(_too_long(v, PARAM_VALUE_CHARS)
                       for v in (item["key"], *values) if v is not None)):
            return True
    return False


def _performance_incomplete(change: dict) -> bool:
    performance = change.get("performance")
    rows = performance.get("in_sample") if type(performance) is dict else None
    if type(rows) is not list or len(rows) > PERFORMANCE_ROWS:
        return True
    if not rows:
        return change.get("kind") == "strategy"
    # daemon は読めない指標を null で渡す
    return any(type(row) is not dict or _number(row.get("trades")) is None
               or ("max_drawdown" in row and _number(row["max_drawdown"]) is None)
               or (row["trades"] > 0 and _number(row.get("avg_r")) is None)
               for row in rows)


def _warnings_incomplete(data: dict) -> bool:
    if warnings_text.unreadable(data):
        return True
    view = data.get("warnings", [])
    return (len(_fitting_warnings(view)) < len(view)
            or any(_too_long(item["text"], WARNING_CHARS) or item["text"].endswith(_DAEMON_CUT)
                   for item in view))


def _excess_incomplete(data: dict) -> bool:
    lines = warnings_text.excess_lines(data)
    return (warnings_text.EXCESS_UNREADABLE in lines
            or any(_too_long(line, EXCESS_CHARS) for line in lines))


def _past_stop(data: dict) -> str | None:
    """同じ版が停止の候補になった記録の行 (切る前の文)。無ければ None。"""
    lines = warnings_text.past_verdict_lines(data)
    return lines[1] if len(lines) > 1 and "停止の候補になった週" in lines[1] else None


def _past_incomplete(data: dict) -> bool:
    line = _past_stop(data)
    return line is not None and _too_long(line, EXCESS_CHARS)


def _reevaluation_incomplete(data: dict) -> bool:
    described = reevaluation_text.describe(data, lambda value: value)
    view = data.get("reevaluation")
    raw = view.get("rows") if type(view) is dict else None
    if described is None or type(raw) is not list or not raw:
        return True
    return (len(raw) > 12 or len(described.rows) != len(raw)
            or any(_too_long(f"{label}: {text}", _REEVALUATION_ROW_CHARS)
                   for label, text in described.rows)
            or any(_too_long(note, 200) for note in described.notes))


def _incomplete(data: dict, change: dict) -> bool:
    """カードに出せない・読めない項目があるか (agent の申告の切り詰めは数えない)。"""
    name = change.get("name")
    base = data.get("base_check")
    return (change.get("reason") is not None
            or change.get("kind") not in KIND_LABELS
            or change.get("classification") not in _SHOWN_CLASSES
            or type(name) is not str or _NAME.fullmatch(name) is None
            or _params_incomplete(change)
            or (_reevaluation_incomplete(data) if reevaluation_text.is_reevaluation(data)
                else _performance_incomplete(change))
            or _warnings_incomplete(data)
            or _excess_incomplete(data)
            or _past_incomplete(data)
            or bool(data.get("gate_unreadable")) or bool(data.get("quality_matches_omitted"))
            or (type(base) is dict and base.get("state") == base_text.STATE_UNREADABLE))


def approval_blocks(approval_id: int, detail: object) -> tuple[bool, bool]:
    """(承認を外すか, 却下を外すか)。本文と同じ組立てで決める。"""
    _text, incomplete = _approval_card(approval_id, detail)
    hidden = incomplete or findings_hidden(detail)
    return hidden, hidden and reevaluation_text.is_reevaluation(detail)


def render_approval(record: ApprovalRecord, detail: object | None = None) -> str:
    """承認 detail の表示許可済み投影だけを Discord 文面にする。

    材料は daemon が redaction 済みで返す ``change`` だけ (生の ``agent_claims``・holdout・
    ``selection_rationale`` は読まない)。detail が取れない / 旧形式のときは見出しと固定文の 2 行。
    """
    return _approval_card(record.approval_id, detail)[0]


FREQUENCY_OMITTED = "取引の頻度は字数の上限のため省略"


class _Card(NamedTuple):
    body: str
    incomplete: bool
    kept: tuple[bool, ...]  # 段落ごとに、本文に残ったか
    overlaps: int           # 本文に出た戦略の重なりの行数
    cut_rows: tuple[str, ...]  # 字数で切れた再評価の行 (切ったあとの文)


def _keeps(card: _Card, base: _Card) -> bool:
    """`base` で読める材料と選べる操作が、`card` でも残るか。"""
    return (card.incomplete == base.incomplete and card.overlaps >= base.overlaps
            and card.cut_rows in ((), base.cut_rows)
            and all(now or not before for now, before in zip(card.kept, base.kept)))


def _with_heading(headings: tuple[str, str], data: dict,
                  compose: Callable[[str, dict, str], _Card]) -> _Card:
    """見出しが長い分で材料や操作が減るときだけ、短い形にする。"""
    full, short = (_fit_frequency(data, functools.partial(compose, heading))
                   for heading in headings)
    return full if _keeps(full, short) else short


def _fit_frequency(data: dict, build: Callable[[dict, str], _Card]) -> _Card:
    """取引の頻度と時間足は、ほかの材料を減らさずに入るときだけ出す。
    付ける → 省略の 1 行 → 無し の順に試す。"""
    plain = without_frequency(data)
    base = build(plain, "")
    if plain == data:
        return base
    for candidate, note in ((data, ""), (plain, "\n" + FREQUENCY_OMITTED)):
        card = build(candidate, note)
        if _keeps(card, base):
            return card
    return base


def _approval_card(approval_id: int, detail: object | None) -> tuple[str, bool]:
    """本文と、読めない・省いた項目があるか。"""
    data, code = _detail_parts(detail)
    if code is not None:
        return _fallback(approval_id, code, data), True
    change = data["change"]
    reason = change.get("reason")
    if reason is not None and type(reason) is not str:
        return _fallback(approval_id, "legacy_payload", data), True
    if any(type(change.get(key)) is not str for key in ("kind", "classification")
           if change.get(key) is not None):
        return _fallback(approval_id, "legacy_payload", data), True
    headings = _approval_headings(approval_id, change, _card_state(data),
                                  reevaluation_text.is_reevaluation(data))
    card = _with_heading(headings, data, functools.partial(_compose_card, approval_id))
    return card.body, card.incomplete


def _compose_card(approval_id: int, heading: str, data: dict, note: str) -> _Card:
    change = data["change"]
    reason = change.get("reason")
    expires = _moment(data.get("expires_at"), zone_of(data))
    reeval = reevaluation_text.is_reevaluation(data)
    parts = [(heading, 0)]
    warnings = warning_lines(data)
    if warnings:
        parts.append(("\n".join(warnings), 0))
    if findings_hidden(data):
        parts.append((FINDINGS_HIDDEN_NOTE.format(id=approval_id), 0))
    excess = warnings_text.excess_lines(data)
    if excess:
        parts.append(("\n".join(cut_escaped(line, EXCESS_CHARS) for line in excess), 1))
    past = [cut_escaped(line, EXCESS_CHARS) for line in warnings_text.past_verdict_lines(data)]
    if past:
        # 同じ版が停止の候補になった記録は残し、載らなければ承認を外す。ほかは参考の記録なので
        # 長いときに先に落とし、承認は外さない
        parts.append(("\n".join(past[:2]), 1 if _past_stop(data) else 4))
        if past[2:]:
            parts.append(("\n".join(past[2:]), 4))
    overlap_at = len(parts)
    if reason is not None:
        parts.append((REASON_TEXT.get(reason, REASON_TEXT["unsafe_source"]), 0))
    warning = base_text.warning_line(data.get("base_check"))
    if warning is not None:
        parts.append((escape_discord(warning), 1))
    held = history_text.text_for(data.get("reason"))
    if held is not None:
        parts.append((escape_discord(held), 1))
    parts += _reevaluation_parts(data, zone_of(data), note)
    parts += _summary_parts(change, data, performance=not reeval, note=note)
    parts.append((f"期限: {expires}" if expires is not None else "期限: なし", 1))
    parts.append((_guide(approval_id), 0))
    # rank 4 は agent の申告。申告だけが落ちるのは省いた項目に数えない。ほかの段落は、組み上げた
    # 本文にそのまま残っていることを確かめる (省略の印の分でも段落が落ちる)
    body = _assemble(parts)
    incomplete = (_incomplete(data, change)
                  or any(text not in body for text, rank in parts if rank < 4))
    if incomplete or (reeval and findings_hidden(data)):
        hidden = MATERIALS_HIDDEN_REEVALUATION_NOTE if reeval else MATERIALS_HIDDEN_NOTE
        parts.insert(1, (hidden.format(id=approval_id), 0))
        overlap_at += 1
    body = _with_overlap(parts, overlap_at, data)
    return _card_of(body, incomplete, parts, data)


def _card_of(body: str, incomplete: bool, parts: list[tuple[str, int]], data: dict) -> _Card:
    overlaps = sum(cut_escaped(line, OVERLAP_CHARS) in body
                   for line in warnings_text.overlap_lines(data))
    described = reevaluation_text.describe(data, lambda value: value)
    cut_rows = () if described is None else tuple(
        cut_escaped(f"{label}: {text}", _REEVALUATION_ROW_CHARS)
        for label, text in described.rows[:12]
        if _too_long(f"{label}: {text}", _REEVALUATION_ROW_CHARS))
    return _Card(body, incomplete, tuple(text in body for text, _ in parts), overlaps, cut_rows)


def _with_overlap(parts: list[tuple[str, int]], at: int, data: dict) -> str:
    """戦略の重なりは参考の表示。ほかの段落が 1 つも落ちない行数だけを足し、承認の可否は
    変えない。全部は入らないときは、評価の番号の行と省いた数を残す。それも入らないときは
    agent の申告 (落ちても省いた項目に数えない段落) に代えて出す。"""
    body = _assemble(parts)
    lines = [cut_escaped(line, OVERLAP_CHARS) for line in warnings_text.overlap_lines(data)]
    if not lines:
        return body
    head = lines[:1] if lines[0].startswith("評価の番号") else []
    rest = lines[len(head):]
    kept = [text for text, _ in parts if text in body]
    needed = [text for text, rank in parts if rank < 4 and text in body]

    def add(shown: list[str], keep: list[str]) -> str | None:
        added = "\n".join(shown)
        out = _assemble(parts[:at] + [(added, 3 if keep is needed else 5)] + parts[at:])
        return out if all(text in out for text in [*keep, added]) else None

    def with_note(count: int) -> list[str]:
        left = len(rest) - count
        note = [warnings_text.overlap_omitted_line(left)] if left else []
        return head + rest[:count] + note

    for count in range(len(rest), -1, -1):
        shown = add(with_note(count), kept)
        if shown is not None:
            return shown
    # 評価の番号だけ (比べる相手の行が無い) のときは、ほかの段落に代えてまでは出さない
    for fallback in (with_note(0), with_note(0)[len(head):]) if rest else ():
        shown = add(fallback, needed) if fallback else None
        if shown is not None:
            return shown
    return body


def _summary_parts(change: dict, data: dict, *, performance: bool = True,
                   note: str = "") -> list[tuple[str, int]]:
    """変更・成績・申告の段落 (残す優先度は 変更 > 成績 > 申告)。`performance` を偽にすると
    成績の段落を出さない (再評価は前回 → 今回の比較が成績を兼ねる)。"""
    parts: list[tuple[str, int]] = []
    for paragraph, rank in ((_params_paragraph(change), 2),
                            (_performance_paragraph(change, data) + note if performance else None, 3),
                            (_claim_paragraph(change), 4)):
        if paragraph is not None:
            parts.append((paragraph, rank))
    return parts


def _reevaluation_outcome(data: dict) -> str | None:
    """再評価の依頼の終端の結果文 (却下は配備停止の段階ごと)。"""
    state = data.get("status")
    if state == "approved":
        return reevaluation_text.CONFIRMED_TEXT
    view = data.get("reevaluation")
    name = reevaluation_text.safe_name(view.get("name") if type(view) is dict else None)
    if state == "rejected":
        text = reevaluation_text.reject_text(name or "<name>", data.get("deploy_phase"))
        return escape_discord(text) if text is not None else None
    return None


def render_terminal(record: ApprovalRecord, detail: object | None) -> str | None:
    """終端の投稿に残す文面 (要約 + 状態と決定時刻)。決定者は出さない。

    決定結果が取れない (detail が無い、状態が終端でない) ときは None を返し、呼び出し側が
    固定の代替文にする。
    """
    data, code = _detail_parts(detail)
    if data is None:
        return None
    state = data.get("status")
    label = STATUS_LABELS.get(state) if type(state) is str else None
    if label is None:
        return None
    decided = _moment(data.get("decided_at"), zone_of(data))
    status_line = f"状態: {label}" + (f" ({decided})" if decided is not None else "")
    if code is not None:
        heading = _approval_headings(record.approval_id, None, label)[0]
        return f"{heading}\n\n{status_line}\n\n{REASON_TEXT[code]}"
    reeval = reevaluation_text.is_reevaluation(data)
    if reeval and state == "rejected" and data.get("deploy_phase") in ("needs_retry", "foreign"):
        label += "・後始末が未完"
    headings = _approval_headings(record.approval_id, data["change"], label, reeval)
    return _with_heading(headings, data, functools.partial(
        _compose_terminal, record.approval_id, state, status_line)).body


def _compose_terminal(approval_id: int, state: str, status_line: str, heading: str,
                      data: dict, note: str) -> _Card:
    change = data["change"]
    reeval = reevaluation_text.is_reevaluation(data)
    parts = [(heading, 0), (status_line, 0)]
    outcome = _reevaluation_outcome(data) if reeval else None
    if outcome is not None:
        parts.append((outcome, 0))
    if state == "invalidated" and data.get("reason") == base_text.BASE_CHANGED:
        parts.append((base_text.BASE_CHANGED_TEXT, 0))
    held = history_text.text_for(data.get("reason"))
    if state == "invalidated" and held is not None:
        parts.append((escape_discord(held), 0))
    parts += _reevaluation_parts(data, zone_of(data), note)
    parts += _summary_parts(change, data, performance=not reeval, note=note)
    parts.append((_guide(approval_id), 0))
    return _card_of(_assemble(parts), False, parts, data)


def primary_view(record: ApprovalRecord) -> ViewModel:
    key = record.approval_id
    components: list[ViewComponent] = []
    if not record.approve_blocked:
        components.append(ViewComponent(encode_custom_id("approve", key), "Approve", "positive"))
    if not record.reject_blocked:
        components.append(ViewComponent(encode_custom_id("reject", key), "Reject",
                                        "destructive"))
    # Retry も同じ配備に進むので、承認と一緒に外す。依頼にはやり直しが無い
    if not record.approve_blocked and not is_request(key):
        components.append(ViewComponent(encode_custom_id("retry", key), "Retry"))
    return ViewModel(tuple(components))


def confirm_view(record: ApprovalRecord) -> ViewModel:
    return ViewModel((
        ViewComponent(encode_custom_id("confirm", record.approval_id), "Confirm",
                      "destructive" if record.action == "reject" else "positive"),
        ViewComponent(encode_custom_id("cancel", record.approval_id), "Cancel"),
    ), ephemeral=True)


def _event_value(value: object) -> str | None:
    return value if type(value) is str and _SAFE_EVENT_VALUE.fullmatch(value) else None


class _Notice(NamedTuple):
    """event の知らせ。`detail` は見出しの下の文。"""
    category: str
    what: str
    number: str = ""
    target: str = ""
    detail: str = ""

    def text(self, route: str = "") -> str:
        head = notice_heading(self.category, self.what + route, number=self.number,
                              target=self.target)
        return f"{head}\n{self.detail}" if self.detail else head


def _generic_event(payload: dict[str, object], *_args, **_kwargs) -> _Notice:
    return _Notice("運用", "記録されました", target=f"イベント {escape_discord(payload['code'])}")


# 再評価の却下で、配備の後始末が残る段階
_LEFT_PHASES = frozenset({"needs_retry", "foreign"})


def _reevaluation_event(state: str | None, phase: str | None, name: str | None,
                        decision: str | None = None) -> tuple[str, str] | None:
    """再評価の依頼の決定の (見出しの語, 本文)。承認は根拠の差し替えだけ、却下は配備停止の段階ごと。"""
    if state == "approved":
        return "再評価の根拠を差し替えました", reevaluation_text.CONFIRMED_TEXT + "。"
    if state == "invalidated":
        hint = (escape_discord(reevaluation_text.STOP_HINT.format(name=name or "<name>")) + "。"
                if decision == "reject" else "")
        return "再評価の依頼を無効にしました", reevaluation_text.STALE_TEXT + "。" + hint
    if state == "rejected":
        text = reevaluation_text.reject_text(name or "<name>", phase)
        if text is None:
            return None
        what = "却下しました (後始末が未完)" if phase in _LEFT_PHASES else "却下し、配備を停止しました"
        return what, escape_discord(text) + "。"
    return None


_STATUS_HINT = "SSH の端末から `afx ctl status` を確認してください。"
# 価格系列の停止・再開待ちの固定本文。金額・件数・経過時間・内部識別子は載せない
DATA_FEED_EVENT_TEXTS = {
    "stopped": "データの取得が止まり、新しい取引を止めています。既存の保護は続けています。回復すると自動で再開します",
    "contact_stopped": ("監視対象の価格系列で、停止中に届いた足が建玉の保護価格または指値に触れた可能性を検知した、または触れたかどうかを判定できなかったため、"
                        "停止しました。" + _STATUS_HINT + "対象の注文と足を確認してください。"),
    "awaiting_resume": "監視対象の価格系列でデータ取得の回復を確認しました。人の再開操作を待っていた記録です。" + _STATUS_HINT,
    "resume_accepted": "再開要求を受理しました。" + _STATUS_HINT,
    "resume_already_ready": "既に停止は解除されています。" + _STATUS_HINT,
    "resume_rejected": "再開要求は受理されませんでした。SSH の端末から `afx ctl status` で理由を確認してください。",
    "resumed": "監視対象の価格系列のデータ停止から復帰し、データによる停止を解除しました。" + _STATUS_HINT + "他の停止条件は同画面で確認できます。",
}
DATA_FEED_REQUEST_TEXT = "再開要求を記録しました。次の開場中の判定で結果を通知します。"
DATA_FEED_LEGACY_REQUEST_TEXT = "データ取得の再開を要求しました。"


# データの停止・再開の知らせの (種別, 見出しの語)
_DATA_FEED_HEADINGS = {
    "stopped": ("警告", "停止しました"),
    "contact_stopped": ("警告", "停止しました (注文と足の確認が必要)"),
    "awaiting_resume": ("警告", "再開の操作を待っていた記録です"),
    "resume_requested": ("運用", "再開の要求を記録しました"),
    "resume_accepted": ("運用", "再開の要求を受理しました"),
    "resume_already_ready": ("回復", "停止は既に解除されています"),
    "resume_rejected": ("警告", "再開の要求は受理されませんでした"),
    "resumed": ("回復", "再開しました"),
}


PAPER_DD_TRIPPED_TEXT = (
    "paper の DD 作動を記録しました ({label})。記録のみで、取引は続けています。"
    "操作は不要です。live なら新規の約定を止めていた地点で、HWM を付け直しました。")
PAPER_ACCOUNT_RECORD_COMPONENT = "paper_account_record"
_PAPER_ACCOUNT_RECORD_HEADINGS = {
    "failed": ("警告", "故障を検出しました"),
    "residual": ("警告", "故障を検出しました (決済も止まっている可能性)"),
    "restored": ("回復", "回復しました"),
}
PAPER_ACCOUNT_RECORD_TEXTS = {
    "failed": ("口座記録の故障 (DD 記録を含む) を検出しました。新規の注文と指値約定を止めています "
               "(決済・取消・exits は続けています)。回復すれば自動で再開します。"),
    "residual": ("口座記録の故障 (DD 記録を含む) を検出しました。未確定の書込みが接続に残っています。新規の注文と指値約定に加え、"
                 "exits・強制決済も止まっている可能性があります。SSH の端末から `afx ctl status` で保有 position を"
                 "確認してください。"),
    "restored": "口座記録の故障 (DD 記録を含む) から回復しました。新規の注文と指値約定を再開しました。",
}


APP_STATE_COMPONENT = "app_state"
_APP_STATE_HEADINGS = {"failed": ("警告", "読めなくなりました"),
                       "ok": ("回復", "読取が回復しました")}
# ほかの構成要素の健全性の語と種別。載っていない語は良し悪しを決めない
_HEALTH_CATEGORIES = {"ok": "回復", "restored": "回復", "degraded": "警告", "failed": "警告",
                      "residual": "警告"}
APP_STATE_TEXTS = {
    "failed": ("状態ファイルを読めなくなりました。新規発注・指値約定・判断の起動を止めています。"
               "建玉の保護は続いています。docs/operations/bot-and-killswitch.md の"
               "『状態ファイルの復旧』の手順で戻すと、次の周期で自動で再開します。"
               "daemon は止めないでください (止めると建玉の保護も止まります)。"),
    "ok": "状態ファイルの読取が回復しました。状態ファイルによる停止を解除しました。",
}


def _data_feed_event(state: str, generation: object) -> _Notice | None:
    """data_feed の guard 通知。受付は generation が無ければ結果を約束しない互換本文。"""
    text = DATA_FEED_EVENT_TEXTS.get(state)
    heading = _DATA_FEED_HEADINGS.get(state)
    if state == "resume_requested":
        if type(generation) is not int:
            text, heading = DATA_FEED_LEGACY_REQUEST_TEXT, ("運用", "再開を要求しました")
        else:
            text = DATA_FEED_REQUEST_TEXT
    if text is None or heading is None:
        return None
    return _Notice(*heading, target="データの取得", detail=text)


# 決定の経路。`decided_by` は daemon が認証済みの主体から作った値
_DECISION_ROUTES = {"api:ops-bot": "Discord", "api:ops-web-write": "web",
                    "api:supervisor": "MCP", "api:approver": "afx ctl", "shell": "対話シェル",
                    "human_cli": "この機械の afx plugin の命令", "system_reconcile": "自動の収束"}
# 配備の変更の (済んだときの語, 終わっていないときの語)
_DEPLOY_ACTIONS = {"disabled": ("停止しました", "停止は未完です"),
                   "rolled_back": ("前の版に戻しました", "巻き戻しは未完です"),
                   "retired": ("旧式の配置を退避しました", "退避は未完です")}


def _route_suffix(event: dict) -> str:
    """決定の通知にだけ足す経路。`decided_by` は webhook へ出さない payload には無いので event から読む。"""
    fields = event["fields"]
    if event["code"] == "approval_state_changed":
        if fields.get("state") not in ("approved", "rejected"):
            return ""
    elif event["code"] != "plugin_deploy_changed":
        return ""
    decided_by = fields.get("decided_by")
    route = _DECISION_ROUTES.get(decided_by) if type(decided_by) is str else None
    return f" (経路: {route or '不明'})"


REQUEST_KIND_WORDS = {"strategy_stop": "戦略の停止", "policy_add": "取引方針の追加",
                      "policy_remove": "取引方針の削除", "policy_replace": "取引方針の書き換え",
                      "news_source_set": "ニュース源の切替",
                      "news_source_add": "ニュース源の追加", "settings_apply": "設定の反映"}
_REQUEST_EVENT_ENDINGS = {
    "waiting": "承認待ちです", "done": "実行しました", "failed": "実行に失敗しました",
    "rejected": "却下されました", "withdrawn": "取り下げられました",
    "expired": "期限切れになりました",
    "invalidated": "対象が変わったため、実行せず無効にしました",
    "unknown": "結果が不明です",
}
_UNKNOWN_RESULT_DETAIL = "対象の今の状態を確かめてください。"
# 終われば全部済んでいる種類。ほかは反映待ちや保護の未確認を残して終わることがある
REQUEST_COMPLETE_KINDS = frozenset({"strategy_stop", "news_source_set", "news_source_add"})
_PARTIAL_DETAIL = "反映まで済んだかは、依頼のカードか確認画面で確かめてください。"


def _request_event(payload: dict[str, object]) -> _Notice:
    state = _event_value(payload.get("state"))
    ending = _REQUEST_EVENT_ENDINGS.get(state)
    if ending is None:
        return _generic_event(payload)
    kind = _event_value(payload.get("kind"))
    detail = _UNKNOWN_RESULT_DETAIL if state == "unknown" else ""
    if state == "done" and kind not in REQUEST_COMPLETE_KINDS:
        ending = "変更しました" if kind in REQUEST_KIND_WORDS else "処理が終わりました"
        detail = _PARTIAL_DETAIL
    return _Notice("依頼", ending, number=f"#r{int(payload['ref'].split(':', 1)[1])}",
                   target=REQUEST_KIND_WORDS.get(kind, ""), detail=detail)


def _news_source_event(payload: dict[str, object]) -> _Notice:
    name = _event_value(payload.get("name"))
    number = "" if name else f"#{int(payload['ref'].split(':', 1)[1])}"
    target = escape_discord(name) if name else ""
    state, empty = _event_value(payload.get("state")), payload.get("empty")
    days = _event_integer(payload.get("days"), limit=18)
    line = _event_integer(payload.get("line_days"), limit=18)
    notice = functools.partial(_Notice, "ニュース", number=number, target=target)
    if state == "fresh":
        return notice("更新が戻りました")
    if state == "stale" and empty == 1 and days is not None:
        return notice("記事が届いていません",
                      detail=f"記事が 1 件も届かない状態が {days} 日続いています。")
    if state == "stale" and empty == 0 and days is not None and line is not None:
        return notice("更新が止まっています",
                      detail=f"最新の記事は {days} 日前、ふだんの線は {line} 日。"
                             "続けるか止めるかを決めてください。")
    return _generic_event(payload)


def _event_notice(payload: dict[str, object], plugin_name: str | None,
                  approval_id: int | None, *, integer_limit: int = 18) -> _Notice:
    code = payload["code"]
    if code == "news_source_freshness":
        return _news_source_event(payload)
    if code == "request_state_changed":
        return _request_event(payload)
    if code == "plugin_deploy_changed":
        words = _DEPLOY_ACTIONS.get(_event_value(payload.get("action")))
        name = plugin_name_or_none(payload.get("plugin"))
        if words is None or name is None:
            return _generic_event(payload)
        done = _event_value(payload.get("state")) == "done"
        what = words[0] if done else words[1]
        if payload.get("revoked") == 1:
            what += " (版も失効)"
        return _Notice("配備", what, target=escape_discord(name),
                       detail="" if done else "操作は未完です。`afx plugin versions` で確かめてください。")
    if code == "approval_state_changed":
        state = _event_value(payload.get("state"))
        name = plugin_name_or_none(plugin_name)
        kind = {"strategy": "戦略", "indicator": "指標"}.get(
            _event_value(payload.get("plugin_kind")), "plugin")
        notice = functools.partial(
            _Notice, "承認", number=f"#{payload['ref'].split(':', 1)[1]}",
            target=f"{kind} {escape_discord(name)}" if name else "")
        if _event_value(payload.get("decision_code")) == "revoke":
            return notice("承認が取り消されました (版の失効)")
        if _event_value(payload.get("candidate_origin")) == reevaluation_text.ORIGIN:
            told = _reevaluation_event(state, _event_value(payload.get("deploy_phase")), name,
                                       _event_value(payload.get("decision_code")))
            if told is not None:
                return notice(told[0], detail=told[1])
        endings = {"approved": "承認・配備しました", "rejected": "却下しました",
                   "expired": "期限切れになりました"}
        if state in endings:
            return notice(endings[state])
        return notice("状態が変わりました" + (f" ({escape_discord(state)})" if state else ""))
    if code == "job_state_changed":
        kind, state, reason = (_event_value(payload.get(key)) for key in ("job_kind", "state", "result_code"))
        if kind is None:
            return _generic_event(payload)
        if state == "done" and reason == "idle_runs":
            return _Notice("運用", "止めました", target="改善",
                           detail="backtest も提出も無い回が決めた回数続きました。")
        labels = {"failed": "失敗しました", "cancelled": "取り消されました", "shutdown": "停止で中断しました", "done": "完了しました", "queued": "受け付けられました", "running": "実行中です"}
        suffix = f" (理由 code: {escape_discord(reason)})" if reason else ""
        if kind == "request_decide" and state == "failed":
            # 変更できていて反映だけ待つ形も failed で終わるので、結果は言い切らない
            number = f"#r{-approval_id}" if approval_id is not None and is_request(approval_id) else ""
            return _Notice("運用", f"完了以外で終わりました{suffix}", number=number,
                           target="依頼の決定の処理",
                           detail="今の状態は依頼のカードか確認画面で確かめてください。")
        if approval_id is not None and state == "failed":
            return _Notice("運用", f"失敗しました{suffix}", number=f"#{approval_id}",
                           target="承認の配備ジョブ")
        what = labels.get(state, "状態が変わりました")
        if state in {"failed", "cancelled", "shutdown"}:
            what += suffix
        return _Notice("運用", what, target=f"ジョブ {escape_discord(kind)}")
    if code == "guard_state_changed":
        guard, state = _event_value(payload.get("guard_kind")), _event_value(payload.get("state"))
        if guard is None or state is None:
            return _generic_event(payload)
        if guard == "kill_switch" and state in {"latched", "released"}:
            category, what = (("警告", "作動しました") if state == "latched"
                              else ("回復", "解除されました"))
            generation = _event_integer(payload.get("generation"), limit=integer_limit)
            if generation is not None:
                what += f" (世代 {generation})"
            return _Notice(category, what, target="kill switch")
        if guard == "paper_dd" and state == "tripped":
            trip = _event_integer(payload.get("generation"), limit=_SQLITE_ID_DIGITS)
            if trip is not None and not 0 < int(trip) <= _SQLITE_ID_MAX:
                trip = None
            label = f"作動 #{trip}" if trip is not None else "作動"
            return _Notice("警告", f"作動を記録しました ({label})", target="paper の DD",
                           detail=PAPER_DD_TRIPPED_TEXT.format(label=label))
        if guard == "late_bar" and state == "uncertain":
            generation = payload.get("generation")
            number = f"#{generation}" if type(generation) is int and generation > 0 else ""
            return _Notice("警告", "後から届いた足が記録と合わないか、照合できません",
                           number=number, target="注文",
                           detail=(f"{f'注文 {number}' if number else '注文'}: "
                                   "後から届いた足が注文の記録と食い違うか、照合できませんでした。"
                                   "注文の記録は変えていません。この通知への操作は不要です。"))
        if guard == "data_feed":
            notice = _data_feed_event(state, payload.get("generation"))
            if notice is not None:
                return notice
        return _Notice("運用", f"状態が {escape_discord(state)} になりました",
                       target=f"ガード {escape_discord(guard)}")
    if code == "service_health_changed":
        component, health = _event_value(payload.get("component_code")), _event_value(payload.get("health_code"))
        if component == PAPER_ACCOUNT_RECORD_COMPONENT and health in PAPER_ACCOUNT_RECORD_TEXTS:
            return _Notice(*_PAPER_ACCOUNT_RECORD_HEADINGS[health], target="口座記録",
                           detail=PAPER_ACCOUNT_RECORD_TEXTS[health])
        if component == APP_STATE_COMPONENT and health in APP_STATE_TEXTS:
            return _Notice(*_APP_STATE_HEADINGS[health], target="状態ファイル",
                           detail=APP_STATE_TEXTS[health])
        if component is None or health is None:
            return _generic_event(payload)
        return _Notice(_HEALTH_CATEGORIES.get(health, "運用"),
                       f"健全性が {escape_discord(health)} になりました",
                       target=escape_discord(component))
    if code == "ops_request_terminal":
        endpoint, result = _event_value(payload.get("endpoint_code")), _event_value(payload.get("result_code"))
        if endpoint is None:
            return _generic_event(payload)
        return _Notice("運用", "終了しました" + (f" (結果 code: {escape_discord(result)})" if result else ""),
                       target=f"操作 {escape_discord(endpoint)}")
    return _generic_event(payload)


OPS_EVENT_SPECS = {
    "approval_state_changed": (True, _event_notice),
    "plugin_deploy_changed": (True, _event_notice),
    # 中身と決定はカードが持つ。ここは状態の知らせ (承認の通知と同じく mention が付く)
    "request_state_changed": (lambda payload: payload.get("state") in _REQUEST_EVENT_ENDINGS,
                              _event_notice),
    # 完了は知らせないが、空回りで止まった改善だけは知らせる
    "job_state_changed": (lambda payload: payload.get("state") in {"failed", "cancelled", "shutdown"}
                          or (payload.get("state"), payload.get("result_code")) == ("done", "idle_runs"),
                          _event_notice),
    "guard_state_changed": (True, _event_notice),
    "service_health_changed": (True, _event_notice),
    "ops_request_terminal": (False, _event_notice),
    "event_stream_health": (False, _event_notice),
    "news_source_freshness": (True, _event_notice),
}


# 改善通知の見出し。鍵は (result_code, reason_code)。専用の見出しを持つ対だけで、表に無い対は
# `IMPROVE_BASE_WORDS` の基本語に reason を括弧で添える。daemon 側の許可対と語を揃える
IMPROVE_HEADINGS = {
    ("submitted", None): "候補を提出しました",
    ("observation", None): "提出なし (agent の申告)",
    ("observation", "not_submitted"): "提出なし",
    ("observation", "demoted_recovered"): "提出なし (降格)",
    ("observation", "risk_gate_unsupported"): "提出なし (risk_gate は未対応)",
    ("observation", "duplicate_logic"): "見送り (既存候補と同じロジック)",
    ("observation", "duplicate_metrics"): "見送り (既存候補と同じ成績)",
    ("observation", "family_redirect"): "見送り (既存系統への誘導)",
    ("gate_failed", "unprofitable"): "床未達で見送り (unprofitable)",
    ("gate_failed", "not_improved"): "配備中の版を上回らず見送り",
    ("gate_failed", "same_name_contract_changed"): "見送り (同名更新の条件変更)",
    ("gate_failed", "history_not_ready"): "履歴条件のため提出を保留",
    ("report", None): "レポートを作成 (公開は未確認)",
    ("report", "duplicate_skipped"): "レポートを作成 (公開は未確認) (duplicate_skipped)",
}
IMPROVE_BASE_WORDS = {
    "submitted": "候補を提出しました",
    "observation": "提出なし",
    "gate_failed": "見送り",
    "failed": "失敗",
    "report": "レポートを作成 (公開は未確認)",
}
# report の公開の状態ごとの語。ここに無い状態は、公開を確かめられていないので上の語のまま
IMPROVE_REPORT_STATE_WORDS = {"published": "レポートを公開しました",
                              "prepared": "レポートの公開を準備中"}
IMPROVE_REPORT_FAILED_HEADING = "レポートの公開に失敗しました"
IMPROVE_UNKNOWN_HEADING = "終了"
IMPROVE_START_HEADING = "開始しました ({trigger})"
# 本文が入りきらないときの見出しの語。1 行の見出し (`[改善] 実施内容 #番号`) より長くしない
IMPROVE_SHORT_WORDS = {
    "候補を提出しました": "候補を提出",
    "レポートを公開しました": "レポートを公開",
    "レポートの公開に失敗しました": "レポートの公開に失敗",
    "レポートの公開を準備中": "公開準備中",
    "レポートを作成 (公開は未確認)": "公開は未確認",
    "開始しました": "開始",
}
IMPROVE_OBSERVATION_CHARS = 300


def wants_ops_event(payload: dict[str, object], ops_notices: str) -> bool:
    default, _template = OPS_EVENT_SPECS[payload["code"]]
    return ops_notices == "all" or (default(payload) if callable(default) else default)


def _event_build(payload: dict[str, object], plugin_name: str | None,
                 approval_id: int | None, *, integer_limit: int = 18) -> _Notice:
    _default, template = OPS_EVENT_SPECS[payload["code"]]
    return template(payload, plugin_name, approval_id, integer_limit=integer_limit)


_SQLITE_ID_MAX = 2**63 - 1
_SQLITE_ID_DIGITS = len(str(_SQLITE_ID_MAX))


def _event_integer(value: object, *, limit: int) -> str | None:
    if type(value) is not int or isinstance(value, bool):
        return None
    try:
        text = str(value)
    except ValueError:
        return None
    if re.fullmatch(r"[0-9]+", text) is None:
        return None
    return text if len(text) <= limit else None


def render_event(event: object, *, mention_role_id: int | None = None,
                 mention_user_ids: tuple[int, ...] = (), plugin_name: str | None = None,
                 approval_id: int | None = None) -> RenderedEvent:
    """完全検証済み event を固定 template の通知にする。"""
    payload = encode_event(event)
    route = _route_suffix(event)
    text = _event_build(payload, plugin_name, approval_id).text(route)
    if len(text) > BODY_CHARS:
        text = _generic_event(payload).text(route)
    mentions: list[str] = []
    if type(mention_role_id) is int:
        mentions.append(f"<@&{mention_role_id}>")
    mentions.extend(f"<@{user_id}>" for user_id in mention_user_ids if type(user_id) is int)
    return RenderedEvent(content=text, mentions=tuple(mentions))
