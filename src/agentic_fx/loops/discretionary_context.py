from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from statistics import median


def rejection_label(category: str | None, reason: str | None) -> str:
    reason = (reason or '').lower()
    if category == 'execution':
        return '届いた指値' if reason == 'limit_already_reached' else '執行できなかった'
    if category == 'econ_window':
        return '指標の回避帯'
    if category == 'risk_gate':
        for token, label in (('rr ', 'RR'), ('stop-loss', 'SL の距離'),
                             ('sl distance', 'SL の距離'), ('max positions', '枠'),
                             ('total risk', '総リスク'), ('leverage', 'レバレッジ'),
                             ('slippage', '乖離'), ('expiry', '期限')):
            if token in reason:
                return 'リスクの規則 (' + label + ')'
        return 'リスクの規則'
    return '執行できなかった'


def _time(value):
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return None
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def decision_context(conn, now: datetime) -> str:
    now = now.astimezone(timezone.utc)
    durations = []
    rows = conn.execute("SELECT started_at, finished_at FROM missions WHERE loop='trade' AND status='completed' AND (trigger IS NULL OR trigger NOT LIKE 'signal%')").fetchall()
    valid = []
    for row in rows:
        start, end = _time(row['started_at']), _time(row['finished_at'])
        if start and end and now - timedelta(days=7) <= start <= end <= now:
            valid.append((start, (end-start).total_seconds()))
    durations = [d for _, d in sorted(valid, reverse=True)[:20]]
    lines = []
    if len(durations) >= 3:
        lines.append(f"裁量の判断の開始から終了までの参考時間: 中央値 {median(durations):g} 秒、最長 {max(durations):g} 秒 (将来の時間を保証しない)")
    rows = conn.execute("SELECT i.created_at, i.payload_json, i.reject_category, i.reject_reason FROM trade_intents i JOIN missions m ON m.id=i.mission_id WHERE m.loop='trade' AND (m.trigger IS NULL OR m.trigger NOT LIKE 'signal%') AND i.action='open' AND i.gate_result='rejected'").fetchall()
    items = []
    for row in rows:
        ts = _time(row['created_at'])
        if not ts or not now - timedelta(hours=24) <= ts <= now:
            continue
        try:
            payload = json.loads(row['payload_json'])
            pair, direction, kind = (payload.get(k) for k in ('pair', 'direction', 'entry_type'))
            if not isinstance(pair, str) or not re.fullmatch(r'[A-Z]{6}', pair) or direction not in ('long', 'short') or kind not in ('market', 'limit'):
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        items.append((ts, f"{ts.isoformat()} {pair} {direction} {kind}: {rejection_label(row['reject_category'], row['reject_reason'])}"))
    if items:
        lines.append('直近の却下された裁量 open:\n' + '\n'.join(line for _, line in sorted(items, reverse=True)[:3]))
    return '\n'.join(lines)
