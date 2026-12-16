"""引数なしの `afx ctl` が最初に出す「対応が要る項目」の分類と表示。

入力は daemon の status と承認一覧の応答。番号で選べる項目、案内だけの項目、確認できない欄の
3 つに分ける。欠損・型違い・未知の語は「確認できない」に入れ、何も無い扱いにはしない。
読むだけで、要求は送らない。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from agentic_fx.cli_surface import CTL_HOME_NUMBER_HINT
from agentic_fx.datafeed.guidance_text import (
    checked_pair, contact_lines, count_of, guidance_lines)
from agentic_fx.loops.approval_facts import display_text
from agentic_fx.core.display_time import effective_tz_name

from . import state_error_view

#: 番号を付ける承認待ちの上限。1 件多く読み、続きの有無を見分ける。
APPROVALS_MAX = 5
FETCH_LIMIT = APPROVALS_MAX + 1

ALREADY_DONE = "すでに対応済みです"
CHANGED = "停止の状態が変わったので送っていません。一覧を読み直します"
NO_SUCH_NUMBER = "その番号の項目はありません"
NOTHING = "対応が要る項目はありません"
#: 決定が終わった承認の status。これ以外の語は終わったとは言わない。
DECIDED = ("approved", "rejected", "expired", "invalidated")
STATUS_UNKNOWN = "承認の状態を確認できません (何も送っていません)"
BAD_REPLY = "daemon の応答の形が違います"
DAEMON_HINT = "対応が要る項目は読めていません。daemon が動いているかは `afx status` で分かります"


@dataclass(frozen=True)
class Resume:
    """画面に出した再開の対象。送る前に今の状態と比べ、同じときだけ送る。"""
    feed: dict = field(repr=False)
    count: int
    acknowledge: bool
    tz: str


@dataclass(frozen=True)
class Item:
    op: str
    target: object
    text: str


@dataclass(frozen=True)
class Home:
    items: tuple[Item, ...]
    notices: tuple[str, ...]
    unknown: tuple[str, ...]


def _rows_of_dicts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(row, dict) for row in value)


def _contacts_readable(feed: dict) -> bool:
    """接触の行が 1 つも欠けずに表示できるか。欠けた案内のまま再開を選ばせない。"""
    contacts = feed.get("contacts")
    if not (_rows_of_dicts(contacts) and all(isinstance(c.get("kind"), str) for c in contacts)):
        return False
    return all(len(contact_lines({"contacts": [c]})) == 1 for c in contacts)


def resume_of(status: dict) -> Resume | None:
    """人の再開操作を待っている状態なら、その対象。それ以外と、読めない応答は None。"""
    feed = status.get("data")
    if not isinstance(feed, dict) or not _contacts_readable(feed):
        return None
    _, action = checked_pair(feed)
    if action not in ("resume", "resume_with_ack"):
        return None
    return Resume(feed=feed, count=count_of(feed), acknowledge=action == "resume_with_ack",
                  tz=effective_tz_name(status.get("display_timezone")))


def why_not_sent(feed: object) -> str:
    """見せた対象と違っていたときの文。終わったと分かるときだけ「対応済み」と言う。"""
    phase = checked_pair(feed)[0] if isinstance(feed, dict) else "unknown"
    return ALREADY_DONE if phase in ("ready", "resume_requested") else CHANGED


def _approval_item(row: object) -> Item | None:
    if not (isinstance(row, dict) and type(row.get("id")) is int
            and isinstance(row.get("kind"), str) and isinstance(row.get("name"), str)):
        return None
    return Item("home_approval", row["id"],
                f"候補の承認待ち  #{row['id']} {display_text(row['kind'])} "
                f"{display_text(row['name'])}")


def classify(status: object, approvals: object, *, kill_known: bool,
             deploy_lines: Callable[[dict], list[str]]) -> Home:
    items: list[Item] = []
    notices: list[str] = []
    unknown: list[str] = []
    status = status if isinstance(status, dict) else {}
    approvals = approvals if isinstance(approvals, dict) else {}

    feed = status.get("data")
    resume = resume_of(status)
    if resume is not None:
        items.append(Item("home_resume", resume,
                          f"価格データの再開  未処理の足がある建玉 {resume.count} 件"))
    elif (not isinstance(feed, dict) or not _contacts_readable(feed)
            or checked_pair(feed)[0] == "unknown"):
        unknown.append("価格データ")
    elif checked_pair(feed)[1] != "none":
        notices.extend(guidance_lines(feed) or ())

    kill = status.get("kill_switch")
    if state_error_view.has_state_error(kill):
        notices.extend(state_error_view.lines(kill.get("state_error")))
    elif not kill_known:
        unknown.append("kill switch")
    elif kill.get("latched") is True and kill.get("record_only") is not True:
        notices.append("kill switch が作動しています (`afx ctl status`)")
    deploy = status.get("plugin_deploy_ops")
    if isinstance(deploy, dict) and (deploy.get("unavailable") is True or all(
            _rows_of_dicts(deploy.get(key)) for key in ("open", "attention"))):
        notices.extend(deploy_lines(deploy))
    else:
        unknown.append("配備操作")

    rows = approvals.get("approvals")
    found = [_approval_item(row) for row in rows] if isinstance(rows, list) else [None]
    if None in found:
        unknown.append("承認待ち")
    readable = [item for item in found if item is not None]
    items.extend(readable[:APPROVALS_MAX])
    if len(readable) > APPROVALS_MAX:
        notices.append("承認待ちの続きがあります (`afx ctl approval list`)")

    journals = approvals.get("open_journals")
    if not _rows_of_dicts(journals):
        unknown.append("承認の途中の操作")
    elif journals:
        notices.append(f"承認の途中で止まった操作 {len(journals)} 件 (`afx ctl approval list`)")
    return Home(tuple(items), tuple(notices), tuple(unknown))


def lines(home: Home, checked_at: str) -> list[str]:
    if not (home.items or home.notices or home.unknown):
        return [f"{NOTHING} ({checked_at} に確認)"]
    out = []
    if home.items:
        out.append(f"対応が要る項目 ({checked_at} に確認)")
        out += [f"  {number}. {item.text}" for number, item in enumerate(home.items, 1)]
    if home.notices:
        out.append("ほかの確認" if home.items else f"ほかの確認 ({checked_at} に確認)")
        out += [f"  {text}" for text in home.notices]
    if home.unknown:
        out.append("確認できない欄: " + "、".join(home.unknown) + " (`afx ctl status`)")
    if home.items:
        out.append(CTL_HOME_NUMBER_HINT)
    return out
