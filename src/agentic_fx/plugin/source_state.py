"""Live/approval state of a signal's source plugin, shared by producer and OPEN gate."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from collections.abc import Iterable
from pathlib import Path

from agentic_fx.plugin import loader
from agentic_fx.plugin.deploy_ops import require_no_open_deploy_ops
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import plugin_deploy_ops
from agentic_fx.store import plugin_switch_journal as journal_store
from agentic_fx.store.order_sources import DEPLOYED, STOPPED, UNKNOWN


def deployment_standing(conn: sqlite3.Connection, plugins_root: Path, name: str) -> str:
    """名前 ``name`` の配備があるか (版は問わない)。確かめられなければ ``UNKNOWN``。

    「配備が無い」は名前の lock の中で読み直して確定する。呼び出し側が core_lock を
    持っていてもよいよう、lock は待たない (発注は名前の lock → core_lock の順で取る)。
    """
    from agentic_fx.plugin import switch

    try:
        # 記録を先に読む。後に読むと、その間に終わった撤去を見落として配備ありと答える
        operation = plugin_deploy_ops.get_open_by_name(conn, name)
        standing = _live_standing(plugins_root, name)
        if standing == DEPLOYED:
            # 撤去を始めたのに残っている配備は、止めたのかまだ動くのか決まっていない
            removing = operation is not None and operation["to_kind"] != "symlink"
            return UNKNOWN if removing else DEPLOYED
        if standing != STOPPED:
            return standing
        with switch._plugin_lock(plugins_root, name, deadline=time.monotonic()):
            standing = _live_standing(plugins_root, name)
            if standing != STOPPED:
                return standing
            # 途中で落ちた配備操作が、この名前をこれから配備する
            operation = plugin_deploy_ops.get_open_by_name(conn, name)
            if (journal_store.get_open_by_name(conn, name) is not None
                    or (operation is not None and operation["to_kind"] == "symlink")):
                return UNKNOWN
            return STOPPED
    except Exception:  # noqa: BLE001 — 読めない・lock が取れないは不明
        return UNKNOWN


def indicator_names(conn: sqlite3.Connection, name: str,
                    content_hash: str) -> frozenset[str] | None:
    """その内容の承認の記録が挙げる指標の名前。読めなければ None。

    依存の欄が無い記録は、使う指標が無いとは言い切れないので読めない扱いにする。却下・取消の
    記録は依存を持たないので読まない。
    """
    try:
        row = approvals_store.latest_approved_for_identity(conn, name, content_hash)
        if row is None:
            return None
        refs = json.loads(row["payload_json"]).get("indicator_deps")
        if not isinstance(refs, dict):
            return None
        names = [ref.get("plugin") if isinstance(ref, dict) else None
                 for ref in refs.values()]
        if not all(isinstance(n, str) and loader.is_canonical_plugin_name(n)
                   for n in names):
            return None
        return frozenset(names)
    except Exception:  # noqa: BLE001 — 読めないは不明
        return None


def _live_standing(plugins_root: Path, name: str) -> str:
    root = Path(plugins_root)
    try:
        mode = os.lstat(root / name).st_mode
    except FileNotFoundError:
        # 版の置き場も引退の行き先も無いなら、領域ごと見えていない (mount の欠けなど)
        return STOPPED if any(
            (root / area).is_dir() for area in (".versions", "_retired")) else UNKNOWN
    if stat.S_ISLNK(mode):
        # 毎 tick 呼ばれるので、版の中身は読まない
        target = os.readlink(root / name)
        if loader.is_canonical_symlink_target(name, target) and (root / target).is_dir():
            return DEPLOYED
        return UNKNOWN
    identity = plugin_deploy_ops.live_identity(plugins_root, name)
    return DEPLOYED if identity is not None and identity.content_hash else UNKNOWN


def live_mismatch(plugins_root: Path, *, name: str, content_hash: str,
                  artifact_hash: str | None) -> str | None:
    """Disk-only check of the source plugin: ``strategy_not_live`` or None.

    Needs no database and no lock, so callers may use it as a cheap pre-check;
    the authoritative answer is ``source_state`` evaluated under the name locks.
    """
    identity = plugin_deploy_ops.live_identity(plugins_root, name)
    if identity is None or identity.content_hash != content_hash:
        return "strategy_not_live"
    if (identity.kind == "symlink" and artifact_hash is not None
            and identity.artifact_hash != artifact_hash):
        return "strategy_not_live"
    return None


def source_state(conn, plugins_root: Path, *, name: str, content_hash: str,
                 artifact_hash: str | None,
                 indicators: Iterable | None) -> str | None:
    """Why the source is unusable, or None when it is live and approved.

    ``indicators`` are the resolved indicator items (``plugin_name`` and
    ``content_hash``). Call with the plugin name locks of the source and its
    indicators held.
    """
    items = list(indicators or ())
    reason = live_mismatch(plugins_root, name=name, content_hash=content_hash,
                           artifact_hash=artifact_hash)
    if reason is not None:
        return reason
    if approvals_store.latest_decision_status(
            conn, name, content_hash) != "approved":
        return "strategy_not_approved"
    for item in items:
        identity = plugin_deploy_ops.live_identity(plugins_root, item.plugin_name)
        if identity is None:
            return "indicator_not_live"
        if identity.kind == "plain":
            continue
        if identity.content_hash != item.content_hash:
            return "indicator_not_live"
        if approvals_store.latest_decision_status(
                conn, item.plugin_name, item.content_hash) != "approved":
            return "indicator_not_approved"
    try:
        require_no_open_deploy_ops(
            conn, {name, *(item.plugin_name for item in items)},
            operation="signal production")
    except Exception:  # noqa: BLE001 — fail closed
        return "open_deploy_op"
    return None
