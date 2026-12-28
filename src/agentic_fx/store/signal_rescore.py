"""保存済みの足から過去の採点を一括してやり直す。"""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math

from agentic_fx.core.paper_fills import day_close_deadline, resolve_shadow, select_limit_entry
from agentic_fx.store import signal_shadow
from agentic_fx.store.ohlcv_slices import SliceRow, open_minutes, QUALITY_OUTAGE


@dataclass
class RescoreResult:
    target: int
    rescored: int
    changed: dict
    skipped: dict


def _dt(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def _payload(raw):
    try:
        p = json.loads(raw)
        direction, kind, stop = p['direction'], p['entry_type'], p['stop_loss']
        requested, take = p.get('limit_price'), p.get('take_profit')
        valid_number = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0
        if direction not in ('long', 'short') or kind not in ('market', 'limit') or not valid_number(stop):
            return None
        if (kind == 'limit' and not valid_number(requested)) or (take is not None and not valid_number(take)):
            return None
        return direction, kind, requested if kind == 'limit' else None, stop, take
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def _covered(rows, start, end, range_start, range_end):
    if range_start > start or range_end < end:
        return False
    present = {r.bar_time for r in rows}
    return all(at in present for at in open_minutes(start, end))


def _classify(conn, set_id, pair, rows):
    # 保存期間の下限は source を限定せず三つの表の最古で見る。
    oldest = conn.execute("""SELECT MIN(t) FROM (
        SELECT MIN(julianday(bar_time)) t FROM ohlcv_cache WHERE symbol=? AND interval='1m'
        UNION ALL SELECT MIN(julianday(bar_time)) FROM ohlcv_history WHERE symbol=? AND interval='1m'
        UNION ALL SELECT MIN(julianday(bar_time)) FROM datafeed_late_bars WHERE pair=? AND interval='1m')""", (pair, pair, pair)).fetchone()[0]
    out, updates = [], []
    for r in rows:
        if r.quality == QUALITY_OUTAGE and r.gap_reason is None and oldest is not None:
            stamp = r.bar_time.isoformat()
            present = conn.execute("""SELECT EXISTS(SELECT 1 FROM ohlcv_cache WHERE symbol=? AND interval='1m' AND julianday(bar_time)=julianday(?)
                UNION ALL SELECT 1 FROM ohlcv_history WHERE symbol=? AND interval='1m' AND julianday(bar_time)=julianday(?)
                UNION ALL SELECT 1 FROM datafeed_late_bars WHERE pair=? AND interval='1m' AND julianday(bar_time)=julianday(?))""", (pair, stamp, pair, stamp, pair, stamp)).fetchone()[0]
            if not present and conn.execute('SELECT julianday(?) > ?', (stamp, oldest)).fetchone()[0]:
                updates.append(stamp)
                from dataclasses import replace
                r = replace(r, gap_reason='missing')
        out.append(r)
    return out, updates


def rescore(conn):
    """呼び出し元に未完了 transaction がない状態で実行する。"""
    if conn.in_transaction:
        raise ValueError('transaction already open')
    changed, skipped = Counter(), Counter()
    count = done = 0
    conn.execute('BEGIN IMMEDIATE')
    try:
        cursor = conn.execute("""SELECT sh.id, sh.result_code, sh.pip_size, sh.spread_pips,
            d.decided_at, s.payload_json, s.pair, x.id, x.range_start, x.range_end, x.state, x.purged_at
            FROM signal_shadow sh JOIN signal_decisions d ON d.id=sh.decision_id
            JOIN signals s ON s.id=sh.signal_id LEFT JOIN ohlcv_slice_sets x ON x.shadow_id=sh.id
            WHERE sh.state IN ('resolved','expired') AND sh.rule_version < ?
            AND NOT EXISTS (SELECT 1 FROM signal_score_revisions r WHERE r.shadow_id=sh.id AND r.rule_version=?) ORDER BY sh.id""", (signal_shadow.RULE_VERSION, signal_shadow.RULE_VERSION))
        for ident, old, pip, spread_pips, decided, raw, pair, set_id, start, end, state, purged in cursor:
            count += 1
            payload = _payload(raw)
            if payload is None:
                skipped['payload'] += 1
                continue
            if set_id is None or state != 'complete' or purged is not None:
                skipped['no_bars'] += 1
                continue
            records = conn.execute('SELECT bar_time,open,high,low,close,volume,source,quality,gap_reason FROM ohlcv_slices WHERE set_id=? ORDER BY bar_time', (set_id,)).fetchall()
            if not records:
                skipped['no_bars'] += 1
                continue
            rows = [SliceRow(_dt(r[0]), *r[1:]) for r in records]
            t0 = signal_shadow.observation_start(_dt(decided))
            start, end = _dt(start), _dt(end)
            direction, kind, requested, stop, take = payload
            rows, updates = _classify(conn, set_id, pair, rows)
            if kind == 'market':
                deadline = day_close_deadline(t0)
            else:
                expiry = t0 + timedelta(hours=4)
                if not _covered(rows, t0, min(expiry, end), start, end):
                    skipped['insufficient_range'] += 1
                    continue
                # 未保存の最初の開場分を不明の印として選択を止める。
                selection_rows = rows
                if end < expiry:
                    missing = open_minutes(max(t0, end), expiry)
                    if missing:
                        selection_rows = rows + [SliceRow(missing[0], None, None, None, None, None, '', QUALITY_OUTAGE)]
                selection = select_limit_entry(selection_rows, t0=t0, requested_price=requested, direction=direction, spread=spread_pips * pip)
                deadline = selection.range_end
            if not _covered(rows, t0, deadline, start, end):
                skipped['insufficient_range'] += 1
                continue
            for stamp in updates:
                conn.execute("UPDATE ohlcv_slices SET gap_reason='missing' WHERE set_id=? AND julianday(bar_time)=julianday(?) AND gap_reason IS NULL", (set_id, stamp))
            result = resolve_shadow(rows, direction=direction, kind=kind, requested_price=requested, stop_loss=stop, take_profit=take, spread=spread_pips * pip, t0=t0, pip_size=pip)
            iso = lambda x: None if x is None else x.isoformat()
            conn.execute('''INSERT INTO signal_score_revisions(shadow_id,rule_version,state,result_code,entry_price,entry_at,exit_price,pnl_pips,resolved_at,insufficient_reason,gap_bars,gap_longest,computed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''', (ident, signal_shadow.RULE_VERSION, result.state, result.result_code, result.entry_price, iso(result.entry_at), result.exit_price, result.pnl_pips, iso(result.exit_at), result.insufficient_reason, result.gap_bars, result.gap_longest, datetime.now(timezone.utc).isoformat()))
            done += 1
            if old != result.result_code:
                changed[(old, result.result_code)] += 1
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return RescoreResult(count, done, dict(changed), dict(skipped))


def run_command(root, *, yes):
    import sys
    from agentic_fx.store.db import connect_existing_rw, connect_readonly
    from agentic_fx.store.instance_lock import acquire_instance_lock, InstanceAlreadyRunning
    try:
        lock = acquire_instance_lock(root / 'data')
    except InstanceAlreadyRunning:
        print('daemon が稼働中です。停止してから実行してください。', file=sys.stderr)
        return 1
    try:
        conn = (connect_existing_rw if yes else connect_readonly)(root / 'data' / 'agentic.db')
        try:
            if not yes:
                count = conn.execute("""SELECT COUNT(*) FROM signal_shadow sh
                    WHERE state IN ('resolved','expired') AND rule_version < ?
                    AND NOT EXISTS (SELECT 1 FROM signal_score_revisions r WHERE r.shadow_id=sh.id AND r.rule_version=?)""", (signal_shadow.RULE_VERSION, signal_shadow.RULE_VERSION)).fetchone()[0]
                print(f'対象: {count} 件 (--yes で実行)')
            else:
                result = rescore(conn)
                print(f'対象: {result.target} 件、やり直し: {result.rescored} 件、結果の変更: {sum(result.changed.values())} 件')
                for (before, after), number in sorted(result.changed.items()):
                    print(f'  {before} → {after}: {number} 件')
                for reason, label in [('no_bars', '足が無い'), ('insufficient_range', '範囲が足りない'), ('payload', 'payload が読めない')]:
                    print(f'  {label}: {result.skipped.get(reason, 0)} 件')
        finally:
            conn.close()
    finally:
        lock.close()
    return 0
