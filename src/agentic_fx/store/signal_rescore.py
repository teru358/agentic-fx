"""保存済みの足から過去の採点を一括してやり直す。"""
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import math
import sqlite3
import sys

from agentic_fx.core.paper_fills import (ShadowResolution, day_close_deadline,
                                         resolve_shadow, select_limit_entry)
from agentic_fx.datafeed.econ_bars import MissingMinutes
from agentic_fx.store import signal_shadow
from agentic_fx.store.db import connect_existing_rw, connect_readonly, init_db
from agentic_fx.store.instance_lock import acquire_instance_lock, InstanceAlreadyRunning
from agentic_fx.store.ohlcv_slices import SliceRow, open_minutes, QUALITY_OUTAGE


class RescoreError(RuntimeError):
    """1 件の採点を計算できず、全部を取り消した。"""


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
        def valid_number(value):
            return (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value) and value > 0)
        if (direction not in ('long', 'short') or kind not in ('market', 'limit')
                or not valid_number(stop)):
            return None
        if ((kind == 'limit' and not valid_number(requested))
                or (take is not None and not valid_number(take))):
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
    is_missing = MissingMinutes(conn, pair)
    out, updates = [], []
    for r in rows:
        if (r.quality == QUALITY_OUTAGE and r.gap_reason is None
                and is_missing(r.bar_time)):
            updates.append(r.bar_time.isoformat())
            r = replace(r, gap_reason='missing')
        out.append(r)
    return out, updates


def pending_count(conn, *, with_bars=False):
    """やり直していない前の版の採点の数。移行前の DB でも読める。

    `with_bars` なら、退避した足が残っていてやり直せるものだけを数える。"""
    has_revisions = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='signal_score_revisions'").fetchone()
    query = ("SELECT COUNT(*) FROM signal_shadow sh "
             "WHERE state IN ('resolved','expired') AND rule_version < ?")
    if has_revisions:
        query += (" AND NOT EXISTS (SELECT 1 FROM signal_score_revisions r "
                  "WHERE r.shadow_id=sh.id AND r.rule_version=?)")
    if with_bars:
        query += (" AND EXISTS (SELECT 1 FROM ohlcv_slice_sets x WHERE x.shadow_id=sh.id "
                  "AND x.state='complete' AND x.purged_at IS NULL)")
    params = (signal_shadow.RULE_VERSION,) * (2 if has_revisions else 1)
    return conn.execute(query, params).fetchone()[0]


def _targets(conn):
    return conn.execute("""SELECT sh.id, sh.result_code, sh.pip_size, sh.spread_pips,
        d.decided_at, s.payload_json, s.pair, x.id, x.range_start, x.range_end,
        x.state, x.purged_at
        FROM signal_shadow sh JOIN signal_decisions d ON d.id=sh.decision_id
        JOIN signals s ON s.id=sh.signal_id LEFT JOIN ohlcv_slice_sets x ON x.shadow_id=sh.id
        WHERE sh.state IN ('resolved','expired') AND sh.rule_version < ?
        AND NOT EXISTS (SELECT 1 FROM signal_score_revisions r
                        WHERE r.shadow_id=sh.id AND r.rule_version=?)
        ORDER BY sh.id""", (signal_shadow.RULE_VERSION, signal_shadow.RULE_VERSION))


