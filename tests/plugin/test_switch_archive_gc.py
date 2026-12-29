"""T4 (§1 L4): `plugin.switch.sweep_orphans` の archive GC 拡張 — 起動時
限定 tmp 回収 (⑥)、バイト/mission 数上限 GC (⑦)、path 不存在の再収束
(⑦′)、孤立 final の報告 (T4 変更点6)。ブリーフ「変更点」4・6、「テスト」節。
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.plugin import switch
from agentic_fx.store import candidate_archives
from agentic_fx.store import db as db_store

NOW = datetime(2026, 9, 10, tzinfo=timezone.utc)


@pytest.fixture
def env(tmp_path):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    conn = db_store.connect(tmp_path / "agentic.db")
    db_store.init_db(conn)
    return tmp_path, plugins_dir, conn


def _make_final(plugins_dir, mission_id, artifact_hash, *, size=64,
                readonly=True):
    final = plugins_dir / "_archive" / str(mission_id) / artifact_hash
    final.mkdir(parents=True)
    data = final / "plugin.py"
    data.write_bytes(b"x" * size)
    if readonly:
        data.chmod(0o400)
        final.chmod(0o500)
    return final


def _insert_row(conn, *, mission_id, artifact_hash, archive_path, name="cand"):
    return candidate_archives.insert(
        conn, mission_id=mission_id, name=name, content_hash="c",
        artifact_hash=artifact_hash, archive_path=archive_path, pair="USDJPY",
        metrics={"pf": 1.0}, now=NOW, commit=True)


# ---------------------------------------------------------------------------
# archive GC ⑥: startup 限定 tmp 回収
# ---------------------------------------------------------------------------


def test_sweep_orphans_removes_readonly_tmp_dir(env):
    tmp_path, plugins_dir, conn = env
    tmp_dir = plugins_dir / "_archive" / "1" / ".tmp-abc-1234"
    tmp_dir.mkdir(parents=True)
    f = tmp_dir / "plugin.py"
    f.write_bytes(b"y")
    f.chmod(0o400)
    tmp_dir.chmod(0o500)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert not tmp_dir.exists()


def test_sweep_orphans_tmp_symlink_is_unlinked_not_followed(env):
    tmp_path, plugins_dir, conn = env
    target = tmp_path / "outside_tmp_target"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    mission_dir = plugins_dir / "_archive" / "1"
    mission_dir.mkdir(parents=True)
    link = mission_dir / ".tmp-link-1"
    link.symlink_to(target, target_is_directory=True)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert not link.exists() and not link.is_symlink()
    assert target.exists()
    assert (target / "keep.txt").exists()


# ---------------------------------------------------------------------------
# 孤立 final の報告 (T4 変更点6)
# ---------------------------------------------------------------------------


def test_sweep_orphans_tmp_cleanup_failure_is_reported(env, monkeypatch):
    """ローカル T4 1 周目 #L12 (2026-09-10): tmp 回収 (⑥) の失敗は
    `sweep_archive_tmp_failed` activity に残す。`rmtree(ignore_errors=True)`
    が全てを飲むため、この枝に到達するのは `_chmod_tree_writable` 由来の
    `OSError` だけで、GC ⑦ の `rmtree_incomplete` (段 0 T4-7) とは別経路。
    ログを落とすと tmp が残り続けても誰も気づけない。"""
    tmp_path, plugins_dir, conn = env
    tmp_dir = plugins_dir / "_archive" / "1" / ".tmp-abc-1234"
    tmp_dir.mkdir(parents=True)
    (tmp_dir / "plugin.py").write_bytes(b"x")
    activity = ActivityLog(tmp_path / "activity.log")

    def failing_chmod_tree(path):
        raise OSError("simulated chmod failure")

    monkeypatch.setattr(switch, "_chmod_tree_writable", failing_chmod_tree)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                         activity=activity)

    assert tmp_dir.exists()
    log = (tmp_path / "activity.log").read_text()
    assert "sweep_archive_tmp_failed" in log
    assert str(tmp_dir) in log


def test_sweep_orphans_reports_orphan_final_without_deleting(env):
    tmp_path, plugins_dir, conn = env
    activity = ActivityLog(tmp_path / "activity.log")
    final = _make_final(plugins_dir, 1, "deadbeef" * 8, readonly=False)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                         activity=activity)

    assert final.exists()
    assert "archive_orphan_final" in (tmp_path / "activity.log").read_text()


def test_sweep_orphans_does_not_report_known_final_as_orphan(env):
    tmp_path, plugins_dir, conn = env
    activity = ActivityLog(tmp_path / "activity.log")
    artifact_hash = "cafebabe" * 8
    final = _make_final(plugins_dir, 1, artifact_hash, readonly=False)
    _insert_row(conn, mission_id=1, artifact_hash=artifact_hash,
               archive_path=f"plugins/_archive/1/{artifact_hash}")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                         activity=activity)

    assert final.exists()
    log_path = tmp_path / "activity.log"
    assert not log_path.exists() or "archive_orphan_final" not in log_path.read_text()


# ---------------------------------------------------------------------------
# archive の集計 (容量は目安で、写しは消さない)
# ---------------------------------------------------------------------------


def test_sweep_orphans_archive_gc_does_not_follow_symlink_mission_dir(env):
    tmp_path, plugins_dir, conn = env
    archive_root = plugins_dir / "_archive"
    archive_root.mkdir(parents=True)
    outside = tmp_path / "outside_mission"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    link = archive_root / "1"
    link.symlink_to(outside, target_is_directory=True)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert link.is_symlink()
    assert outside.exists()
    assert (outside / "keep.txt").exists()


def test_sweep_orphans_archive_gc_symlink_mission_dir_target_perms_untouched(env):
    """段 0 T4-8 pin (2026-09-10): symlink の mission dir は候補にも入れない。
    候補に入ると rmtree は symlink を拒むが、その前の `_chmod_tree_writable`
    が os.walk で link 先へ降りて外部の permission を書き換える。"""
    import stat
    tmp_path, plugins_dir, conn = env
    archive_root = plugins_dir / "_archive"
    archive_root.mkdir(parents=True)
    outside = tmp_path / "outside_mission"
    outside.mkdir()
    ro_file = outside / "keep.txt"
    ro_file.write_text("keep")
    ro_file.chmod(0o400)
    outside.chmod(0o500)
    (archive_root / "1").symlink_to(outside, target_is_directory=True)
    try:
        switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)
        assert stat.S_IMODE(ro_file.stat().st_mode) == 0o400
        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
    finally:
        outside.chmod(0o700)
        ro_file.chmod(0o600)


def test_sweep_orphans_archive_gc_ignores_non_numeric_dirs_and_index(env):
    tmp_path, plugins_dir, conn = env
    archive_root = plugins_dir / "_archive"
    archive_root.mkdir(parents=True)
    index_path = archive_root / "INDEX.md"
    index_path.write_text("| date | mission | status |\n")
    stray = archive_root / "not_a_mission"
    stray.mkdir()
    (stray / "f.txt").write_text("x")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert index_path.exists()
    assert stray.exists()


def test_chmod_tree_writable_ignores_symlink_top_level(env):
    """/code-review 2 周目 CR5 (2026-09-11): 起点が symlink なら何もしない
    (os.walk は followlinks=False でも起点 symlink の中へ降りる)。"""
    import stat
    from agentic_fx.plugin.version_store import chmod_tree_writable
    tmp_path, plugins_dir, conn = env
    outside = tmp_path / "outside"
    outside.mkdir()
    f = outside / "keep.txt"
    f.write_text("k")
    f.chmod(0o400)
    outside.chmod(0o500)
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    try:
        chmod_tree_writable(link)
        assert stat.S_IMODE(f.stat().st_mode) == 0o400
        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
    finally:
        outside.chmod(0o700)
        f.chmod(0o600)


def test_sweep_orphans_tmp_silent_rmtree_failure_is_reported(env, monkeypatch):
    """/code-review 2 周目 CR6 (2026-09-11): ⑥ の rmtree が黙って残しても
    `rmtree_incomplete` を報告する (⑦ と同型)。"""
    tmp_path, plugins_dir, conn = env
    tmp_dir = plugins_dir / "_archive" / "1" / ".tmp-abc-1"
    tmp_dir.mkdir(parents=True)
    (tmp_dir / "plugin.py").write_bytes(b"x")
    activity = ActivityLog(tmp_path / "activity.log")
    monkeypatch.setattr(switch.shutil, "rmtree",
                        lambda path, ignore_errors=False: None)
    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                         activity=activity)
    assert tmp_dir.exists()
    assert "rmtree_incomplete" in (tmp_path / "activity.log").read_text()


def test_sweep_orphans_reconcile_treats_symlink_path_as_missing(env):
    """/code-review 2 周目 CR8 (2026-09-11): ⑦′ の存在判定は symlink を
    辿らない (⑥⑦ と同じ規律)。symlink に差し替えられた archive_path は
    NULL に戻す。"""
    tmp_path, plugins_dir, conn = env
    h = "9" * 64
    real = _make_final(plugins_dir, 2, "a" * 64, readonly=False)
    link = plugins_dir / "_archive" / "1" / h
    link.parent.mkdir(parents=True)
    link.symlink_to(real, target_is_directory=True)
    _insert_row(conn, mission_id=1, artifact_hash=h,
               archive_path=f"plugins/_archive/1/{h}")
    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)
    row = conn.execute(
        "SELECT archive_path FROM candidate_archives WHERE mission_id=1"
    ).fetchone()
    assert row["archive_path"] is None
    assert link.is_symlink() and real.exists()


# ---------------------------------------------------------------------------
# archive GC ⑦′: path 不存在の再収束
# ---------------------------------------------------------------------------


def test_sweep_orphans_reconciles_row_whose_path_is_missing_on_disk(env):
    tmp_path, plugins_dir, conn = env
    h = "6" * 64
    _insert_row(conn, mission_id=1, artifact_hash=h,
               archive_path=f"plugins/_archive/1/{h}")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    row = conn.execute(
        "SELECT archive_path FROM candidate_archives WHERE mission_id=1"
    ).fetchone()
    assert row["archive_path"] is None


def test_sweep_orphans_does_not_touch_row_whose_path_exists(env):
    tmp_path, plugins_dir, conn = env
    h = "7" * 64
    _make_final(plugins_dir, 1, h, size=10, readonly=False)
    path = f"plugins/_archive/1/{h}"
    _insert_row(conn, mission_id=1, artifact_hash=h, archive_path=path)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    row = conn.execute(
        "SELECT archive_path FROM candidate_archives WHERE mission_id=1"
    ).fetchone()
    assert row["archive_path"] == path


# ---------------------------------------------------------------------------
# ローカル 2 周目 pin (2026-09-11)
# ---------------------------------------------------------------------------


def test_sweep_orphans_reconcile_db_failure_rolls_back_open_tx(env, monkeypatch):
    """ローカル 2 周目 #S4 (2026-09-11): ⑦′ の DB 失敗も rollback する
    (`clear_path(commit=False)` が 1 件成功した後に失敗すると、巻き戻さない
    限り呼び出し元 connection に未完了 tx が残り、次の起動時 reconcile の
    `BEGIN` が落ちる)。⑦ を走らせない形 (`archive_max_*` 既定の None) に
    したので、⑦′ の `conn.rollback()` だけを観測する — 既存テストは ⑦ 側の
    rollback に救われ、この行を削る変異を緑で通していた (実測 SURVIVED)。"""
    import sqlite3
    tmp_path, plugins_dir, conn = env
    (plugins_dir / "_archive").mkdir()
    ha, hb = "a" * 64, "b" * 64
    # dir は作らない = `archive_path` が非 NULL なのに disk に無い (⑦′ 対象)
    _insert_row(conn, mission_id=5, artifact_hash=ha,
                archive_path=f"plugins/_archive/5/{ha}")
    _insert_row(conn, mission_id=5, artifact_hash=hb,
                archive_path=f"plugins/_archive/5/{hb}", name="cand2")
    activity = ActivityLog(tmp_path / "activity.log")
    real_clear = candidate_archives.clear_path
    calls = {"n": 0}

    def flaky_clear(conn_, archive_id, *, commit=False):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise sqlite3.OperationalError("injected")
        return real_clear(conn_, archive_id, commit=commit)

    monkeypatch.setattr(switch.candidate_archives_store, "clear_path",
                        flaky_clear)
    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                         activity=activity)

    assert calls["n"] >= 2  # 2 件目で実際に失敗した
    assert not conn.in_transaction
    conn.execute("BEGIN IMMEDIATE")
    conn.rollback()
    log = (tmp_path / "activity.log").read_text()
    assert "sweep_archive_db_failed" in log and "phase=reconcile" in log


# ---------------------------------------------------------------------------
# 台帳に行のある写しは消さない・容量は起動時に数えて目安を超えたら警告する
# ---------------------------------------------------------------------------


def _log(tmp_path) -> str:
    path = tmp_path / "activity.log"
    return path.read_text() if path.exists() else ""


def _two_registered_finals(plugins_dir, conn):
    h1, h2 = "1" * 64, "2" * 64
    f1 = _make_final(plugins_dir, 1, h1, size=100, readonly=False)
    f2 = _make_final(plugins_dir, 2, h2, size=50, readonly=False)
    _insert_row(conn, mission_id=1, artifact_hash=h1,
                archive_path=f"plugins/_archive/1/{h1}")
    _insert_row(conn, mission_id=2, artifact_hash=h2,
                archive_path=f"plugins/_archive/2/{h2}")
    return f1, f2


def test_sweep_never_deletes_registered_finals_even_far_over_the_threshold(env):
    tmp_path, plugins_dir, conn = env
    f1, f2 = _two_registered_finals(plugins_dir, conn)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert f1.exists() and f2.exists()
    rows = conn.execute("SELECT archive_path FROM candidate_archives").fetchall()
    assert all(r["archive_path"] is not None for r in rows)


def test_sweep_does_not_delete_by_mission_count(env):
    tmp_path, plugins_dir, conn = env
    finals = []
    for mission_id in range(1, 61):
        h = f"{mission_id:064x}"
        finals.append(_make_final(plugins_dir, mission_id, h, size=1, readonly=False))
        _insert_row(conn, mission_id=mission_id, artifact_hash=h,
                    archive_path=f"plugins/_archive/{mission_id}/{h}")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)
    usage = switch.report_archive_usage(
        plugins_dir, now=NOW, archive_max_bytes=10_000)

    assert all(p.exists() for p in finals)
    assert usage.missions == 60 and usage.finals == 60
    rows = conn.execute("SELECT archive_path FROM candidate_archives").fetchall()
    assert len(rows) == 60
    assert all(r["archive_path"] is not None for r in rows)


def test_threshold_boundary_is_strictly_above_and_does_not_delete(env):
    tmp_path, plugins_dir, conn = env
    f1, f2 = _two_registered_finals(plugins_dir, conn)
    activity = ActivityLog(tmp_path / "activity.log")

    for limit in (151, 150):
        usage = switch.report_archive_usage(
            plugins_dir, now=NOW, activity=activity, archive_max_bytes=limit)
        assert usage.total_bytes == 150 and not usage.over
    assert "archive_over_threshold" not in _log(tmp_path)

    above = switch.report_archive_usage(
        plugins_dir, now=NOW, activity=activity, archive_max_bytes=149)
    assert above.over
    lines = [l for l in _log(tmp_path).splitlines() if "archive_over_threshold" in l]
    assert len(lines) == 1
    for field in ("total_bytes=150", "finals=2", "missions=2", "threshold_bytes=149"):
        assert field in lines[0]
    assert f1.exists() and f2.exists()


def test_a_zero_threshold_warns_only_when_the_archive_is_not_empty(env):
    tmp_path, plugins_dir, conn = env
    activity = ActivityLog(tmp_path / "activity.log")
    (plugins_dir / "_archive").mkdir(exist_ok=True)

    empty = switch.report_archive_usage(
        plugins_dir, now=NOW, activity=activity, archive_max_bytes=0)
    assert empty.total_bytes == 0 and not empty.over
    assert "archive_over_threshold" not in _log(tmp_path)

    _make_final(plugins_dir, 1, "a" * 64, size=1, readonly=False)
    one = switch.report_archive_usage(
        plugins_dir, now=NOW, activity=activity, archive_max_bytes=0)
    assert one.over and "archive_over_threshold" in _log(tmp_path)


def test_report_archive_usage_returns_none_without_a_plugins_dir(tmp_path):
    assert switch.report_archive_usage(tmp_path / "plugins", now=NOW) is None


def test_measure_archive_stats_each_regular_file_once(env, monkeypatch):
    tmp_path, plugins_dir, conn = env
    _make_final(plugins_dir, 1, "a" * 64, size=10, readonly=False)
    real_lstat = switch.os.lstat
    seen: list[str] = []

    def counting(path, *a, **k):
        seen.append(str(path))
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(switch.os, "lstat", counting)

    usage = switch.measure_archive(plugins_dir / "_archive", now=NOW)

    assert usage.total_bytes == 10
    assert len([p for p in seen if p.endswith("/plugin.py")]) == 1


def test_no_threshold_means_no_warning_and_no_deletion(env):
    tmp_path, plugins_dir, conn = env
    h = "3" * 64
    final = _make_final(plugins_dir, 1, h, size=10_000_000, readonly=False)
    _insert_row(conn, mission_id=1, artifact_hash=h,
                archive_path=f"plugins/_archive/1/{h}")
    activity = ActivityLog(tmp_path / "activity.log")

    usage = switch.report_archive_usage(
        plugins_dir, now=NOW, activity=activity, archive_max_bytes=None)

    assert final.exists() and not usage.over
    assert "archive_over_threshold" not in _log(tmp_path)


def test_usage_counts_orphan_finals_and_leftover_tmp_and_stale_but_not_index_or_symlinks(env, monkeypatch):
    tmp_path, plugins_dir, conn = env
    root = plugins_dir / "_archive"
    _make_final(plugins_dir, 1, "a" * 64, size=10, readonly=False)  # 孤立 final
    leftover = root / "1" / ".stale-x"
    leftover.mkdir()
    (leftover / "f").write_bytes(b"s" * 7)
    (root / "INDEX.md").write_text("i" * 1000)
    (root / "notnum").mkdir()
    (root / "notnum" / "f").write_bytes(b"n" * 1000)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big").write_bytes(b"o" * 5000)
    (root / "2").symlink_to(outside, target_is_directory=True)
    (root / "1" / ("a" * 64) / "link").symlink_to(outside / "big")
    kept_tmp = root / "3" / ".tmp-keep"  # 回収に失敗させて残す tmp
    kept_tmp.mkdir(parents=True)
    (kept_tmp / "f").write_bytes(b"t" * 5)

    def failing_chmod_tree(path):
        raise OSError("simulated chmod failure")

    monkeypatch.setattr(switch, "_chmod_tree_writable", failing_chmod_tree)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)
    usage = switch.report_archive_usage(
        plugins_dir, now=NOW, archive_max_bytes=10**9)

    assert (kept_tmp / "f").exists()  # 回収に失敗して残った
    assert usage.total_bytes == 22
    assert usage.finals == 1 and usage.missions == 2  # mission 3 は空でも数字名 dir
    assert usage.measure_failures == 0


def test_listing_or_stat_failure_is_counted_not_swallowed(env, monkeypatch):
    tmp_path, plugins_dir, conn = env
    _make_final(plugins_dir, 1, "a" * 64, size=10, readonly=False)
    _make_final(plugins_dir, 2, "b" * 64, size=10, readonly=False)
    activity = ActivityLog(tmp_path / "activity.log")
    real_lstat = switch.os.lstat

    def failing_lstat(path, *a, **k):
        if str(path).endswith("plugin.py") and "/_archive/1/" in str(path):
            raise PermissionError("injected")
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(switch.os, "lstat", failing_lstat)

    usage = switch.report_archive_usage(
        plugins_dir, now=NOW, activity=activity, archive_max_bytes=10**9)

    assert usage.measure_failures >= 1
    assert usage.total_bytes == 10  # 数えられた分だけ。不完全は failures で分かる
    assert "archive_measure_failed" in _log(tmp_path)


def test_root_listing_failure_is_counted(env, monkeypatch):
    tmp_path, plugins_dir, conn = env
    _make_final(plugins_dir, 1, "a" * 64, size=10, readonly=False)
    real_scandir = switch.os.scandir

    def failing_scandir(path="."):
        if Path(path).name == "_archive":
            raise PermissionError("injected")
        return real_scandir(path)

    monkeypatch.setattr(switch.os, "scandir", failing_scandir)

    usage = switch.measure_archive(plugins_dir / "_archive", now=NOW)

    assert usage.measure_failures >= 1


def test_no_archive_dir_gives_a_zero_usage(env):
    tmp_path, plugins_dir, conn = env

    usage = switch.report_archive_usage(plugins_dir, now=NOW)

    assert (usage.total_bytes, usage.finals, usage.missions,
            usage.measure_failures) == (0, 0, 0, 0)
    assert not usage.over


def test_floor_failed_candidate_without_approval_stays_readable_for_floor_remeasure(env):
    import importlib.util
    import sys
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "floor_remeasure_under_test", root / "scripts" / "floor_remeasure.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    tmp_path, plugins_dir, conn = env
    h = "f" * 64
    final = _make_final(plugins_dir, 9, h, size=20, readonly=False)
    _insert_row(conn, mission_id=9, artifact_hash=h,
                archive_path=f"plugins/_archive/9/{h}")  # 承認依頼は作っていない

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert final.exists()
    by_hash = mod.locate_artifact(plugins_dir, mod.Target(
        label="t", name="cand", content_hash="c", mission_id=9, artifact_hash=h))
    assert by_hash == (final, "archive")


def test_floor_remeasure_finds_an_unapproved_candidate_by_content_hash_after_sweep(env):
    import importlib.util
    import json
    import sys
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "floor_remeasure_under_test2", root / "scripts" / "floor_remeasure.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    tmp_path, plugins_dir, conn = env
    h = "e" * 64
    final = _make_final(plugins_dir, 8, h, size=20, readonly=False)
    (final / "meta.json").write_text(json.dumps({"content_hash": "cc"}))
    _insert_row(conn, mission_id=8, artifact_hash=h,
                archive_path=f"plugins/_archive/8/{h}")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    found = mod.locate_artifact(plugins_dir, mod.Target(
        label="t", name="cand", content_hash="cc", mission_id=8))
    assert found == (final, "archive")


def test_version_and_archive_both_survive_a_revoke_and_the_next_sweep(env):
    from agentic_fx.plugin import deploy_disable
    from tests.plugin.conftest import SETTINGS
    from tests.plugin.test_deploy_disable import (
        _approve, _link_live, _version_with_kind)
    tmp_path, plugins_dir, conn = env
    version = _version_with_kind(plugins_dir, "sma", "a" * 64, kind="indicator")
    content, artifact, _ = _approve(conn, "sma", version, now=NOW)
    live = _link_live(plugins_dir, "sma", version)
    archive = _make_final(plugins_dir, 4, artifact, size=30, readonly=False)
    _insert_row(conn, mission_id=4, artifact_hash=artifact,
                archive_path=f"plugins/_archive/4/{artifact}", name="sma")
    deploy_disable.disable_plugin(
        conn, plugins_dir, "sma", revoke=False, force=False, now=NOW,
        settings=SETTINGS)
    outcome = deploy_disable.revoke_version(
        conn, plugins_dir, "sma", content_hash=content, now=NOW)
    assert outcome.outcome == "revoked"
    assert not live.is_symlink()

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert version.is_dir()
    assert archive.is_dir()
    row = conn.execute(
        "SELECT archive_path FROM candidate_archives WHERE mission_id=4").fetchone()
    assert row["archive_path"] == f"plugins/_archive/4/{artifact}"


# ---------------------------------------------------------------------------
# symlink の先は消さない
# ---------------------------------------------------------------------------


def _outside_tree(root: Path, *parts: str) -> Path:
    """`root/parts...` に読み取り専用の file を置く。"""
    leaf = root.joinpath(*parts)
    leaf.mkdir(parents=True)
    victim = leaf / "keep.txt"
    victim.write_text("keep")
    victim.chmod(0o400)
    return victim


def _assert_untouched(victim: Path):
    assert victim.exists()
    assert victim.stat().st_mode & 0o777 == 0o400


@pytest.mark.parametrize("level,entry", [
    ("versions", "v1"), ("versions", "v1.tmp-1"),
    ("name", "v1"), ("name", "v1.tmp-1"),
    ("version", "v1"), ("version", "v1.tmp-1"),
])
def test_sweep_orphans_versions_symlink_is_left_alone_and_reported(
        env, level, entry):
    tmp_path, plugins_dir, conn = env
    versions = plugins_dir / ".versions"
    outside = tmp_path / "outside"
    if level == "versions":
        victim = _outside_tree(outside, "alpha", entry)
        link, target = versions, outside
    elif level == "name":
        victim = _outside_tree(outside, entry)
        link, target = versions / "alpha", outside
    else:
        victim = _outside_tree(outside)
        link, target = versions / "alpha" / entry, outside
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=True)
    other = None
    if level != "versions":
        other = versions / "beta" / "orphan"
        other.mkdir(parents=True)
    activity = ActivityLog(tmp_path / "activity.log")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                         activity=activity)

    _assert_untouched(victim)
    assert link.is_symlink()
    assert other is None or not other.exists()
    lines = [ln for ln in (tmp_path / "activity.log").read_text().splitlines()
             if "sweep_orphan_version_failed" in ln]
    assert len(lines) == 1 and str(link) in lines[0]


def test_sweep_orphans_version_symlink_without_activity_is_left_alone(env):
    tmp_path, plugins_dir, conn = env
    victim = _outside_tree(tmp_path / "outside", "v1")
    (plugins_dir / ".versions").mkdir()
    (plugins_dir / ".versions" / "alpha").symlink_to(tmp_path / "outside")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    _assert_untouched(victim)


def test_sweep_orphans_does_not_chmod_through_file_symlink_in_version(env):
    tmp_path, plugins_dir, conn = env
    victim = _outside_tree(tmp_path / "outside")
    version = plugins_dir / ".versions" / "alpha" / "v1"
    version.mkdir(parents=True)
    (version / "link.py").symlink_to(victim)

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)

    assert not version.exists()
    _assert_untouched(victim)


@pytest.mark.parametrize("dirname,parts,event", [
    ("_staging", ("1", "cand"), "sweep_orphan_staging_failed"),
    ("_archive", ("1", ".tmp-a-1"), "sweep_archive_tmp_failed"),
    (".locks", (), "sweep_locks_failed"),
])
def test_sweep_orphans_symlinked_work_dir_is_left_alone_and_reported(
        env, dirname, parts, event):
    tmp_path, plugins_dir, conn = env
    outside = tmp_path / "outside"
    victim = _outside_tree(outside, *parts)
    if dirname == ".locks":
        victim = victim.rename(outside / "other.lock")
        # 読み取り専用だと lock を開けず、削除の手前で止まってしまう
        victim.chmod(0o600)
    (plugins_dir / dirname).symlink_to(outside, target_is_directory=True)
    activity = ActivityLog(tmp_path / "activity.log")

    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                         activity=activity)

    assert victim.exists()
    if dirname != ".locks":
        _assert_untouched(victim)
    lines = [ln for ln in (tmp_path / "activity.log").read_text().splitlines()
             if event in ln]
    assert len(lines) == 1


def test_sweep_orphans_continues_past_unlistable_version_names(env):
    tmp_path, plugins_dir, conn = env
    versions = plugins_dir / ".versions"
    unreadable = versions / "closed"
    unreadable.mkdir(parents=True)
    (versions / "a-file").write_text("x")
    orphans = [versions / name / entry for name in ("alpha", "zeta")
               for entry in ("v1", "v1.tmp-1")]
    for orphan in orphans:
        orphan.mkdir(parents=True)
    leftover = plugins_dir / "_archive" / "1" / ".tmp-a-1"
    leftover.mkdir(parents=True)
    activity = ActivityLog(tmp_path / "activity.log")
    unreadable.chmod(0)
    try:
        switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW,
                             activity=activity)
    finally:
        unreadable.chmod(0o700)

    assert not [p for p in [*orphans, leftover] if p.exists()]
    log = (tmp_path / "activity.log").read_text()
    assert f"path={versions / 'a-file'} " in log
    assert f"path={unreadable} " in log


def test_sweep_removes_a_finished_but_unpublished_version(env):
    """書き終えて読み取り専用にした後に落ちた残骸も消す。"""
    root, plugins_dir, conn = env[:3]
    left = plugins_dir / ".versions" / "sma" / f"{'a' * 64}.tmp-1"
    left.mkdir(parents=True)
    (left / "plugin.py").write_text("x = 1\n")
    (left / "plugin.py").chmod(0o400)
    left.chmod(0o500)
    switch.sweep_orphans(conn, plugins_root=plugins_dir, now=NOW)
    assert not left.exists()
