"""``afx_confirm`` の依頼 (``r12``): 確認画面の質問と、答えに応じた決定の送信。

対象・前後・影響・警告は運用 API の材料だけから固定の文にする。人やハーネスが書いた文
(``written``) は、どの画面・どの行でも書いた文と分かるようにし、装飾と mention を無効にする。
"""
from __future__ import annotations

import io
import logging
import re
import unicodedata
from collections.abc import Callable
from datetime import datetime
from difflib import SequenceMatcher
from urllib.parse import quote

from agentic_fx.cli_surface import _display_width
from agentic_fx.loops.approval_facts import display_text
from agentic_fx.plugin import loader

from . import client, redactor
from .mcp_confirm import (HOLD, INTERRUPTED, NARROW_COLUMNS, NO_SCREEN, NOT_SENT, REJECT,
                          UPDATE_NEEDED, WIDE_CHARS, Question, _oversize, _safe,
                          ask_screens, misreads, numbered, paginate, with_decision)

_log = logging.getLogger(__name__)

APPROVE_REQUEST = "承認して実行する"
UNKNOWN_RESULT = "結果不明です。`afx_request` の action=list で確かめてください"
# 理由と方針の本文は省けないので、承認の材料より多い画面を使う
MAX_REQUEST_SCREENS = 30
# 書いた文の 1 行の幅。80 桁の端末で折り返さない長さ
WRITTEN_COLUMNS = 66

KIND_WORDS = {"strategy_stop": "戦略の停止", "policy_add": "取引方針の追加",
              "policy_remove": "取引方針の削除", "policy_replace": "取引方針の書き換え",
              "news_source_set": "ニュース源の有効・無効",
              "news_source_add": "ニュース源の追加", "settings_apply": "設定の反映"}
# 最後の画面を Accept だけで承認にしてよい種類と、却下が「決めない」と違う効果を持つので
# 選択肢を残す種類 (停止を却下すると、週次の評価がしばらく提案しない)
ONE_STEP_KINDS = frozenset({"policy_add", "policy_remove", "policy_replace", "news_source_set",
                            "news_source_add", "settings_apply"})
CHOICE_KINDS = frozenset({"strategy_stop"})
STATE_WORDS = {"waiting": "待ち", "running": "実行中", "done": "完了", "failed": "失敗",
               "rejected": "却下", "withdrawn": "取下げ", "expired": "期限切れ",
               "invalidated": "無効", "unknown": "結果不明"}
_ORIGIN_WORDS = {"supervisor": "監理", "weekly": "週次の評価"}
_EFFECT_WORDS = {
    "stops_new_signals": "新しい signal を作らない",
    "discards_pending_signals": "待ちの signal を捨てる",
    "keeps_open_positions_with_sl_tp_and_expiry":
        "建玉は決済せず保護を続ける",
    "cancels_pending_limit_orders": "未約定の指値を取り消す (paper)",
    "starts_news_collection": "ニュース源の取得を始める",
    "stops_news_collection": "ニュース源の取得を止める",
    "changes_policy_of_every_mission": "すべての取引判断と改善の方針が変わる",
}
# 同じ語でも、足す源には「次の収集から」と何の材料になるかを言う
_ADD_EFFECT_WORDS = {
    "starts_news_collection": "次の収集から使う。取引判断と改善の材料になる"}
_COUNT_EFFECTS = {"open_positions": "建玉 {} 件",
                  "pending_limit_orders": "未約定の指値 {} 件"}
_COUNT_WARNINGS = {"policies_not_delivered": "方針が長く、{} 件が全部は渡らなくなります",
                   "orders_of_unknown_source":
                   "出所の分からない注文が {} 件あり、この戦略のものか分かりません"}
_UNREADABLE_WORDS = {"target": "対象の今の状態", "orders": "注文の件数",
                     "policy_text": "方針の本文 (鍵のように見える部分があります)",
                     "policy_before": "前の方針の本文 (鍵のように見える部分があります)",
                   "changes": "変わる項目の値 (鍵を含みうるので出せません)",
                   "improve_state": "改善の今の状態", "next_improve": "次の改善の時刻",
                   "url": "URL", "omitted_for_channel": "URL (この画面には出ません)"}
