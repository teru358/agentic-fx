"""依頼のカードの本文、選べる答え、正本の読み取り。

承認と依頼で違うのはここと決定の送り方だけで、投稿・編集・確認・再起動の突き合わせは
承認のカードと同じものを使う。
"""
from __future__ import annotations

from dataclasses import dataclass

from afx_ops.api_client import Reply
from afx_ops.display_zone import zone_of

from . import render
from .state import ApprovalRecord
from .types import is_request

STATE_WORDS = {"waiting": "承認待ち", "running": "実行中", "done": "実行済み", "failed": "失敗",
               "rejected": "却下", "withdrawn": "取下げ", "expired": "期限切れ",
               "invalidated": "無効 (対象が変わった)", "unknown": "結果不明"}
FINAL_STATES = frozenset(STATE_WORDS) - {"waiting", "running"}
_ORIGINS = {"supervisor": "監理", "weekly": "週次の評価"}
_VIAS = {"discord": "Discord", "mcp": "MCP"}
FILE_PENDING = "applied_file_pending"
_OUTCOMES = {"applied": "変更しました",
             FILE_PENDING: "変更しましたが、方針の file への反映を待っています"
                           " (自動でやり直します)",
             "disabled": "配備を止めました", "rejected": "変更していません",
             "target_changed": "対象が作成の後に変わりました",
             "needs_retry": "取引は止まりましたが、配備の後始末が残っています",
             "foreign": "配備の置き場が想定と違います", "incomplete": "停止の操作が完了していません",
             "no_record": "停止の操作の記録がありません", "withdrawn": "依頼した側が取り下げました",
             "error": "実行中に失敗しました", "expired": "返事が無いまま期限を過ぎました",
             "applied_protected": "設定を反映し、保護を確かめました",
             "applied_unverified": "設定を反映しましたが、保護は確認できていません",
             "file_changed": "設定 file が変わったので反映していません",
             "improve_wait_timeout": "改善が時間内に終わらず、反映していません",
             "trade_wait_timeout": "取引判断が時間内に終わらず、反映していません",
             "model_check_failed": "モデルの動作確認に通らず、反映していません",
             "exchange_failed": "設定 file を入れ替えられず、反映していません",
             "unit_not_restarting": "unit の再起動の設定が足りず、反映していません",
             "stopped_before_apply": "反映の前に afx が止まりました",
             "internal_error": "内部の失敗で反映できませんでした",
             "start_failed": "反映した設定で起動できず、反映していません",
             "outcome_unknown": "反映できたか確かめられません"}
_EFFECTS = {
    "stops_new_signals": "新しい signal を作りません",
    "discards_pending_signals": "待ちの signal は捨てます",
    "keeps_open_positions_with_sl_tp_and_expiry": "建玉は持ったまま、SL/TP と期限の保護を続けます",
    "cancels_pending_limit_orders": "この戦略の未約定の指値を取り消します",
    "starts_news_collection": "この源のニュース収集を始めます",
    "stops_news_collection": "この源のニュース収集を止めます",
    "changes_policy_of_every_mission": "全 mission に渡す取引方針が変わります",
}
_COUNTS = {"open_positions": "この戦略の建玉: {} 件",
           "pending_limit_orders": "この戦略の未約定の指値: {} 件",
           "orders_of_unknown_source": "出所の分からない注文: {} 件",
           "policies_not_delivered": "方針が長く、{} 件が全部は渡りません"}
_UNREADABLE = {"target": "対象の今の状態", "orders": "注文",
               "policy_text": "方針の本文 (鍵のように見える部分があります)",
               "policy_before": "前の本文 (鍵のように見える部分があります)"}
_LABELS = {"reason": "理由", "policy_text": "方針の本文", "policy_before": "前の本文"}
_POLICY_KINDS = frozenset({"policy_add", "policy_remove"})

