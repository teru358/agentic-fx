"""裁量判断だけに渡す、固定語で組み立てた最近の材料。"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from statistics import median

_SCAN_LIMIT = 1000
_RISK_LABELS = (
    ('rr ', 'RR'), ('rr rule', 'RR'),
    ('sl distance', 'SL の距離'), ('stop-loss distance', 'SL の距離'),
    ('max positions', '枠'), ('total risk', '総リスク'),
    ('post-rounding risk', '1取引のリスク'),
    ('computed quantity', '数量'), ('leverage', 'レバレッジ'),
    ('limit deviation', '指値の乖離'), ('slippage', '成行のずれ'),
    ('stop-loss side', 'SL の向き'), ('take-profit side', 'TP の向き'),
    ('expiry', '期限'),
)


def rejection_label(category: str | None, reason: str | None) -> str:
    """保存された理由を外に出さず、既知の規則名に変換する。"""
    reason = (reason or '').lower()
    if category == 'execution':
        return ('発注の時点で価格が届いていたので置かなかった指値'
                if reason == 'limit_already_reached' else '執行できなかった')
    if category == 'econ_window':
        return '指標の回避帯'
    if category == 'risk_gate':
        labels = []
        for token, label in _RISK_LABELS:
            if re.search(r'\b' + re.escape(token), reason) and label not in labels:
                labels.append(label)
        return 'リスクの規則' + (' (' + '、'.join(labels) + ')' if labels else '')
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
    """最近の裁量判断の所要時間と却下を、固定語だけで返す。"""
    now = now.astimezone(timezone.utc)
    rows = conn.execute(
        "SELECT started_at, finished_at FROM missions "
        "WHERE loop='trade' AND status='completed' "
        "AND (trigger IS NULL OR trigger NOT LIKE 'signal%') "
        "ORDER BY id DESC LIMIT ?", (_SCAN_LIMIT,)).fetchall()
    durations = []
    for row in rows:
        start, end = _time(row['started_at']), _time(row['finished_at'])
        if start and end and now - timedelta(days=7) <= start <= end <= now:
            durations.append((end - start).total_seconds())
            if len(durations) == 20:
                break
    lines = []
    if len(durations) >= 3:
        lines.append(
            "裁量の判断の開始から終了までの参考時間: "
            f"中央値 {int(median(durations))} 秒、最長 {int(max(durations))} 秒 "
            "(将来の時間を保証しない)")
    rows = conn.execute(
        "SELECT i.created_at, i.payload_json, i.reject_category, i.reject_reason "
        "FROM trade_intents i JOIN missions m ON m.id=i.mission_id "
        "WHERE m.loop='trade' AND (m.trigger IS NULL OR m.trigger NOT LIKE 'signal%') "
        "AND i.action='open' AND i.gate_result='rejected' "
        "ORDER BY i.id DESC LIMIT ?", (_SCAN_LIMIT,)).fetchall()
    items = []
    for row in rows:
        ts = _time(row['created_at'])
        if not ts or not now - timedelta(hours=24) <= ts <= now:
            continue
        try:
            payload = json.loads(row['payload_json'])
            pair, direction, kind = (payload.get(k) for k in ('pair', 'direction', 'entry_type'))
            if (not isinstance(pair, str) or not re.fullmatch(r'[A-Z]{6}', pair)
                    or direction not in ('long', 'short')
                    or kind not in ('market', 'limit')):
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        label = rejection_label(row['reject_category'], row['reject_reason'])
        items.append(f"{ts.isoformat()} {pair} {direction} {kind}: {label}")
        if len(items) == 3:
            break
    if items:
        lines.append('直近の却下された裁量 open:\n' + '\n'.join(items))
    return '\n'.join(lines)