_WRITTEN_LABELS = {"policy_text": "方針", "reason": "理由"}
_HEADLINE_LABELS = ("headline_1", "headline_2", "headline_3")
_NEWS_FETCHERS = ("feed", "web")
_MAX_URL_CHARS = 2048
UNSHOWABLE_HEADLINE = "表示できない見出し"
# 名前と host は形を確かめてそのまま見せる (伏せ字を通すと、どこから取るのかが消える)
_SOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_HOST_NAME = re.compile(r"[A-Za-z0-9._-]{1,253}")
_OUTCOME_WORDS = {
    "applied_protected": "設定を反映し、保護が正常に動いていることを確かめました",
    "applied_unverified": "設定を反映しましたが、保護は確認できていません",
    "file_changed": "設定 file が承認の後に変わったので、反映していません",
    "improve_wait_timeout": "改善が時間内に終わらなかったので、反映していません",
    "trade_wait_timeout": "取引判断が時間内に終わらなかったので、反映していません",
    "model_check_failed": "モデルの動作確認に通らなかったので、反映していません",
    "exchange_failed": "設定 file を入れ替えられなかったので、反映していません",
    "unit_not_restarting": "unit の再起動の設定が足りないので、反映していません",
    "stopped_before_apply": "反映の前に afx が止まったので、反映していません",
    "internal_error": "内部の失敗で反映できませんでした",
    "start_failed": "反映した設定で起動できなかったので、反映していません",
    "outcome_unknown": "反映できたか確かめられません",
    "applied": "反映しました",
    "applied_file_pending": "変更しましたが、方針の file にはまだ反映できていません。"
                            "自動でやり直します",
    "expired": "期限を過ぎたので、実行していません",
    "disabled": "戦略を停止しました", "rejected": "却下しました",
    "target_changed": "対象が変わっていたので、実行していません",
    "blocked": "別の配備の操作が残っていて、実行できません",
    "needs_retry": "配備の後始末が要ります", "foreign": "別の操作と食い違いました",
    "incomplete": "操作が途中です", "no_record": "実行の記録がありません",
    "error": "実行中にエラーになりました", "already_disabled": "すでに停止しています",
    "dependents_blocked": "この plugin を使う戦略があるので停止できません",
}
# 受け付けた後、何も変えずに断ったときの job の語
_NOT_RUN = {
    "payload_changed": "見せた後に内容が変わりました",
    "plugin_busy": "対象の plugin が別の操作中です",
    "invalid_state": "今の状態では実行できません",
    "unavailable": "daemon が停止中か混雑しています",
    "not_found": "依頼がありません",
}
BAD_MATERIAL = "材料を読めません"
UNREADABLE = "読めない材料があります"
REDACTED_TEXT = "伏せ字にした所があります"
TOO_LONG = f"材料が {MAX_REQUEST_SCREENS} 画面を超えます"
UNSHOWABLE_TEXT = "そのまま表示できない字があります"
NOT_OFFERED = "afx が承認を受け付けない状態です"
# 承認を確認画面に限る依頼 (Discord は却下だけ)
_SCREEN_ONLY_KINDS = frozenset({"news_source_add", "settings_apply"})
NO_SCREEN_APPROVAL = ("このハーネスは確認画面に対応していません。この依頼を承認できるのは確認画面の"
                      "あるハーネスだけです (Discord は却下だけ)。対応するハーネスで決めるよう"
                      "利用者に伝えてください。" + NOT_SENT)
ACCEPTED_APPLY = ("受け付けた。改善が終わるのを待ってから再起動する。"
                  "結果は `afx_health` か `afx_request` の一覧で見る")
STILL_RUNNING = "実行中です。結果は `afx_request` の一覧で確かめてください"

# 影響は短い組に分け、前の画面の空きにも入るようにする
_EFFECT_COLUMNS = 70
# 設定の前と後が識別子や数だけなら、1 画面に入る限り分けない。空白や日本語を含む値は、
# 折り返した先が別の行に見えないよう短く分ける
_CHANGE_COLUMNS = NARROW_COLUMNS - 16

_SETTINGS_EFFECTS = {
    "restarts_afx": "afx を再起動",
    "protection_pause_seconds=40": "保護は約 40 秒止まる",
    "waits_for_improve": "この改善が終わってから再起動する",
    "ends_improve_repeat_after_run": "改善の繰り返しは今の回で終わる。残りは再開を頼む",
    "checks_model_before_apply": "承認後にモデルを確かめ、通れば反映",
}
_SETTINGS_COUNTS = {"open_positions": "建玉 {} 件"}
_SETTINGS_WARNINGS = {
    "no_failure_alert": "起動できなかったときに知らせが届かない",
    "includes_direct_edits": "file を直接編集した未反映の変更も一緒に反映する",
}
_ROLE_WORDS = {"trade": "取引判断", "improve": "改善"}
# 一覧で有無を確かめられなかった理由
_LISTED_REASONS = {
    "no_catalogue": "この backend は一覧を使わない",
    "truncated": "一覧が途中で切れている",
    "model_list_unavailable": "一覧を取れない",
    "model_not_found": "一覧が空",
    "connect_error": "一覧の取得先に接続できない",
    "auth_unsupported": "一覧の取得に認証が要る",
}
# 語の中の ``_`` は装飾にならないので、項目名やモデル名のまま見せる
_INNER_UNDERSCORE = re.compile(r"(?<=[A-Za-z0-9])_(?=[A-Za-z0-9])")
# モデル名・項目名・時刻などの形。伏せ字の部品はこれを hostname や token と取り違える
_SETTINGS_NAME = re.compile(r"[A-Za-z0-9._:/@+-]{1,128}")