WRITTEN_MARK = "> 【書いた文】"
_WRITTEN_LINE_CHARS = 80
UNREADABLE_NOTE = "読めない項目があるため、承認のボタンを出していません。MCP の確認画面で確かめてください"
SETTINGS_NOTE = ("設定の差分と影響はここに全部出せません。承認はハーネスの確認画面 (afx_confirm) で"
                 "確かめてください")
LONG_NOTE = "長くて全部を見せられないため、承認のボタンを外しています。MCP の確認画面で確かめてください"
_CONTINUED = "…(続きがあります)"


def read(client, key: int, **options) -> Reply:
    """正本の詳細。依頼は承認と同じ `status` / `payload_sha256` の形に写す。"""
    if not is_request(key):
        return client.approval(key, **options)
    reply = client.supervise_request(-key, **options)
    data = getattr(reply, "data", None)
    if (getattr(reply, "status", None) == 200 and type(data) is dict
            and data.get("id") == -key and type(data.get("state")) is str):
        state = data["state"]
        data = {**data, "status": "pending" if state == "waiting" else state,
                "payload_sha256": data.get("digest")}
        return Reply(200, data, reply.code, reply.retry_after)
    if getattr(reply, "status", None) == 200:
        data = None
    return Reply(reply.status, data, reply.code, reply.retry_after)


def heading(key: int, data: object) -> str:
    kind = data.get("kind") if type(data) is dict else None
    word = render.REQUEST_KIND_WORDS.get(kind) if type(kind) is str else None
    return f"依頼 r{-key}" + (f" {word}" if word else "")


# 済んだと言い切れる結果
_COMPLETE_OUTCOMES = frozenset({"applied", "disabled", "applied_protected"})
# 実行済みでも、反映や後始末が残る結果の語
_PARTIAL_WORDS = {FILE_PENDING: "変更済み・file への反映待ち",
                  "applied_unverified": "反映済み・保護は未確認",
                  "needs_retry": "停止済み・後始末が未完"}


def _post_state(data: dict) -> str:
    """終わった依頼の見出しに出す語。一部だけ済んだ結果は、そう書く。"""
    if data.get("state") != "done":
        return state_word(data.get("state"))
    outcome, kind = data.get("outcome"), data.get("kind")
    complete_kind = type(kind) is str and kind in render.REQUEST_COMPLETE_KINDS
    if (outcome is None and complete_kind) or (
            type(outcome) is str and outcome in _COMPLETE_OUTCOMES):
        return "実行しました"
    partial = _PARTIAL_WORDS.get(outcome) if type(outcome) is str else None
    return partial or "実行済み・結果は要確認"


def _post_heading(key: int, what: str, target: str = "") -> str:
    return render.notice_heading("依頼", what, number=f"#r{-key}", target=target)


def _card_headings(key: int, data: dict) -> list[str]:
    """待ちのカードの見出し。長い形から順。後ろほど、本文と重なる語を省く。"""
    kind, origin = data.get("kind"), data.get("origin")
    word = render.REQUEST_KIND_WORDS.get(kind, "") if type(kind) is str else ""
    by = _ORIGINS.get(origin) if type(origin) is str else None
    state = state_word(data.get("state"))
    mark = f"({by})" if by else ""
    return [_post_heading(key, state + (f" (作成: {by})" if by else ""), word),
            _post_heading(key, "", " ".join(part for part in (word, mark) if part)),
            _post_heading(key, "", mark)]


def state_word(state: object) -> str:
    return STATE_WORDS.get(state, "状態不明") if type(state) is str else "状態不明"


def via_word(data: object) -> str:
    via = data.get("decided_via") if type(data) is dict else None
    return _VIAS.get(via, "その他") if type(via) is str else "その他"


def pending_note(data: object) -> str:
    """変更は済んだが反映待ちのときの文。それ以外は空。"""
    outcome = data.get("outcome") if type(data) is dict else None
    return f"。{_OUTCOMES[FILE_PENDING]}" if outcome == FILE_PENDING else ""


