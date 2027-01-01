from __future__ import annotations
import sqlite3
from datetime import datetime

GATE_REJECT_STREAK_KEY = "gate_reject.last_notified_streak_id"
# 抑止中の limit の通知済み成分: `limit_suppress.<order_id>` (JSON)
LIMIT_SUPPRESS_PREFIX = "limit_suppress."
# service の実行中の印と、異常終了の知らせの間引き: JSON {"running", "run_id", "notified_at", "suppressed"}
SERVICE_RUN_KEY = "service_run.state"
# 使えると確かめたモデルと CLI の版: JSON {role: [backend, model, version]}
MODEL_CHECK_KEY = "model_check.state"
# 親 report hook の最後に起動した取引日: JSON {"day", "done"}
DAILY_REPORT_KEY = "daily_report.state"
# 稼働 warning の dedupe と直近の評価結果 (JSON)
WAIT_BUDGET_NOTIFIED_KEY = "signal_wait_budget.notified"
# 通知済みの (運用日, 設定 fingerprint) 1 組ごとの key: `<prefix><day>|<fingerprint>`
WAIT_BUDGET_NOTIFIED_PREFIX = "signal_wait_budget.notified."
WAIT_BUDGET_SNAPSHOT_KEY = "signal_wait_budget.snapshot"
# 最後に通知した calendar の鮮度 (stale / fresh)
CALENDAR_FRESHNESS_KEY = "econ_calendar.notified_freshness"
# データの停止・再開待ちの通知を作る daemon を初めて起動した UTC 時刻 (ISO 8601)。動かさない
DATAFEED_NOTICE_PRODUCER_KEY = "datafeed_notice.producer_enabled_at"
# 決定の通知を回収する daemon を初めて起動した UTC 時刻 (ISO 8601)。動かさない
DECISION_NOTICE_PRODUCER_KEY = "decision_notice.producer_enabled_at"

# 取り込み済みの 1 分足を評価用履歴へ写す処理の最後の結果: JSON (版・最終実行・pair ごとの結果)
HISTORY_PROMOTE_STATE_KEY = "history_promote.state"
# 参照銘柄の履歴を bridge から取る処理の最後の結果: JSON (版・最終実行・完走・理由・銘柄ごとの結果)
HISTORY_REFERENCE_STATE_KEY = "history_reference.state"

# 時計の同期を確認できないことを通知済みの印 (確認できなくなった時刻)。戻ったら消す
CLOCK_SYNC_NOTIFIED_KEY = "clock_sync.notified"

# 週次の確定の運用開始週: JSON {"week": "YYYY-MM-DD"}
WEEKLY_REVIEW_START_KEY = "weekly_review.start"
# 週次の確定の試行: `<prefix><週>|<UTC 日>` ごとの JSON {"count", "attempts": [{"id", "state"}]}
WEEKLY_REVIEW_ATTEMPT_PREFIX = "weekly_review.attempt."

# ニュース源の更新の状態: `<prefix><源の番号>` ごとの JSON (store/news_freshness)
NEWS_FRESHNESS_PREFIX = "news_source_freshness."

_KNOWN_KEYS = frozenset({
    GATE_REJECT_STREAK_KEY, DAILY_REPORT_KEY, WAIT_BUDGET_NOTIFIED_KEY,
    WAIT_BUDGET_SNAPSHOT_KEY, CALENDAR_FRESHNESS_KEY, DATAFEED_NOTICE_PRODUCER_KEY,
    DECISION_NOTICE_PRODUCER_KEY, WEEKLY_REVIEW_START_KEY, HISTORY_PROMOTE_STATE_KEY,
    HISTORY_REFERENCE_STATE_KEY, SERVICE_RUN_KEY, CLOCK_SYNC_NOTIFIED_KEY,
    MODEL_CHECK_KEY})
_KNOWN_PREFIXES = (LIMIT_SUPPRESS_PREFIX, WAIT_BUDGET_NOTIFIED_PREFIX,
                   WEEKLY_REVIEW_ATTEMPT_PREFIX, NEWS_FRESHNESS_PREFIX)


def _check(key: str) -> None:
    if key in _KNOWN_KEYS:
        return
    if any(key.startswith(p) and len(key) > len(p) for p in _KNOWN_PREFIXES):
        return
    raise ValueError(f"unknown alert_state key: {key}")


def limit_suppress_key(order_id: int) -> str:
    return f"{LIMIT_SUPPRESS_PREFIX}{int(order_id)}"


def wait_budget_notified_key(day: str, fingerprint: str) -> str:
    return f"{WAIT_BUDGET_NOTIFIED_PREFIX}{day}|{fingerprint}"


def weekly_review_attempt_key(week: str, day: str) -> str:
    return f"{WEEKLY_REVIEW_ATTEMPT_PREFIX}{week}|{day}"


def get(conn: sqlite3.Connection, key: str) -> str | None:
    _check(key)
    row = conn.execute("SELECT value FROM alert_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set(conn: sqlite3.Connection, key: str, value: str, *, now: datetime,
        commit: bool = True) -> None:
    _check(key)
    conn.execute(
        "INSERT INTO alert_state (key,value,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        "updated_at=excluded.updated_at", (key, value, now.isoformat()))
    if commit:
        conn.commit()


def delete(conn: sqlite3.Connection, key: str, *, commit: bool = True) -> None:
    _check(key)
    conn.execute("DELETE FROM alert_state WHERE key=?", (key,))
    if commit:
        conn.commit()


def keys_with_prefix(conn: sqlite3.Connection, prefix: str) -> list[str]:
    """既知の prefix の key を昇順で返す。"""
    if prefix not in _KNOWN_PREFIXES:
        raise ValueError(f"unknown alert_state prefix: {prefix}")
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return [r[0] for r in conn.execute(
        "SELECT key FROM alert_state WHERE key LIKE ? ESCAPE '\\' ORDER BY key",
        (escaped + "%",))]