_HEX64 = re.compile(r"[0-9a-f]{64}")
_COUNT = re.compile(r"([a-z_]+)=([0-9]{1,9})")
_DECIDE_PATH = re.compile(r"/v1/requests/[0-9]+/decide")
# 装飾・mention・引用符は、見た目の近い字に替える
_PLAIN = str.maketrans({"*": "＊", "_": "＿", "~": "～", "`": "'", "|": "｜", "<": "＜",
                        ">": "＞", "#": "＃", "[": "［", "]": "］", "@": "＠", "\\": "＼",
                        "「": "『", "」": "』"})


def label(number: int) -> str:
    return f"r{number}"


def has_key(text: str) -> bool:
    """知られた形の鍵を含むか。全角などで書いた形も見る。"""
    return redactor.has_known_key(unicodedata.normalize("NFKC", text))


def is_settings_name(value: object) -> bool:
    """伏せ字に通さずに出してよい設定の名前か。"""
    return (isinstance(value, str) and _SETTINGS_NAME.fullmatch(value) is not None
            and not has_key(value))


def _plain(text: str) -> str:
    """伏せ字を通してから記号を替える (先に替えると、伏せ字の正規化で元に戻る)。"""
    return _safe(text, redactor.redact_strict).translate(_PLAIN)


# ------------------------------------------------------------ materials

class _Material:
    def __init__(self) -> None:
        self.items: list[tuple[str, bool | str]] = []
        self.blockers: list[str] = []

    def add(self, line: str) -> None:
        self.items.append((line, False))

    def block(self, reason: str) -> None:
        if reason not in self.blockers:
            self.blockers.append(reason)

    def _marked(self, head: str, text: str, columns: int = WRITTEN_COLUMNS) -> None:
        """1 行を短く分け、どの行にも頭の印と閉じの引用符を付ける。"""
        room = columns - _display_width(head + "」")
        line, used = "", 0
        for ch in text:
            width = _display_width(ch)
            if used + width > room:
                self.items.append((head + line + "」", head))
                line, used = "", 0
            line += ch
            used += width
        self.items.append((head + line + "」", head))

    def url(self, value: object) -> None:
        """追加する源の URL の全体。伏せ字や記号の置き換えはせず、見えない字と URL に
        書けない字だけを % の形で見せる。"""
        if not isinstance(value, str) or not value or len(value) > _MAX_URL_CHARS:
            self.block(BAD_MATERIAL)
            return
        self._marked("URL「", "".join(
            ch if "!" <= ch <= "~" and ch not in '"<>\\^`{|}'
            else quote(ch, safe="", errors="replace") for ch in value))

    def headline(self, value: object) -> None:
        """外部の見出し。伏せる部分があれば、承認を止めずに見出しを差し替える。"""
        if not isinstance(value, str) or not value or _oversize(value):
            self.block(BAD_MATERIAL)
            return
        text = _plain(value)
        if redactor.REDACTED.translate(_PLAIN) in text and redactor.REDACTED not in value:
            text = UNSHOWABLE_HEADLINE
        self._marked("外部の文(見出し)「", text)

    def written(self, title: str, value: object) -> None:
        """人やハーネスの書いた文。短い行に分け、どの行にも印を付ける。"""
        head = f"書いた文({title})「"
        if not isinstance(value, str) or not value or _oversize(value):
            self.block(BAD_MATERIAL)
            return
        text = _plain(value)
        if redactor.REDACTED.translate(_PLAIN) in text and redactor.REDACTED not in value:
            self.block(REDACTED_TEXT)
        self._marked(head, text)

    def _joined(self, head: str, *parts: str, columns: int = WRITTEN_COLUMNS) -> None:
        """1 行に入らなければ区切りごとに行を分け、名前が途中で切れないようにする。"""
        line = ""
        for part in filter(None, parts):
            if line and _display_width(head + line + part + "」") > columns:
                self._marked(head, line, columns)
                line = ""
            line += part
        self._marked(head, line, columns)

    def exact(self, value: object) -> str:
        """設定の項目名と値。実際と違う字になるか鍵を含むものは、見せずに承認を止める。
        設定の差は接続先や長い名前を含むので、高エントロピーなどの伏せ字は掛けない。"""
        if value is None:
            return "なし"
        if not isinstance(value, str) or not value or _oversize(value):
            self.block(BAD_MATERIAL)
            return "読めない値"
        if _safe(value, str) != value:
            self.block(UNSHOWABLE_TEXT)
            return "表示できない値"
        if has_key(value):
            self.block(REDACTED_TEXT)
            return redactor.REDACTED.translate(_PLAIN)
        return "_".join(part.translate(_PLAIN) for part in _INNER_UNDERSCORE.split(value))