@dataclass(frozen=True)
class _Lines:
    lines: list[str]
    complete: bool


def _target(data: dict) -> _Lines:
    kind, target = data.get("kind"), data.get("target")
    before, after = data.get("before"), data.get("after")
    bad = _Lines(["対象: 読めません"], False)
    if kind == "settings_apply":
        paths = target.get("paths") if type(target) is dict else None
        if type(paths) is not list or not all(type(path) is str for path in paths):
            return bad
        names = "、".join(paths)
        return _Lines([f"対象: 設定 {render.cut_escaped(names, 300)}"], True)
    if type(target) is not dict or type(before) is not dict or type(after) is not dict:
        return bad
    if kind == "news_source_add":
        name, fetcher, host, final = (target.get(k) for k in ("name", "fetcher", "host", "final_host"))
        def valid_host(value: object) -> bool:
            return (type(value) is str and 0 < len(value) <= 253
                    and all(c.isascii() and (c.isalnum() or c in ".-_") for c in value))
        if (type(name) is not str or not name or fetcher not in ("feed", "web")
                or not valid_host(host) or not valid_host(final)
                or before.get("exists") is not False or after.get("enabled") is not True):
            return bad
        lines = [f"対象: ニュース源 {render.cut_escaped(name, 100)}",
                 f"取得方式: {fetcher}", f"host: {render.escape_discord(host)}"]
        if final != host:
            lines.append(f"転送先 host: {render.escape_discord(final)}")
        lines.append("変更: なし → 有効")
        return _Lines(lines, len(render.escape_discord(name)) <= 100)
    if kind == "strategy_stop":
        name, digest = target.get("name"), target.get("content_hash")
        if render.plugin_name_or_none(name) is None or type(digest) is not str:
            return bad
        return _Lines([f"対象: 戦略 {render.escape_discord(name)} "
                       f"(内容 {render.escape_discord(digest[:12])})",
                       "変更: 配備中 → 停止"], True)
    if kind == "policy_replace":
        old, new = before.get("chars"), after.get("chars")
        if type(target.get("policy_id")) is not int or type(old) is not int or type(new) is not int:
            return bad
        return _Lines([f"対象: 取引方針 #{target['policy_id']} を書き換え",
                       f"変更: {old} 字 → {new} 字"], True)
    if kind in _POLICY_KINDS:
        counts = (before.get("policies"), after.get("policies"))
        if not all(type(count) is int for count in counts):
            return bad
        if kind == "policy_add":
            first = "対象: 取引方針を 1 件追加"
        elif type(target.get("policy_id")) is int:
            first = f"対象: 取引方針 #{target['policy_id']} を削除"
        else:
            return bad
        return _Lines([first, f"変更: 方針 {counts[0]} 件 → {counts[1]} 件"], True)
    if kind == "news_source_set":
        source, name, enabled = (target.get(k) for k in ("source_id", "name", "enabled"))
        if (type(source) is not int or type(name) is not str or type(enabled) is not bool
                or type(before.get("enabled")) is not bool):
            return bad
        words = {True: "有効", False: "無効"}
        return _Lines([f"対象: ニュース源 #{source} {render.cut_escaped(name, 100)}",
                       f"変更: {words[before['enabled']]} → {words[enabled]}"],
                      len(render.escape_discord(name)) <= 100)
    return bad


def _checked(data: dict) -> _Lines:
    if data.get("kind") != "news_source_add":
        return _Lines([], True)
    checked = data.get("checked")
    if type(checked) is not dict:
        return _Lines(["確認結果: 読めません"], False)
    at = render._moment(checked.get("at"), zone_of(data))
    latest = checked.get("latest")
    latest_text = render._moment(latest, zone_of(data)) if latest is not None else "不明"
    articles, with_body = checked.get("articles"), checked.get("with_body")
    if ("latest" not in checked or at is None or latest_text is None
            or type(articles) is not int or articles < 0
            or type(with_body) is not int or not 0 <= with_body <= articles):
        return _Lines(["確認結果: 読めません"], False)
    return _Lines([f"確認時刻: {at}", f"記事: {articles} 件 (本文あり: {with_body} 件)",
                   f"最新の記事: {latest_text}"], True)


