"""採点の集計の読み手: view を読み、成績と合否は今の版だけ、欠けと理由の内訳を出す。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_fx import weekly_review, weekly_review_report, weekly_review_stops
from agentic_fx.loops import econ_signal_report as esr
from agentic_fx.ops import performance_view, service, supervise_view
from agentic_fx.plugin import read_model_inputs
from agentic_fx.store import signal_forward as sf
from agentic_fx.store import signal_shadow as ss
from agentic_fx.store import weekly_review as week_store
from tests.store.forward_world import NOW, Maker, open_db, target

OLD = ss.RULE_VERSION - 1


@pytest.fixture
def conn(tmp_path):
    c = open_db(tmp_path / "f.db")
    yield c
    c.close()


@pytest.fixture
def make(conn):
    return Maker(conn)


def summary(conn, **kw):
    return sf.forward_summary(conn, target(), now=NOW, **kw)


def set_score(conn, shadow_id, *, version=None, gap=None, reason=None):
    conn.execute("UPDATE signal_shadow SET rule_version=COALESCE(?, rule_version), "
                 "gap_bars=?, gap_longest=?, insufficient_reason=? WHERE id=?",
                 (version, gap, None if gap is None else min(gap, 1), reason, shadow_id))
    conn.commit()


def revise_to_tp(conn, shadow_id, *, at, pnl=50.0, gap=1):
    stamp = (at + timedelta(minutes=30)).isoformat()
    conn.execute(
        "INSERT INTO signal_score_revisions (shadow_id,rule_version,state,result_code,"
        "entry_price,entry_at,exit_price,pnl_pips,resolved_at,gap_bars,gap_longest,computed_at) "
        "VALUES (?,?,'resolved','tp',150.0,?,150.5,?,?,?,?,?)",
        (shadow_id, ss.RULE_VERSION, stamp, pnl, stamp, gap, min(gap, 1),
         (NOW + timedelta(days=30)).isoformat()))
    conn.commit()


def revised_world(conn, make):
    """元はデータ不足、やり直しは tp の採否 1 件。"""
    at = NOW - timedelta(days=1)
    shadow_id = make.decide(at=at, result="data_insufficient")
    set_score(conn, shadow_id, version=OLD, reason="unknown_gap")
    revise_to_tp(conn, shadow_id, at=at)
    return shadow_id


def judged_week(conn, monkeypatch):
    monkeypatch.setattr(weekly_review, "targets_as_of",
                        lambda inputs, close_at: weekly_review.TargetsAsOf([target()]))
    monkeypatch.setattr(weekly_review, "_inventory",
                        lambda inputs, settings, at: (week_store.INVENTORY_NORMAL, None, []))
    done = weekly_review.evaluate_week(conn, date(2027, 1, 29), NOW, evaluated_at=NOW,
                                       inputs=None, settings=None)
    week_store.commit_week(conn, done.record, done.strategies, done.inventory)
    return done


# ---------------------------------------------------------------- view を読む

def test_every_reader_counts_the_revised_score_the_same_way(conn, make, monkeypatch):
    revised_world(conn, make)
    monkeypatch.setattr(read_model_inputs, "forward_targets_reader",
                        lambda root: lambda c: [target()])

    out = summary(conn)
    assert (out["series"]["all"]["n"], out["series"]["all"]["wins"]) == (1, 1)
    assert (out["outcomes"]["tp"], out["outcomes"]["data_insufficient"]) == (1, 0)

    status = esr.shadow_status(conn)
    assert [(r["result_code"], r["n"], r["avg_pnl_pips"]) for r in status] == [("tp", 1, 50.0)]
    projected = service._econ_shadow(status)
    assert [(r["result_code"], r["n"]) for r in projected] == [("tp", 1)]

    facts = esr.collect_report_facts(conn, now=NOW, capacity=None, worker=None,
                                     forward_targets=lambda c: [target()])
    assert facts["forward"][0]["series"]["all"]["wins"] == 1
    assert [r["result_code"] for r in facts["shadow"]] == ["tp"]

    page = performance_view._forward_section(conn, Path("."), NOW, None)
    assert page["strategies"][0]["series"]["all"]["wins"] == 1
    supervised = supervise_view.strategies(conn, lambda: None, plugins_root=Path("."), now=NOW)
    assert supervised["strategies"][0]["forward"]["series"]["all"]["wins"] == 1

    done = judged_week(conn, monkeypatch)
    assert (done.strategies[0].n, done.strategies[0].wins) == (1, 1)
    body = weekly_review_report.render_report(conn, "2027-01-29")
    assert "全採否: N=1 勝/負/分=1/0/0" in body and "data_insufficient=0" in body


def test_a_revision_is_shown_as_of_the_time_of_the_original_score(conn, make):
    revised_world(conn, make)
    at = NOW - timedelta(days=1)
    before = sf.forward_summary(conn, target(), now=at + timedelta(minutes=45))
    assert before["outcomes"]["tp"] == 0 and before["outcomes"]["unterminated"] == 1
    assert summary(conn)["outcomes"]["tp"] == 1


# ---------------------------------------------------------------- 版

def test_a_revision_that_closes_later_than_the_original_time_is_already_counted(conn, make):
    at = NOW - timedelta(days=1)
    shadow_id = make.decide(at=at, result="data_insufficient")
    set_score(conn, shadow_id, version=OLD)
    revise_to_tp(conn, shadow_id, at=at)
    scored = datetime.fromisoformat(conn.execute(
        "SELECT updated_at FROM signal_shadow WHERE id=?", (shadow_id,)).fetchone()[0])
    conn.execute("UPDATE signal_score_revisions SET resolved_at=?",
                 ((scored + timedelta(hours=5)).isoformat(),))
    out = sf.forward_summary(conn, target(), now=scored + timedelta(minutes=1))
    assert out["series"]["all"]["n"] == 1 and out["holes"]["unterminated"] == 0


def test_an_original_score_counts_only_from_the_time_it_closed(conn, make):
    shadow_id = make.decide(at=NOW - timedelta(days=1), result="tp")
    conn.execute("UPDATE signal_shadow SET resolved_at=? WHERE id=?",
                 ((NOW + timedelta(minutes=5)).isoformat(), shadow_id))
    conn.commit()
    assert summary(conn)["outcomes"]["tp"] == 0
    later = NOW + timedelta(minutes=5)
    assert sf.forward_summary(conn, target(), now=later)["outcomes"]["tp"] == 1


def three_worlds(conn, make, versions):
    for i, version in enumerate(versions):
        shadow_id = make.decide(at=NOW - timedelta(days=i + 1), pnl=-100.0 if version == OLD
                                else 100.0, result="sl" if version == OLD else "tp")
        set_score(conn, shadow_id, version=version)


@pytest.mark.parametrize("versions, n, wins, legacy", [
    ([OLD] * 6, 0, 0, 6),
    ([OLD] * 3 + [ss.RULE_VERSION] * 6, 6, 6, 3),
    ([ss.RULE_VERSION] * 6, 6, 6, 0)])
def test_only_the_current_rule_is_scored_and_the_rest_is_only_counted(
        conn, make, versions, n, wins, legacy):
    three_worlds(conn, make, versions)
    out = summary(conn, judgement_inputs=True)
    allv = out["series"]["all"]
    assert (allv["n"], allv["scored"], allv["wins"], allv["losses"]) == (n, n, wins, 0)
    assert allv["pips_sum"] == 100.0 * n
    assert allv.get("legacy_rule_count", 0) == out.get("legacy_rule_count", 0) == legacy
    assert ("legacy_rule_count" in allv) is bool(legacy)
    assert out["short_term"]["n"] == n
    assert (out["concentration"]["days"] > 0) is bool(n)
    # 結果に依らない項目は版で変わらない
    assert out["decisions"]["total"] == len(versions) and out["reach"]["rate"] == 1.0
    text = esr._forward_values(allv)
    assert (f"旧規則 {legacy}件は除く" in text) is bool(legacy)
    status = esr.shadow_status(conn)
    assert sum(r.get("legacy_rule_count", 0) for r in status) == legacy
    assert all(r.get("legacy_rule_count") != 0 for r in status)
    for row in status:
        if row["result_code"] == "sl":
            assert row["avg_pnl_pips"] is None


@pytest.mark.parametrize("versions, sign", [
    ([OLD] * 40, "insufficient"),
    ([OLD] * 40 + [ss.RULE_VERSION] * 31, "above_floor"),
    ([ss.RULE_VERSION] * 31, "above_floor")])
def test_the_weekly_judgement_never_uses_the_old_rule(conn, make, monkeypatch, versions, sign):
    for i, version in enumerate(versions):
        old = version == OLD
        shadow_id = make.decide(at=NOW - timedelta(days=1, hours=i * 24),
                                pnl=-100.0 if old else 100.0, result="sl" if old else "tp")
        set_score(conn, shadow_id, version=version)
    done = judged_week(conn, monkeypatch)
    current = sum(v != OLD for v in versions)
    assert (done.strategies[0].n, done.strategies[0].sign) == (current, sign)
    body = weekly_review_report.render_report(conn, "2027-01-29")
    if current != len(versions):
        assert f"旧規則 {len(versions) - current}件は除く" in body


def test_old_rule_decisions_do_not_fill_the_required_span(conn, make, monkeypatch):
    for i in range(31):
        set_score(conn, make.decide(at=NOW - timedelta(hours=i + 1), pnl=100.0), gap=0)
    set_score(conn, make.decide(at=NOW - timedelta(days=60), pnl=100.0), version=OLD)
    done = judged_week(conn, monkeypatch)
    assert (done.strategies[0].n, done.strategies[0].sign) == (31, "insufficient")


def test_an_old_score_with_an_unreadable_time_does_not_start_the_span(conn, make):
    shadow_id = make.decide(at=NOW - timedelta(days=60), result="data_insufficient")
    set_score(conn, shadow_id, version=OLD)
    conn.execute("UPDATE signal_shadow SET updated_at='unreadable' WHERE id=?", (shadow_id,))
    recent = NOW - timedelta(days=2)
    make.decide(at=recent, result="sl")
    out = summary(conn, judgement_inputs=True)
    assert out["holes"]["as_of_unknown"] == 1
    assert datetime.fromisoformat(out["sample_since"]) == recent


def test_a_newer_rule_turns_todays_scores_into_old_ones(conn, make, monkeypatch):
    make.decide(at=NOW - timedelta(days=1))
    monkeypatch.setattr(ss, "RULE_VERSION", ss.RULE_VERSION + 1)
    allv = summary(conn)["series"]["all"]
    assert (allv["n"], allv["legacy_rule_count"]) == (0, 1)


# ---------------------------------------------------------------- 理由と欠け

def seeded_gaps(conn, make):
    day = iter(range(1, 90))

    def add(**kw):
        return make.decide(at=NOW - timedelta(hours=next(day) * 3), **kw)
    for pnl in (100.0, 50.0, -100.0):
        set_score(conn, add(pnl=pnl), gap=2)
    for _ in range(5):
        set_score(conn, add(pnl=50.0), gap=0)
    add(pnl=100.0)                                            # 欠けの記録が無い
    set_score(conn, add(pnl=100.0), version=OLD, gap=3)       # 前の版はどちらにも入れない
    for reason in ("conflict", "conflict", None, "surprise"):
        set_score(conn, add(result="data_insufficient"), reason=reason)


def test_the_reasons_and_the_two_gap_groups_are_counted(conn, make):
    seeded_gaps(conn, make)
    out = summary(conn)
    reasons = out["holes"]["data_insufficient_reasons"]
    assert reasons == {"conflict": 2, "unrecorded": 1, "other": 1}
    assert sum(reasons.values()) == out["holes"]["data_insufficient"]
    gap = out["series"]["all"]["gap"]
    assert gap["with"] == {"n": 3, "avg_r": pytest.approx(0.5 / 3), "level": "none"}
    assert gap["without"] == {"n": 5, "avg_r": pytest.approx(0.5), "level": "reference"}
    assert "gap" not in out["series"]["accept"]
    assert esr.score_notes(out["series"]["all"], out["holes"]) == [
        "欠けを飛ばした採点 3 件 (平均 –)、欠けなし 5 件 (平均 +0.50R 参考)",
        "データ不足の理由: 値の食い違い 2 件、記録なし 1 件、その他 1 件"]


def test_the_reasons_and_gaps_reach_every_surface(conn, make, monkeypatch):
    seeded_gaps(conn, make)
    note, reason = "欠けを飛ばした採点 3 件", "値の食い違い 2 件"
    facts = esr.collect_report_facts(conn, now=NOW, capacity=None, worker=None,
                                     forward_targets=lambda c: [target()])
    daily = "\n".join(esr._forward_lines(facts["forward"]))
    assert note in daily and reason in daily
    row = next(r for r in facts["shadow"] if r["result_code"] == "data_insufficient"
               and r["decision"] == "accept")
    assert row["insufficient_reasons"] == {"conflict": 2, "unrecorded": 1, "other": 1}
    projected = service._econ_shadow(facts["shadow"])
    text = "\n".join(esr.format_econ_lines({"shadow": projected}))
    assert "理由: 値の食い違い 2 件" in text

    forward = supervise_view._forward(facts["forward"][0])
    assert forward["series"]["all"]["gap"]["with"]["n"] == 3
    assert forward["holes"]["data_insufficient_reasons"]["conflict"] == 2

    judged_week(conn, monkeypatch)
    body = weekly_review_report.render_report(conn, "2027-01-29")
    assert note in body and reason in body
    stored = week_store.strategies_of(conn, "2027-01-29")[0]
    card = weekly_review_stops._reason_text("2027-01-29", stored)
    assert note in card and reason in card and "旧規則の採点 1 件は含めていません" in card

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "afx-ops"))
    from afx_ops.web import perf_pages, render
    cell = perf_pages._forward_holes(facts["forward"][0])
    assert note in cell and "データ不足 4 (値の食い違い 2 件" in cell
    html = render._econ_section({"econ_signal": {"shadow": projected}})
    assert "理由: 値の食い違い 2 件" in html


def test_the_projection_does_not_pass_unknown_reason_words():
    rows = [{"result_code": "data_insufficient", "n": 3,
             "insufficient_reasons": {"conflict": 1, "<secret>": 2, "invalid": "x"}}]
    assert service._econ_shadow(rows)[0]["insufficient_reasons"] == {"conflict": 1, "other": 2}


def test_nothing_is_added_when_there_is_no_gap_and_no_shortage(conn, make, monkeypatch):
    for i in range(6):
        set_score(conn, make.decide(at=NOW - timedelta(days=i + 1)), gap=0)
    out = summary(conn)
    assert "gap" not in out["series"]["all"]
    assert "data_insufficient_reasons" not in out["holes"]
    assert esr.score_notes(out["series"]["all"], out["holes"]) == []
    assert all("insufficient_reasons" not in r for r in esr.shadow_status(conn))
    judged_week(conn, monkeypatch)
    body = weekly_review_report.render_report(conn, "2027-01-29")
    assert "欠け" not in body and "データ不足の理由" not in body


def test_a_week_stored_before_these_fields_is_still_readable():
    series = {"n": 40, "avg_r": -0.3, "legacy_rule_count": 2}
    assert esr.score_notes(series, {"data_insufficient": 3}) == []
    card = weekly_review_stops._reason_text(
        "2027-01-29", {"series": {"all": series}, "n": 40, "reasons": []})
    assert "旧規則" not in card
    full = {**series, "wins": 1, "losses": 1, "flats": 0, "r_unknown": 0, "level": "normal",
            "pf": 1.0, "pf_state": "computed"}
    assert "採点規則が混在、旧規則 2件" in esr._forward_values(full)


def test_weekly_origin_precedes_window_but_counts_do_not(conn, make):
    early = NOW - timedelta(days=100)
    make.decide(at=early)
    for i in range(30):
        make.decide(at=NOW - timedelta(days=20, hours=-i))
    out = summary(conn, judgement_inputs=True)
    assert out['sample_since'] == early.isoformat()
    assert out['first_decided_at'] == early.isoformat()
    assert out['series']['all']['n'] == 30
    assert weekly_review.judge(out, end=NOW).sign == 'above_floor'
    assert 'sample_since' not in summary(conn)


@pytest.mark.parametrize('bad,total,expected', [(1, 5, True), (4, 20, True),
                                                  (3, 20, False), (4, 4, False)])
def test_unscored_share_boundaries(conn, make, bad, total, expected):
    for i in range(total):
        make.decide(at=NOW - timedelta(days=1, minutes=i),
                    result='data_insufficient' if i < bad else 'tp')
    out = summary(conn, judgement_inputs=True)
    assert out['unscored_share'] == {'unscored': bad, 'total': total}
    assert ('unscored_share' in weekly_review.judge(out, end=NOW).reasons) == expected


def test_origin_excludes_prior_generation_future_unreadable_and_old(conn, make):
    begin = NOW - timedelta(days=120)
    make.decide(at=NOW - timedelta(days=110), signal_at=begin - timedelta(days=1))
    old = make.decide(at=NOW - timedelta(days=105), result='data_insufficient')
    set_score(conn, old, version=OLD)
    conn.execute("UPDATE signal_shadow SET updated_at='bad' WHERE id=?", (old,))
    unreadable = make.decide(at=NOW - timedelta(days=103))
    conn.execute("UPDATE signal_decisions SET decided_at='bad' WHERE id=(SELECT decision_id FROM signal_shadow WHERE id=?)", (unreadable,))
    make.decide(at=NOW + timedelta(days=1))
    expected = NOW - timedelta(days=100)
    make.decide(at=expected)
    out = sf.forward_summary(conn, target(started=begin), now=NOW, judgement_inputs=True)
    assert out['sample_since'] == expected.isoformat()
    assert out['first_decided_at'] == (NOW - timedelta(days=105)).isoformat()


def test_unscored_classification_order_and_saved_reasons(conn, make, monkeypatch):
    for old, unknown in ((True, True), (True, False), (False, True), (False, False)):
        sid = make.decide(at=NOW - timedelta(days=1), result='data_insufficient')
        set_score(conn, sid, version=OLD if old else ss.RULE_VERSION, reason='surprise')
        if unknown:
            conn.execute("UPDATE signal_shadow SET updated_at='bad' WHERE id=?", (sid,))
    make.decide(at=NOW - timedelta(days=1), result='no_fill')
    make.decide(at=NOW - timedelta(days=1), result=None)
    make.decide(at=NOW - timedelta(days=1), stop_loss=150.0)
    make.signal(at=NOW - timedelta(days=1), status='abandoned', reason='freshness_expired')
    for _ in range(2):
        make.decide(at=NOW - timedelta(days=1))
    out = summary(conn, judgement_inputs=True)
    assert out['unscored_share'] == {'unscored': 3, 'total': 5}
    done = judged_week(conn, monkeypatch)
    saved = week_store.strategies_of(conn, '2027-01-29')[0]
    assert saved['decisions']['unscored_share'] == {'unscored': 3, 'total': 5}
    assert saved['decisions']['sample_since'] == out['sample_since']
    assert '採点できない採否が多い (3/5 件)' in weekly_review_report.render_report(conn, '2027-01-29')
    assert '採点できない採否が多い (3/5 件)' in weekly_review_stops._reason_text('2027-01-29', saved)


@pytest.mark.parametrize('reason', [*ss.INSUFFICIENT_REASONS, None, 'surprise'])
def test_every_data_insufficient_reason_counts_as_unscored(conn, make, reason):
    sid = make.decide(at=NOW - timedelta(days=1), result='data_insufficient')
    set_score(conn, sid, reason=reason)
    assert summary(conn, judgement_inputs=True)['unscored_share'] == {'unscored': 1, 'total': 1}


def test_long_generation_negative_strategy_is_stop_candidate_despite_unscored(conn, make, monkeypatch):
    make.decide(at=NOW - timedelta(days=100))
    for i in range(30):
        make.decide(at=NOW - timedelta(days=20, minutes=i), pnl=-50.0, result='sl')
    for i in range(8):
        make.decide(at=NOW - timedelta(days=1, minutes=i), result='data_insufficient')
    done = judged_week(conn, monkeypatch)
    row = done.strategies[0]
    assert row.sign == 'stop_candidate' and 'unscored_share' in row.reasons