def _word_line(word: object, plain: dict, counted: dict) -> str | None:
    if not isinstance(word, str):
        return None
    if word in plain:
        return plain[word]
    found = _COUNT.fullmatch(word)
    if found is not None and found[1] in counted:
        return counted[found[1]].format(int(found[2]))
    return None


def _target_lines(kind: str, detail: dict) -> list[str] | None:
    """対象と前後の行。形が違えば None。"""
    target, before, after = (detail.get(k) for k in ("target", "before", "after"))
    if not all(isinstance(v, dict) for v in (target, before, after)):
        return None
    if kind == "strategy_stop":
        name, digest = target.get("name"), target.get("content_hash")
        if not (isinstance(name, str) and loader.is_canonical_plugin_name(name)
                and isinstance(digest, str) and _HEX64.fullmatch(digest)
                and before.get("deployed") is True and after.get("deployed") is False):
            return None
        return [f"対象: 戦略 {redactor.redact_identifier(name)} (内容 {digest[:12]})",
                "変更前: 配備中 → 変更後: 停止"]
    if kind == "news_source_set":
        number, name, enabled = (target.get(k) for k in ("source_id", "name", "enabled"))
        if not (type(number) is int and isinstance(name, str) and name and not _oversize(name)
                and type(enabled) is bool and before.get("enabled") is (not enabled)
                and after.get("enabled") is enabled):
            return None
        word = {True: "有効", False: "無効"}
        return [f"対象: ニュース源 {number} 名前「{_plain(name)}」",
                f"変更前: {word[not enabled]} → 変更後: {word[enabled]}"]
    if kind == "news_source_add":
        return _new_source_lines(detail, target, before, after)
    if kind == "policy_replace":
        number, old, new = target.get("policy_id"), before.get("chars"), after.get("chars")
        if not all(type(v) is int and v > 0 for v in (number, old, new)):
            return None
        return [f"対象: 取引方針 {number} を書き換え ({old} 字 → {new} 字)"]
    if kind not in ("policy_add", "policy_remove"):
        return None
    old, new = before.get("policies"), after.get("policies")
    if type(old) is not int or type(new) is not int:
        return None
    if kind == "policy_add":
        head = "対象: 取引方針に 1 件を追加"
    elif kind == "policy_remove" and type(target.get("policy_id")) is int:
        head = f"対象: 取引方針 {target['policy_id']} を削除"
    else:
        return None
    return [head, f"変更前: 方針 {old} 件 → 変更後: {new} 件"]


def _new_source_lines(detail: dict, target: dict, before: dict, after: dict
                      ) -> list[str] | None:
    name, fetcher, host, final = (target.get(k) for k in ("name", "fetcher", "host",
                                                          "final_host"))
    checked = detail.get("checked")
    if not (isinstance(name, str) and _SOURCE_NAME.fullmatch(name)
            and all(isinstance(v, str) and _HOST_NAME.fullmatch(v) for v in (host, final))
            and fetcher in _NEWS_FETCHERS and before.get("exists") is False
            and after.get("enabled") is True and isinstance(checked, dict)):
        return None
    articles, with_body = checked.get("articles"), checked.get("with_body")
    if type(articles) is not int or type(with_body) is not int:
        return None

    lines = [f"対象: ニュース源「{name}」(取得方式 {fetcher}) を有効で追加"]
    if "xn--" in host:
        # 似た字の host 名を見分けられるよう、実際に接続する形も出す
        lines.append(f"接続先の host: {host}")
    if final != host:
        lines.append(f"転送先の host: {final}")
    return lines + [
        f"取得できた記事 {articles} 件 (本文あり {with_body} 件)、"
        f"最新 {_time(detail, checked.get('latest'))}"]


_SHOWN_TIME = re.compile(r"\d{4}-(\d{2})-(\d{2}) (\d{2}:\d{2}):\d{2} (.+)")


def _time(detail: dict, value: object) -> str:
    try:
        datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return "不明"
    return client._when(value, client._tz_of(detail))

def _settings_changes(material: _Material, detail: dict) -> None:
    changes = detail.get("changes")
    if not isinstance(changes, list) or not changes:
        material.block(BAD_MATERIAL)
        return
    rows = [row for row in changes
            if isinstance(row, dict) and {"path", "old", "new"} <= set(row)
            and isinstance(row["path"], str) and type(row.get("financial")) is bool]
    if len(rows) != len(changes):
        material.block(BAD_MATERIAL)
    financial = [row for row in rows if row["financial"]]
    others = [row for row in rows if not row["financial"]]
    for heading, group in (("資金と取引に関わる項目", financial), ("その他の項目", others)):
        if not group:
            continue
        if financial:
            material.add(heading)             # 資金の項目があるときだけ、境目を示す
        for row in group:
            path, old, new = (material.exact(row[key]) for key in ("path", "old", "new"))
            plain = all(value == "なし" or all("!" <= ch <= "~" for ch in value)
                        for value in (old, new))
            material._joined("項目「", f"{path}: ", f"{old} → ", new,
                             columns=_CHANGE_COLUMNS if plain else WRITTEN_COLUMNS)