def _fixed(title: str, values: object) -> _Lines:
    """固定語の行。表に無い語は、そのまま出したうえで読めない扱いにする。"""
    if type(values) is not list:
        return _Lines([f"{title}: 読めません"], False)
    lines, complete = [], True
    for value in values:
        word, _, count = value.partition("=") if type(value) is str else ("", "", "")
        if type(value) is str and value in _EFFECTS:
            lines.append("・" + _EFFECTS[value])
        elif word in _COUNTS and count.isascii() and count.isdigit():
            lines.append("・" + _COUNTS[word].format(int(count)))
        else:
            lines.append("・読めない行: " + render.cut_escaped(value, 80))
            complete = False
    return _Lines([f"{title}:", *lines] if lines else [], complete)


def _marked(text: str) -> list[str]:
    """書いた文を escape の単位を割らずに折り、どの行にも印を付ける。"""
    lines: list[str] = []
    current = ""
    for unit in render._escape_units(text):
        if current and len(current) + len(unit) > _WRITTEN_LINE_CHARS:
            lines.append(WRITTEN_MARK + current)
            current = ""
        current += unit
    lines.append(WRITTEN_MARK + current)
    return lines


def _written(data: dict) -> _Lines:
    values = data.get("written")
    if type(values) is not list:
        return _Lines(["書いた文: 読めません"], False)
    lines, labels, complete = [], set(), True
    for item in values:
        label = item.get("label") if type(item) is dict else None
        text = item.get("text") if type(item) is dict else None
        if data.get("kind") == "news_source_add" and type(label) is str and (
                label == "url" or label.startswith("headline_")):
            complete = False
            continue
        if type(label) is not str or label not in _LABELS or type(text) is not str:
            lines.append("書いた文: 読めない項目があります")
            complete = False
            continue
        labels.add(label)
        title = ({"policy_before": "前の本文", "policy_text": "後の本文"}.get(label, _LABELS.get(label))
                 if data.get("kind") == "policy_replace" else _LABELS[label])
        lines += _marked(render.escape_discord(f"{title}: {text}"))
    needed = ({"reason", "policy_before", "policy_text"} if data.get("kind") == "policy_replace"
              else {"reason", "policy_text"} if data.get("kind") in _POLICY_KINDS else {"reason"})
    return _Lines(["書いた文 (afx が確かめた内容ではありません):", *lines],
                  complete and needed <= labels)


@dataclass(frozen=True)
class RequestCard:
    text: str
    approve: bool
    reject: bool