def _calculate(conn, target):
    ident, old, pip, spread_pips, decided, raw, pair, set_id, start, end, state, purged = target
    payload = _payload(raw)
    if payload is None:
        return None, 'payload', []
    direction, kind, requested, stop, take = payload
    t0 = signal_shadow.observation_start(_dt(decided))
    if set_id is None and kind == 'market' and t0 >= day_close_deadline(t0):
        return ShadowResolution('expired', 'no_fill', None, None, None, None,
                                day_close_deadline(t0)), None, []
    if set_id is None or state != 'complete' or purged is not None:
        return None, 'no_bars', []
    records = conn.execute(
        'SELECT bar_time,open,high,low,close,volume,source,quality,gap_reason '
        'FROM ohlcv_slices WHERE set_id=? ORDER BY bar_time', (set_id,)).fetchall()
    if not records:
        return None, 'no_bars', []
    rows = [SliceRow(_dt(r[0]), *r[1:]) for r in records]
    start, end = _dt(start), _dt(end)
    rows, updates = _classify(conn, set_id, pair, rows)
    if kind == 'market':
        deadline = day_close_deadline(t0)
    else:
        expiry = t0 + timedelta(hours=4)
        if not _covered(rows, t0, min(expiry, end), start, end):
            return None, 'insufficient_range', []
        selection_rows = rows
        if end < expiry:
            missing = open_minutes(max(t0, end), expiry)
            if missing:
                selection_rows = rows + [SliceRow(
                    missing[0], None, None, None, None, None, '', QUALITY_OUTAGE)]
        selection = select_limit_entry(
            selection_rows, t0=t0, requested_price=requested, direction=direction,
            spread=spread_pips * pip)
        deadline = selection.range_end
    if not _covered(rows, t0, deadline, start, end):
        return None, 'insufficient_range', []
    result = resolve_shadow(
        rows, direction=direction, kind=kind, requested_price=requested,
        stop_loss=stop, take_profit=take, spread=spread_pips * pip, t0=t0,
        pip_size=pip)
    return result, None, updates


def _write_result(conn, ident, set_id, result, updates):
    for stamp in updates:
        conn.execute("UPDATE ohlcv_slices SET gap_reason='missing' WHERE set_id=? "
                     "AND julianday(bar_time)=julianday(?) AND gap_reason IS NULL",
                     (set_id, stamp))
    def iso(value):
        return None if value is None else value.isoformat()
    conn.execute("""INSERT INTO signal_score_revisions(
        shadow_id,rule_version,state,result_code,entry_price,entry_at,exit_price,
        pnl_pips,resolved_at,insufficient_reason,gap_bars,gap_longest,computed_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ident, signal_shadow.RULE_VERSION, result.state, result.result_code,
         result.entry_price, iso(result.entry_at), result.exit_price, result.pnl_pips,
         iso(result.exit_at), result.insufficient_reason, result.gap_bars,
         result.gap_longest, datetime.now(timezone.utc).isoformat()))


def rescore(conn):
    """呼び出し元に未完了 transaction がない状態で実行する。"""
    if conn.in_transaction:
        raise ValueError('transaction already open')
    changed, skipped = Counter(), Counter()
    count = done = 0
    conn.execute('BEGIN IMMEDIATE')
    try:
        for target in _targets(conn):
            ident, old, *rest = target
            count += 1
            try:
                result, reason, updates = _calculate(conn, target)
                if reason:
                    skipped[reason] += 1
                    continue
                _write_result(conn, ident, target[7], result, updates)
            except Exception as exc:
                raise RescoreError(f'採点 id={ident}: {exc}') from exc
            done += 1
            if old != result.result_code:
                changed[(old, result.result_code)] += 1
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return RescoreResult(count, done, dict(changed), dict(skipped))


def run_command(root, *, yes):
    path = root / "data" / "agentic.db"
    if not path.is_file():
        print("DB がありません。", file=sys.stderr)
        return 1
    try:
        lock = acquire_instance_lock(root / 'data')
    except InstanceAlreadyRunning:
        print('daemon が稼働中です。停止してから実行してください。', file=sys.stderr)
        return 1
    try:
        conn = (connect_existing_rw if yes else connect_readonly)(path)
        try:
            if yes:
                init_db(conn)
            if not yes:
                print(f'対象: {pending_count(conn)} 件 (--yes で実行)')
            else:
                try:
                    result = rescore(conn)
                except RescoreError as exc:
                    print(f'やり直しを中止しました (何も書いていません): {exc}', file=sys.stderr)
                    return 1
                print(f'対象: {result.target} 件、やり直し: {result.rescored} 件、'
                      f'結果の変更: {sum(result.changed.values())} 件')
                for (before, after), number in sorted(result.changed.items()):
                    print(f'  {before} → {after}: {number} 件')
                for reason, label in [('no_bars', '足が無い'),
                                      ('insufficient_range', '範囲が足りない'),
                                      ('payload', 'payload が読めない')]:
                    print(f'  {label}: {result.skipped.get(reason, 0)} 件')
        except sqlite3.OperationalError as exc:
            print(f'DB を使えません (何も書いていません)。他の処理が終わってから'
                  f'実行してください: {exc}', file=sys.stderr)
            return 1
        finally:
            conn.close()
    finally:
        lock.close()
    return 0