def _model_line(material: _Material, row: object) -> tuple[str, ...] | None:
    """モデル 1 件の行の区切り。形か語が違えば None。"""
    keys = {"role", "backend", "model", "cli_version", "listed", "listed_reason"}
    if not isinstance(row, dict) or not keys <= set(row):
        return None
    role, listed, reason = row["role"], row["listed"], row["listed_reason"]
    if not (isinstance(role, str) and role in _ROLE_WORDS and isinstance(reason, str)):
        return None
    if listed == "available" and not reason:
        found = ""
    elif listed == "unknown" and reason in _LISTED_REASONS:
        found = f"一覧では確かめられない: {_LISTED_REASONS[reason]}"
    else:
        return None
    backend, model = material.exact(row["backend"]), material.exact(row["model"])
    version = row["cli_version"]
    version = "" if version is None else f" (CLI の版 {material.exact(version)})"
    return f"{_ROLE_WORDS[role]}: {backend} の ", model, version, f"、{found}" if found else ""


def _settings_models(material: _Material, detail: dict) -> None:
    models, effects = detail.get("models"), detail.get("effects")
    if not isinstance(models, list):
        material.block(BAD_MATERIAL)
        return
    for row in models:
        line = _model_line(material, row)
        if line is None:
            material.block(BAD_MATERIAL)
        else:
            material._joined("モデル「", *line)
    if models and not (isinstance(effects, list) and "checks_model_before_apply" in effects):
        material.block(BAD_MATERIAL)


def _settings_effect(detail: dict, word: object) -> str | None:
    if isinstance(word, str) and word.startswith("next_improve_at="):
        when = _time(detail, word.removeprefix("next_improve_at="))
        return None if when == "不明" else f"次に改善が始まる時刻 {when} (過ぎていれば再起動の直後)"
    return _word_line(word, _SETTINGS_EFFECTS, _SETTINGS_COUNTS)


def _settings_required(material: _Material, detail: dict) -> None:
    """再起動・建玉の件数・保護の止まる時間が無ければ、承認させない。"""
    words = detail.get("effects")
    words = [w for w in words if isinstance(w, str)] if isinstance(words, list) else []
    if not ({"restarts_afx", "protection_pause_seconds=40"} <= set(words)
            and any(w.startswith("open_positions=") for w in words)):
        material.block(BAD_MATERIAL)


def _policy_excerpt(before: str, after: str) -> tuple[str, str]:
    """共通部分の周りを残し、位置が曖昧なら全文にする。"""
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while (end < min(len(before) - start, len(after) - start)
           and before[-end - 1] == after[-end - 1]):
        end += 1
    left = max(0, start - 10)
    right = min(len(before), len(before) - end + 10)
    while left and unicodedata.combining(before[left]):
        left -= 1
    while right < len(before) and unicodedata.combining(before[right]):
        right += 1
    after_right = min(len(after), len(after) - end + right - (len(before) - end))
    sample = after[left:after_right]
    first = after.find(sample)
    if (left == 0 and right == len(before)) or after.find(sample, first + 1) >= 0:
        return "前の全文", before
    return "前の変わる所", before[left:right]


def _similar_difference(before: str, after: str) -> bool:
    """表示が重なる異なる字を検査する。"""
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    while start and ((start < len(before) and unicodedata.combining(before[start]))
                     or (start < len(after) and unicodedata.combining(after[start]))):
        start -= 1
    end = 0
    while (end < min(len(before) - start, len(after) - start)
           and before[-end - 1] == after[-end - 1]):
        end += 1
    while end and (unicodedata.combining(before[len(before) - end])
                   or unicodedata.combining(after[len(after) - end])):
        end -= 1
    before = before[start:len(before) - end if end else None]
    after = after[start:len(after) - end if end else None]

    def parts(text: str) -> list[str]:
        result: list[str] = []
        for ch in text:
            if result and unicodedata.combining(ch):
                result[-1] += ch
            else:
                result.append(ch)
        return result
    old, new = parts(before), parts(after)
    cache = {ch: (" " if ch.isspace() else _plain(ch)) for ch in set(old + new)}
    old_shown, new_shown = [cache[ch] for ch in old], [cache[ch] for ch in new]
    variants: dict[str, set[str]] = {}
    for original, shown in cache.items():
        variants.setdefault(shown, set()).add(original)
    possible = {shown for shown in set(old_shown) & set(new_shown)
                if len(variants[shown]) > 1}
    if not possible:
        return False
    matcher = SequenceMatcher(None, old_shown, new_shown)
    for a, b, size in matcher.get_matching_blocks():
        if any(old[a + i] != new[b + i] for i in range(size)):
            return True
    # 頻出する字を比較から省いたときは、見落とすより承認を止める。
    return any(shown in matcher.bpopular for shown in possible)