def request_card(key: int, data: object) -> RequestCard:
    """本文と、出してよい答え。答えは daemon の `choices` を超えない。"""
    if type(data) is not dict or data.get("id") != -key:
        return RequestCard(f"{_post_heading(key, '状態を確認できません')}\n詳細を取得できません",
                           False, False)
    choices = data.get("choices")
    choices = choices if type(choices) is list else []
    headings = _card_headings(key, data)
    head = [headings[0]]
    if data.get("state") != "waiting":
        head.append(f"状態: {state_word(data.get('state'))}")
    if data.get("kind") == "settings_apply":
        return _settings_card(data, headings, head, choices)
    target = _target(data)
    checked = _checked(data)
    effects = _fixed("影響", data.get("effects"))
    warnings = _fixed("警告", data.get("warnings"))
    unreadable = data.get("unreadable")
    missing = []
    if type(unreadable) is not list:
        missing = ["読めない項目: 分かりません"]
    elif unreadable:
        missing = ["読めない項目: " + "、".join(
            ("URL はここに出しません。確認画面 (afx_confirm) で決めてください"
             if data.get("kind") == "news_source_add" and one == "omitted_for_channel"
             else _UNREADABLE.get(one, "その他")) if type(one) is str else "その他"
            for one in unreadable)]
    written = _written(data)
    expires = render._moment(data.get("expires_at"), zone_of(data))
    tail = [f"期限: {expires}" if expires is not None else "期限: 不明"]
    complete = (target.complete and checked.complete and effects.complete and warnings.complete and written.complete
                and not missing)
    top = [*head, *target.lines, *checked.lines, *effects.lines, *warnings.lines, *missing]
    if not complete:
        top.append(UNREADABLE_NOTE)
    approve = "approve" in choices and complete and data.get("kind") != "news_source_add"
    body = _with_fitting_heading(headings, [*top[1:], *written.lines, *tail])
    if len(body) > render.BODY_CHARS:
        approve = False
        fixed = [*top, LONG_NOTE, *tail, _CONTINUED]
        room = render.BODY_CHARS - len("\n".join(fixed)) - 1
        shown: list[str] = []
        for line in written.lines:
            if len(line) + 1 > room:
                break
            shown.append(line)
            room -= len(line) + 1
        body = "\n".join([*top, LONG_NOTE, *shown, _CONTINUED, *tail])[:render.BODY_CHARS]
    return RequestCard(body, approve, "reject" in choices)


def _with_fitting_heading(headings: list[str], rest: list[str]) -> str:
    """見出しと本文を組む。長い見出しの分で全文が入らないときは、入る短い見出しにする。
    どれでも入らなければ通常の見出しのまま返し、削るのは呼び出し側が決める。"""
    for heading in headings:
        body = "\n".join([heading, *rest])
        if len(body) <= render.BODY_CHARS:
            return body
    return "\n".join([headings[0], *rest])


def _settings_card(data: dict, headings: list[str], head: list[str], choices: list) -> RequestCard:
    """差分の値と影響はここに出し切れないので、承認のボタンは出さない。"""
    expires = render._moment(data.get("expires_at"), zone_of(data))
    tail = [f"期限: {expires}" if expires is not None else "期限: 不明"]
    top = [*head, *_target(data).lines, SETTINGS_NOTE]
    body = _with_fitting_heading(headings, [*top[1:], *_written(data).lines, *tail])
    if len(body) > render.BODY_CHARS:
        body = "\n".join([*top, _CONTINUED, *tail])[:render.BODY_CHARS]
    return RequestCard(body, False, "reject" in choices)


def request_terminal(key: int, data: object) -> str | None:
    """終わった依頼の投稿に残す文面。終わりの状態でなければ None。"""
    if type(data) is not dict or type(data.get("state")) is not str \
            or data["state"] not in FINAL_STATES:
        return None
    decided = render._moment(data.get("decided_at"), zone_of(data))
    status = f"状態: {state_word(data['state'])}" + (f" ({decided})" if decided else "")
    kind = data.get("kind")
    word = render.REQUEST_KIND_WORDS.get(kind, "") if type(kind) is str else ""
    lines = [_post_heading(key, _post_state(data), word), status]
    outcome = data.get("outcome")
    if type(outcome) is str and outcome in _OUTCOMES:
        lines.append("結果: " + _OUTCOMES[outcome])
    if data.get("decided_via") is not None:
        lines.append("決めた経路: " + via_word(data))
    lines += _target(data).lines[:1]
    return "\n".join(lines)[:render.BODY_CHARS]


def blocks(key: int, data: object) -> tuple[bool, bool]:
    """(承認を外すか, 却下を外すか)。"""
    if is_request(key):
        card = request_card(key, data)
        return not card.approve, not card.reject
    return render.approval_blocks(key, data)


def render_card(record: ApprovalRecord, data: object | None) -> str:
    if is_request(record.approval_id):
        return request_card(record.approval_id, data).text
    return render.render_approval(record, data)