def _materials(number: int, detail: dict) -> tuple[_Material, str]:
    material = _Material()
    kind = detail.get("kind")
    kind = kind if isinstance(kind, str) and kind in KIND_WORDS else None
    title = KIND_WORDS.get(kind, "種類不明")
    raw_origin = detail.get("origin")
    origin = _ORIGIN_WORDS.get(raw_origin, "不明") if isinstance(raw_origin, str) else "不明"
    suffix = "" if origin == "監理" else (" (週次の評価が提案)" if origin == "週次の評価" else " (作成元: 不明)")
    material.add(f"依頼 {label(number)} {title}{suffix}")
    settings = kind == "settings_apply"
    if settings:
        _settings_changes(material, detail)
        _settings_required(material, detail)
        lines = []
    else:
        lines = None if kind is None else _target_lines(kind, detail)
    if lines is None or detail.get("id") != number:
        material.block(BAD_MATERIAL)
    for line in lines or ():
        material.add(line)
    after_target = len(material.items)
    effect_words = ({**_EFFECT_WORDS, **_ADD_EFFECT_WORDS} if kind == "news_source_add"
                    else _EFFECT_WORDS)
    for key, head, plain, counted in (("effects", "影響", effect_words, _COUNT_EFFECTS),
                                      ("warnings", "警告",
                                       _SETTINGS_WARNINGS if settings else {}, _COUNT_WARNINGS)):
        if settings and key == "warnings":
            _settings_models(material, detail)
        words = detail.get(key)
        if not isinstance(words, list):
            material.block(BAD_MATERIAL)
            continue
        effect_lines = []
        for word in words:
            line = (_settings_effect(detail, word) if settings and key == "effects"
                    else _word_line(word, plain, counted))
            if line is None:
                material.block(BAD_MATERIAL)
                line = "この版が知らない語 " + _plain(display_text(word, 80))
            if key == "effects":
                effect_lines.append(line)
            else:
                material.add(f"{head}: {line}")
        if effect_lines:
            group = ""
            for line in effect_lines:
                joined = group + ("、" if group else "") + line
                if group and _display_width("影響: " + joined) > _EFFECT_COLUMNS:
                    material.add("影響: " + group)
                    group = line
                else:
                    group = joined
            material.add("影響: " + group)
    unreadable = detail.get("unreadable")
    if not isinstance(unreadable, list):
        material.block(BAD_MATERIAL)
    elif unreadable:
        material.block(UNREADABLE)
        material.add("読めない: " + "、".join(
            _UNREADABLE_WORDS.get(word, "不明な項目") if isinstance(word, str) else "不明な項目"
            for word in unreadable))
    written = detail.get("written")
    rows = written if isinstance(written, list) else []
    found = {}
    labels = {*_WRITTEN_LABELS}
    if kind == "policy_replace":
        labels.add("policy_before")
    if kind == "news_source_add":
        labels |= {"url", *_HEADLINE_LABELS}
    for row in rows:
        key = row.get("label") if isinstance(row, dict) else None
        if isinstance(key, str) and key in labels and key not in found:
            found[key] = row.get("text")
        else:
            material.block(BAD_MATERIAL)
    needed = {"reason"} | ({"policy_text"} if kind in ("policy_add", "policy_remove") else set())
    if kind == "policy_replace":
        needed |= {"policy_before", "policy_text"}
    if kind == "news_source_add":
        needed |= {"url"}
    if not needed <= set(found):
        material.block(BAD_MATERIAL)
    if "url" in found:
        # 決めるときに最も要るので、対象のすぐ後に置く
        rest = material.items[after_target:]
        del material.items[after_target:]
        material.url(found["url"])
        material.items += rest
    for key in _HEADLINE_LABELS:
        if key in found:
            material.headline(found[key])
    if kind == "policy_replace":
        before, after = found.get("policy_before"), found.get("policy_text")
        if isinstance(before, str) and isinstance(after, str):
            if not before or not after or _oversize(before) or _oversize(after):
                material.block(BAD_MATERIAL)
            old_count, new_count = detail.get("before"), detail.get("after")
            if (not isinstance(old_count, dict) or old_count.get("chars") != len(before)
                    or not isinstance(new_count, dict) or new_count.get("chars") != len(after)):
                material.block(BAD_MATERIAL)
            if any(redactor.REDACTED.translate(_PLAIN) in _plain(value)
                   and redactor.REDACTED not in value for value in (before, after)):
                material.block(REDACTED_TEXT)
            if misreads(before) or misreads(after):
                material.block(UNSHOWABLE_TEXT)
            if _similar_difference(before, after):
                material.block("画面では同じに見える字の違いがあります")
            heading, excerpt = _policy_excerpt(before, after)
            material.written(heading, excerpt)
            material.written("後の全文", after)
        else:
            material.block(BAD_MATERIAL)
        if "reason" in found:
            material.written("理由", found["reason"])
    else:
        for key in _WRITTEN_LABELS:
            if key in found:
                material.written(_WRITTEN_LABELS[key], found[key])
    body = found.get("policy_text")
    if kind == "policy_add" and isinstance(body, str) and misreads(body):
        material.block(UNSHOWABLE_TEXT)       # 画面と保存される方針が食い違う
    if kind == "news_source_add":
        checked = detail.get("checked")
        at = checked.get("at") if isinstance(checked, dict) else None
        material.add(f"取得を確かめた時刻 {_short_time(detail, at)}")
    material.add(_expires(detail))
    return material, title


def _expires(detail: dict) -> str:
    expires = detail.get("expires_at")
    if not isinstance(expires, str):
        return "期限 なし"
    return "期限 " + _short_time(detail, expires)


def _short_time(detail: dict, value: object) -> str:
    """利用者の時刻で月日と時分だけ。時差が 0 のときは、地元の時刻と取り違えないよう UTC と書く。"""
    shown = _time(detail, value)
    matched = _SHOWN_TIME.fullmatch(shown)
    if matched is None:
        return shown
    month, day, clock, zone = matched.groups()
    return f"{month}/{day} {clock}" + (" UTC" if zone == "+00:00" else "")


def build_question(number: int, detail: dict, *, wide: bool, one_step: bool = False) -> Question:
    material, title = _materials(number, detail)
    limit, measure = (WIDE_CHARS, len) if wide else (NARROW_COLUMNS, _display_width)

    def pages() -> list[str]:
        items = list(material.items)
        if material.blockers:
            items.insert(1, ("承認は選べません: " + "、".join(material.blockers), False))
        return paginate(items, limit, measure)

    offered = detail.get("choices")
    offered = offered if isinstance(offered, list) else []
    if "approve" not in offered and not material.blockers:
        material.block(NOT_OFFERED)
    screens = pages()
    if len(screens) > MAX_REQUEST_SCREENS:
        material.block(TOO_LONG)
        screens = pages()
    choices = [HOLD]
    if "reject" in offered:
        choices.append(REJECT)
    if "approve" in offered and not material.blockers:
        choices.append(APPROVE_REQUEST)
    kind = detail.get("kind")
    empty_final = (one_step and isinstance(kind, str) and kind in ONE_STEP_KINDS
                   and detail.get("origin") == "supervisor"
                   and APPROVE_REQUEST in choices and REJECT in choices)
    last = (f"Accept で {label(number)} を承認" if empty_final
            else f"依頼 {label(number)} をどうしますか")
    if APPROVE_REQUEST not in choices:
        last += " (承認は選べません)"
    # 欄のある画面の問いと同じ幅にして、画面を増やさない
    alone = "Acceptで承認" if empty_final else "どうしますか"
    return Question(numbered(with_decision(screens, last, limit, measure, alone=alone)),
                    tuple(choices), "", empty_final, one_step)


# ------------------------------------------------------------ decision

class _Runner(client.Runner):
    """`afx ctl` と同じ job の待ち方を使う。"""

    def __init__(self, api: client.ApiClient) -> None:
        super().__init__(api, stdin=io.StringIO(), stdout=io.StringIO(), stderr=io.StringIO())


def outcome_text(state: object, result: object) -> str:
    outcome = result.get("outcome") if isinstance(result, dict) else None
    status = result.get("status") if isinstance(result, dict) else None
    happened = _OUTCOME_WORDS.get(outcome) if isinstance(outcome, str) else None
    if outcome is None and status == "running":
        happened = "反映の途中です"
    happened = happened or f"結果の語 {display_text(outcome, 40)}"
    now = STATE_WORDS.get(status) if isinstance(status, str) else None
    return f"{happened} (依頼の状態: {now or display_text(status, 40)})"


def send_decision(api: client.ApiClient, number: int, decision: str,
                  digest: str) -> tuple[bool | None, str]:
    """決定を 1 回だけ送って結果を待つ。戻り値の 1 つ目は、受け付けられた (True)・
    受け付けられていない (False)・分からない (None)。"""
    if decision not in ("approve", "reject"):
        raise ValueError("not a decision")
    path = f"/v1/requests/{number}/decide"
    if _DECIDE_PATH.fullmatch(path) is None:
        raise ValueError("not a decision path")
    try:
        # 応答を失っても送り直さない
        reply = api.request("POST", path, body={"decision": decision, "digest": digest},
                            idempotent=False)
    except client.ClientError as exc:
        if exc.message == client.MESSAGES["forbidden"]:
            return False, "この鍵には決定の権限がありません。" + UPDATE_NEEDED
        if exc.rc == client.RC_UNREACHABLE and exc.message not in (
                client.MESSAGES["lost"], client.MESSAGES["unavailable"]):
            return False, "daemon に送れませんでした"
        return None, UNKNOWN_RESULT
    except Exception:  # noqa: BLE001 - 送った後かもしれないので「送っていない」と言わない
        _log.warning("request decision failed", exc_info=True)
        return None, UNKNOWN_RESULT
    if reply.data is None:
        if reply.code == "outcome_unknown":
            return None, UNKNOWN_RESULT
        return False, client.error_text(reply.code)
    try:
        job = _Runner(api)._poll(reply.data, decision)
    except Exception:  # noqa: BLE001
        _log.warning("request decision result unavailable", exc_info=True)
        return None, UNKNOWN_RESULT
    if job is None:
        return None, UNKNOWN_RESULT
    result, code = job.get("result"), job.get("result_code")
    if code == "already_decided":
        # このときの result は、先に決めた側の結果
        before = outcome_text(job.get("state"), result) if isinstance(result, dict) else None
        tail = "" if before is None else f"。その結果: {before}"
        return True, f"先に別の経路で決まっていて、今回の答えは使っていません{tail}"
    # 設定の反映は、結果が出る前に「実行中」で返る
    if (decision == "approve" and isinstance(result, dict) and result.get("status") == "running"
            and result.get("outcome") is None):
        return True, ACCEPTED_APPLY
    if isinstance(result, dict) and "outcome" in result:
        return True, outcome_text(job.get("state"), result)
    if job.get("state") == "failed" and isinstance(code, str) and code in _NOT_RUN:
        return True, f"依頼は実行していません: {_NOT_RUN[code]} ({code})"
    return None, UNKNOWN_RESULT


# ------------------------------------------------------------ flow

def confirm(number: int, *, read: Callable[[], dict],
            decide: Callable[[int, str, str], tuple[bool | None, str]], channel) -> dict:
    """``mcp_confirm.confirm`` の依頼の版。``read`` は確認の材料を読む。"""
    def out(message: str, sent: bool | None = False, **extra) -> dict:
        return {"id": label(number), "sent": sent, "message": message, **extra}

    def not_sent(why: str, **extra) -> dict:
        return out(f"{why}。{NOT_SENT}", **extra)

    detail = read()
    state = detail.get("state")
    if state != "waiting":
        return not_sent("この依頼は待ちではありません (決定済みなど)", status=display_text(state))
    if not channel.elicits:
        if detail.get("kind") in _SCREEN_ONLY_KINDS:
            return out(NO_SCREEN_APPROVAL, status=state)
        return out(NO_SCREEN.replace("か端末 (`afx ctl`) ", " "), status=state)
    digest = detail.get("digest")
    if not (isinstance(digest, str) and _HEX64.fullmatch(digest)):
        return not_sent("daemon が依頼の材料を返しません (" + UPDATE_NEEDED + ")")
    question = build_question(number, detail, wide=channel.wide, one_step=channel.one_step)
    if len(question.choices) == 1:
        return not_sent("選べる答えがありません")
    if channel.interrupted():
        return not_sent(INTERRUPTED)
    decision, why = ask_screens(question, channel)
    if why is not None:
        return not_sent(why)

    again = read()
    if again.get("state") != "waiting":
        return not_sent("先に決定済みになりました", status=display_text(again.get("state")))
    if (again.get("digest") != digest
            or build_question(number, again, wide=channel.wide,
                              one_step=channel.one_step) != question):
        return not_sent("見せた後に内容が変わりました")
    if channel.interrupted():
        return not_sent(INTERRUPTED)

    sent, message = decide(number, "approve" if decision == APPROVE_REQUEST else "reject",
                           digest)
    if message == ACCEPTED_APPLY and detail.get("kind") != "settings_apply":
        message = STILL_RUNNING
    if sent is not None:
        return out(message if sent else f"{message}。{NOT_SENT}", sent)
    try:
        current = read().get("state")
    except Exception:  # noqa: BLE001 - 状態も読めなければ結果不明のまま返す
        current = None
    if current is not None and current != "waiting":
        return out("送信の結果は受け取れませんでした。依頼は待ちではなくなっています", None,
                   status=display_text(current))
    return out(UNKNOWN_RESULT, None)
