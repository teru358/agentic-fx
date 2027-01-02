"""取引以外の知らせの見出し (種別の行 + 番号・対象・実施内容の行) の表。全文の一致で見る。"""
from __future__ import annotations

import pytest

from afx_ops.gate import improve_render, render, reconcile, request_card
from afx_ops.gate.improve_render import (render_improve_finish, render_improve_start,
                                         validate_improve_run)
from afx_ops.gate.render import (BODY_CHARS, notice_heading, render_approval, render_event,
                                 render_terminal)
from afx_ops.gate.state import ApprovalRecord

CATEGORIES = ("[承認]", "[依頼]", "[配備]", "[ニュース]", "[警告]", "[回復]", "[運用]", "[改善]")
TS = "2027-01-02T00:00:00+00:00"
HINT = "SSH の端末から `afx ctl status` を確認してください。"


def _record(key: int = 170) -> ApprovalRecord:
    return ApprovalRecord(approval_id=key, message_id=101, guild_id=1, channel_id=2,
                          payload_sha256="a" * 64, display_generation=1, state="fresh")


def _event(code: str, fields: dict, ref: str = "instance") -> dict:
    return {"id": 9, "ts": TS, "code": code, "ref": ref, "fields": fields}


# ---------------------------------------------------------------- event

def approval(state, *, kind="strategy", decision="approve", by="api:ops-bot", **extra):
    return _event("approval_state_changed", {"state": state, "decision_code": decision,
                                             "decided_by": by, "plugin_kind": kind, **extra},
                  "approval:170")


def reeval(state, phase=None, decision="approve"):
    return approval(state, candidate_origin="reevaluation", deploy_phase=phase,
                    decision=decision, by="api:supervisor")


def job(kind, state, reason=None):
    return _event("job_state_changed", {"job_kind": kind, "state": state, "result_code": reason},
                  "job:" + "a" * 32)


def guard(kind, state, generation=None):
    return _event("guard_state_changed",
                  {"guard_kind": kind, "state": state, "generation": generation})


def health(component, code):
    return _event("service_health_changed", {"component_code": component, "health_code": code})


def deploy(action, state="done", revoked=0, by="api:supervisor", name="sma_cross"):
    return _event("plugin_deploy_changed",
                  {"action": action, "state": state, "plugin": name, "revoked": revoked,
                   "decided_by": by}, "deploy:3")


def asked(state, kind="settings_apply"):
    return _event("request_state_changed", {"kind": kind, "state": state, "origin": "supervisor"},
                  "request:18")


def news(state, *, name="marketpulse", days=None, line=None, empty=0):
    return _event("news_source_freshness",
                  {"name": name, "state": state, "days": days, "line_days": line,
                   "empty": empty}, "news:3")


CHECK = "反映まで済んだかは、依頼のカードか確認画面で確かめてください。"
S = r"戦略 sma\_cross"
A = f"[承認]\n#170 {S} - "
NAME = {"plugin_name": "sma_cross"}
EVENTS = {
    "承認_配備": (approval("approved"), NAME, A + "承認・配備しました (経路: Discord)"),
    "承認_指標": (approval("approved", kind="indicator"), {"plugin_name": "rsi"},
              "[承認]\n#170 指標 rsi - 承認・配備しました (経路: Discord)"),
    "承認_名前なし": (approval("approved", by=None), {}, "[承認]\n#170 - 承認・配備しました (経路: 不明)"),
    "承認_却下": (approval("rejected", by="api:ops-web-write"), NAME, A + "却下しました (経路: web)"),
    "承認_期限切れ": (approval("expired"), NAME, A + "期限切れになりました"),
    "承認_取消し": (approval("invalidated", decision="revoke"), NAME,
               A + "承認が取り消されました (版の失効)"),
    "承認_未知の状態": (approval("e_x"), NAME, A + r"状態が変わりました (e\_x)"),
    "再評価_承認": (reeval("approved"), NAME,
               A + "再評価の根拠を差し替えました (経路: MCP)\n"
               "再評価の結果で承認の根拠を差し替えました (配備は変わりません)。"),
    "再評価_却下_停止": (reeval("rejected", "done", "reject"), NAME,
                  A + "却下し、配備を停止しました (経路: MCP)\n却下し、配備を停止しました。"),
    "再評価_却下_やり直し": (reeval("rejected", "needs_retry", "reject"), NAME,
                    A + "却下しました (後始末が未完) (経路: MCP)\n"
                    "却下しました。取引は止まりましたが symlink を外せていません。"
                    r"\`afx plugin disable sma\_cross\` で完了してください。"),
    "再評価_却下_想定外": (reeval("rejected", "foreign", "reject"), NAME,
                   A + "却下しました (後始末が未完) (経路: MCP)\n"
                   r"却下しました。取引は止まりましたが plugins\/sma\_cross が想定と違うため"
                   "外していません。確認してください。"),
    "再評価_無効": (reeval("invalidated", decision="reject"), NAME,
               A + "再評価の依頼を無効にしました\n"
               "依頼が古いため無効にしました。配備は変えていません。再評価をやり直してください。"
               r"配備を止めるなら \`afx plugin disable sma\_cross\`。"),
    "配備_停止": (deploy("disabled", by="api:supervisor"), {},
              "[配備]\nsma\\_cross - 停止しました (経路: MCP)"),
    "配備_戻し": (deploy("rolled_back", revoked=1), {},
              "[配備]\nsma\\_cross - 前の版に戻しました (版も失効) (経路: MCP)"),
    "配備_退避": (deploy("retired", by="shell"), {},
              "[配備]\nsma\\_cross - 旧式の配置を退避しました (経路: 対話シェル)"),
    "配備_停止の未完": (deploy("disabled", state="needs_retry"), {},
                 "[配備]\nsma\\_cross - 停止は未完です (経路: MCP)\n"
                 "操作は未完です。`afx plugin versions` で確かめてください。"),
    "配備_戻しの未完": (deploy("rolled_back", state="foreign", revoked=1), {},
                 "[配備]\nsma\\_cross - 巻き戻しは未完です (版も失効) (経路: MCP)\n"
                 "操作は未完です。`afx plugin versions` で確かめてください。"),
    "配備_退避の未完": (deploy("retired", state="needs_retry"), {},
                 "[配備]\nsma\\_cross - 退避は未完です (経路: MCP)\n"
                 "操作は未完です。`afx plugin versions` で確かめてください。"),
    "配備_不明な操作": (deploy("other"), {},
                 "[運用]\n" r"イベント plugin\_deploy\_changed - 記録されました (経路: MCP)"),
    "依頼_承認待ち": (asked("waiting"), {}, "[依頼]\n#r18 設定の反映 - 承認待ちです"),
    "依頼_実行": (asked("done"), {}, "[依頼]\n#r18 設定の反映 - 変更しました\n" + CHECK),
    "依頼_失敗": (asked("failed"), {}, "[依頼]\n#r18 設定の反映 - 実行に失敗しました"),
    "依頼_却下": (asked("rejected"), {}, "[依頼]\n#r18 設定の反映 - 却下されました"),
    "依頼_取下げ": (asked("withdrawn"), {}, "[依頼]\n#r18 設定の反映 - 取り下げられました"),
    "依頼_期限切れ": (asked("expired"), {}, "[依頼]\n#r18 設定の反映 - 期限切れになりました"),
    "依頼_無効": (asked("invalidated", None), {},
              "[依頼]\n#r18 - 対象が変わったため、実行せず無効にしました"),
    "依頼_不明": (asked("unknown"), {},
              "[依頼]\n#r18 設定の反映 - 結果が不明です\n対象の今の状態を確かめてください。"),
    "ニュース_再開": (news("fresh"), {}, "[ニュース]\nmarketpulse - 更新が戻りました"),
    "ニュース_空": (news("stale", days=5, empty=1), {},
              "[ニュース]\nmarketpulse - 記事が届いていません\n記事が 1 件も届かない状態が 5 日続いています。"),
    "ニュース_停滞": (news("stale", days=10, line=3), {},
               "[ニュース]\nmarketpulse - 更新が止まっています\n"
               "最新の記事は 10 日前、ふだんの線は 3 日。続けるか止めるかを決めてください。"),
    "ニュース_名前なし": (news("fresh", name=None), {}, "[ニュース]\n#3 - 更新が戻りました"),
    "ジョブ_失敗": (job("ask", "failed", "r_c"), {},
               "[運用]\nジョブ ask - 失敗しました (理由 code: r\\_c)"),
    "ジョブ_取消": (job("ask", "cancelled"), {}, "[運用]\nジョブ ask - 取り消されました"),
    "ジョブ_中断": (job("ask", "shutdown", "x"), {},
               "[運用]\nジョブ ask - 停止で中断しました (理由 code: x)"),
    "ジョブ_完了": (job("ask", "done", "ok"), {}, "[運用]\nジョブ ask - 完了しました"),
    "ジョブ_受付": (job("ask", "queued"), {}, "[運用]\nジョブ ask - 受け付けられました"),
    "ジョブ_実行中": (job("ask", "running"), {}, "[運用]\nジョブ ask - 実行中です"),
    "ジョブ_未知": (job("ask", "paused"), {}, "[運用]\nジョブ ask - 状態が変わりました"),
    "改善の空回り": (job("improve", "done", "idle_runs"), {},
               "[運用]\n改善 - 止めました\nbacktest も提出も無い回が決めた回数続きました。"),
    "配備ジョブ_失敗": (job("approve", "failed", "unavailable"), {"approval_id": 170},
                 "[運用]\n#170 承認の配備ジョブ - 失敗しました (理由 code: unavailable)"),
    "依頼の決定_失敗": (job("request_decide", "failed", "internal"), {"approval_id": -18},
                 "[運用]\n#r18 依頼の決定の処理 - 完了以外で終わりました (理由 code: internal)\n"
                 "今の状態は依頼のカードか確認画面で確かめてください。"),
    "依頼の決定_番号なし": (job("request_decide", "failed"), {},
                   "[運用]\n依頼の決定の処理 - 完了以外で終わりました\n"
                   "今の状態は依頼のカードか確認画面で確かめてください。"),
    "killswitch_作動": (guard("kill_switch", "latched", 3), {},
                      "[警告]\nkill switch - 作動しました (世代 3)"),
    "killswitch_解除": (guard("kill_switch", "released"), {}, "[回復]\nkill switch - 解除されました"),
    "paper_dd": (guard("paper_dd", "tripped", 7), {},
                 "[警告]\npaper の DD - 作動を記録しました (作動 #7)\n"
                 "paper の DD 作動を記録しました (作動 #7)。記録のみで、取引は続けています。"
                 "操作は不要です。live なら新規の約定を止めていた地点で、HWM を付け直しました。"),
    "後着足": (guard("late_bar", "uncertain", 17), {},
            "[警告]\n#17 注文 - 後から届いた足が記録と合わないか、照合できません\n"
            "注文 #17: 後から届いた足が注文の記録と食い違うか、照合できませんでした。"
            "注文の記録は変えていません。この通知への操作は不要です。"),
    "後着足_番号なし": (guard("late_bar", "uncertain"), {},
                 "[警告]\n注文 - 後から届いた足が記録と合わないか、照合できません\n"
                 "注文: 後から届いた足が注文の記録と食い違うか、照合できませんでした。"
                 "注文の記録は変えていません。この通知への操作は不要です。"),
    "データ_停止": (guard("data_feed", "stopped", 6), {},
               "[警告]\nデータの取得 - 停止しました\n"
               "データの取得が止まり、新しい取引を止めています。既存の保護は続けています。"
               "回復すると自動で再開します"),
    "データ_接触": (guard("data_feed", "contact_stopped", 6), {},
               "[警告]\nデータの取得 - 停止しました (注文と足の確認が必要)\n"
               "監視対象の価格系列で、停止中に届いた足が建玉の保護価格または指値に触れた可能性を"
               "検知した、または触れたかどうかを判定できなかったため、停止しました。" + HINT
               + "対象の注文と足を確認してください。"),
    "データ_再開待ち": (guard("data_feed", "awaiting_resume", 6), {},
                 "[警告]\nデータの取得 - 再開の操作を待っていた記録です\n"
                 "監視対象の価格系列でデータ取得の回復を確認しました。"
                 "人の再開操作を待っていた記録です。" + HINT),
    "データ_再開要求": (guard("data_feed", "resume_requested", 6), {},
                 "[運用]\nデータの取得 - 再開の要求を記録しました\n"
                 "再開要求を記録しました。次の開場中の判定で結果を通知します。"),
    "データ_再開要求_旧": (guard("data_feed", "resume_requested"), {},
                   "[運用]\nデータの取得 - 再開を要求しました\nデータ取得の再開を要求しました。"),
    "データ_受理": (guard("data_feed", "resume_accepted", 6), {},
               "[運用]\nデータの取得 - 再開の要求を受理しました\n再開要求を受理しました。" + HINT),
    "データ_解除済み": (guard("data_feed", "resume_already_ready", 6), {},
                 "[回復]\nデータの取得 - 停止は既に解除されています\n既に停止は解除されています。" + HINT),
    "データ_不受理": (guard("data_feed", "resume_rejected", 6), {},
                "[警告]\nデータの取得 - 再開の要求は受理されませんでした\n再開要求は受理されませんでした。"
                "SSH の端末から `afx ctl status` で理由を確認してください。"),
    "データ_再開": (guard("data_feed", "resumed", 6), {},
               "[回復]\nデータの取得 - 再開しました\n"
               "監視対象の価格系列のデータ停止から復帰し、データによる停止を解除しました。" + HINT
               + "他の停止条件は同画面で確認できます。"),
    "ガード_未知": (guard("g_k", "s_t"), {}, "[運用]\nガード g\\_k - 状態が s\\_t になりました"),
    "口座記録_故障": (health("paper_account_record", "failed"), {},
                "[警告]\n口座記録 - 故障を検出しました\n"
                "口座記録の故障 (DD 記録を含む) を検出しました。新規の注文と指値約定を止めています "
                "(決済・取消・exits は続けています)。回復すれば自動で再開します。"),
    "口座記録_残り": (health("paper_account_record", "residual"), {},
                "[警告]\n口座記録 - 故障を検出しました (決済も止まっている可能性)\n"
                "口座記録の故障 (DD 記録を含む) を検出しました。未確定の書込みが接続に残っています。"
                "新規の注文と指値約定に加え、exits・強制決済も止まっている可能性があります。"
                "SSH の端末から `afx ctl status` で保有 position を確認してください。"),
    "口座記録_回復": (health("paper_account_record", "restored"), {},
                "[回復]\n口座記録 - 回復しました\n"
                "口座記録の故障 (DD 記録を含む) から回復しました。新規の注文と指値約定を再開しました。"),
    "状態ファイル_故障": (health("app_state", "failed"), {},
                  "[警告]\n状態ファイル - 読めなくなりました\n"
                  "状態ファイルを読めなくなりました。新規発注・指値約定・判断の起動を止めています。"
                  "建玉の保護は続いています。docs/operations/bot-and-killswitch.md の"
                  "『状態ファイルの復旧』の手順で戻すと、次の周期で自動で再開します。"
                  "daemon は止めないでください (止めると建玉の保護も止まります)。"),
    "状態ファイル_回復": (health("app_state", "ok"), {},
                  "[回復]\n状態ファイル - 読取が回復しました\n"
                  "状態ファイルの読取が回復しました。状態ファイルによる停止を解除しました。"),
    "健全性_低下": (health("trade_event_sink", "degraded"), {},
               "[警告]\ntrade\\_event\\_sink - 健全性が degraded になりました"),
    "健全性_回復": (health("trade_event_sink", "ok"), {},
               "[回復]\ntrade\\_event\\_sink - 健全性が ok になりました"),
    "健全性_未知": (health("a_b", "d_e"), {}, "[運用]\na\\_b - 健全性が d\\_e になりました"),
    "操作の終了": (_event("ops_request_terminal",
                     {"endpoint_code": "approve", "result_code": "ok",
                      "authenticated_principal": "api:ops-bot"}, "audit:7"), {},
              "[運用]\n操作 approve - 終了しました (結果 code: ok)"),
    "event_stream": (_event("event_stream_health",
                            {"failure_count": 3, "first_failed_at": "x", "last_failed_at": "y"}),
                     {}, "[運用]\nイベント event\\_stream\\_health - 記録されました"),
}


# ---------------------------------------------------------------- 改善

def _finished(result, reason):
    return {"ref": "improve:7840", "trigger": "manual", "result_code": result,
            "reason_code": reason, "tool_calls": 11}


def _detail(result, reason, *, approval=None, name=None, report="none"):
    summary = None if name is None else {"version": 1, "state": "ok", "items": {
        "tried": {"plugin": name, "kind": "strategy", "origin": "new", "indicators": []}}}
    raw = {"id": 7840, "backend": "codex", "model": "m", "elapsed_sec": 61,
           "snapshot": {"trigger": "manual", "result_code": result, "reason_code": reason,
                        "tool_calls": 11, "observation_text": None},
           "report_state": report, "approval": approval, "floor": None, "comparison": None}
    if summary is not None:
        raw["summary"] = summary
    checked = validate_improve_run(raw, 7840)
    assert checked is not None
    return checked


def finish(result, reason, **kw):
    return render_improve_finish(_finished(result, reason), _detail(result, reason, **kw))


IMPROVE_PHRASES = [
    (("submitted", None), "候補を提出しました"),
    (("observation", None), "提出なし (agent の申告)"),
    (("observation", "not_submitted"), "提出なし"),
    (("observation", "demoted_recovered"), "提出なし (降格)"),
    (("observation", "risk_gate_unsupported"), "提出なし (risk_gate は未対応)"),
    (("observation", "duplicate_logic"), "見送り (既存候補と同じロジック)"),
    (("observation", "duplicate_metrics"), "見送り (既存候補と同じ成績)"),
    (("observation", "family_redirect"), "見送り (既存系統への誘導)"),
    (("gate_failed", "unprofitable"), "床未達で見送り (unprofitable)"),
    (("gate_failed", "not_improved"), "配備中の版を上回らず見送り"),
    (("gate_failed", "same_name_contract_changed"), "見送り (同名更新の条件変更)"),
    (("gate_failed", "history_not_ready"), "履歴条件のため提出を保留"),
    (("report", None), "レポートを作成 (公開は未確認)"),
    (("report", "duplicate_skipped"), "レポートを作成 (公開は未確認) (duplicate_skipped)"),
    (("failed", "commit_crashed"), r"失敗 (commit\_crashed)"),
    (("failed", None), "失敗"),
    (("new_word", None), "終了"),
]


@pytest.mark.parametrize("pair,phrase", IMPROVE_PHRASES)
def test_the_finish_heading_for_every_result(pair, phrase):
    result, reason = pair
    # 詳細を取れないときは対象を省く
    text = render_improve_finish(_finished(result, reason), None)
    assert text.split("\n")[:2] == ["[改善]", f"#7840 - {phrase}"]
    if result != "new_word":
        named = finish(result, reason, name="sma_cross")
        assert named.split("\n")[:2] == ["[改善]", rf"#7840 sma\_cross - {phrase}"]


def test_the_finish_takes_the_name_from_the_approval_first_and_keeps_the_guide_lines():
    text = finish("submitted", None,
                  approval={"id": 170, "plugin": "round_reject", "kind": "strategy"})
    assert text == ("[改善]\n#7840 round\\_reject - 候補を提出しました\n"
                    "plugin round\\_reject (strategy) / 承認 #170\n所要 1分01秒 / tool 11 回")


def test_a_failed_report_is_not_written_as_published():
    text = finish("report", None, report="failed")
    assert text.split("\n")[:2] == ["[改善]", "#7840 - レポートの公開に失敗しました"]


REPORT_PHRASES = {"published": "レポートを公開しました", "prepared": "レポートの公開を準備中",
                  "none": "レポートを作成 (公開は未確認)",
                  "failed": "レポートの公開に失敗しました"}


@pytest.mark.parametrize("state", sorted(REPORT_PHRASES))
@pytest.mark.parametrize("reason,suffix", [
    (None, ""), ("duplicate_skipped", " (duplicate_skipped)"), ("new_word", r" (new\_word)")])
def test_a_report_says_published_only_when_the_daemon_says_so(state, reason, suffix):
    want = REPORT_PHRASES[state] + ("" if state == "failed" else suffix)
    text = finish("report", reason, report=state)
    assert text.split("\n")[:2] == ["[改善]", f"#7840 - {want}"]


@pytest.mark.parametrize("state", sorted(REPORT_PHRASES))
def test_a_detail_without_a_snapshot_keeps_the_report_state(state):
    detail = {**_detail("report", None, report=state), "snapshot": None}
    text = render_improve_finish(_finished("report", None), detail)
    assert text.split("\n")[:2] == ["[改善]", f"#7840 - {REPORT_PHRASES[state]}"]


def test_a_report_without_detail_is_not_written_as_published():
    assert render_improve_finish(_finished("report", None), None) == (
        "[改善]\n#7840 - レポートを作成 (公開は未確認)\ntool 11 回\n(詳細を取得できませんでした)")


# 変える前の見出し (1 行)。長さの物差しにする
OLD_HEADINGS = {
    ("submitted", None): "[改善] 候補を提出 #{id}",
    ("observation", None): "[改善] 提出なし (agent の申告) #{id}",
    ("observation", "not_submitted"): "[改善] 提出なし #{id}",
    ("observation", "demoted_recovered"): "[改善] 提出なし (降格) #{id}",
    ("observation", "risk_gate_unsupported"): "[改善] 提出なし (risk_gate は未対応) #{id}",
    ("observation", "duplicate_logic"): "[改善] 見送り (既存候補と同じロジック) #{id}",
    ("observation", "duplicate_metrics"): "[改善] 見送り (既存候補と同じ成績) #{id}",
    ("observation", "family_redirect"): "[改善] 見送り (既存系統への誘導) #{id}",
    ("gate_failed", "unprofitable"): "[改善] 床未達で見送り #{id} (unprofitable)",
    ("gate_failed", "not_improved"): "[改善] 配備中の版を上回らず見送り #{id}",
    ("gate_failed", "same_name_contract_changed"): "[改善] 見送り #{id} (同名更新の条件変更)",
    ("gate_failed", "history_not_ready"): "[改善] 履歴条件のため提出を保留 #{id}",
    ("report", None): "[改善] レポートを公開 #{id}",
    ("report", "duplicate_skipped"): "[改善] レポートを公開 #{id} (duplicate_skipped)",
    ("submitted", "new_word"): r"[改善] 候補を提出 #{id} (new\_word)",
    ("failed", None): "[改善] 失敗 #{id}",
    ("failed", "commit_crashed"): r"[改善] 失敗 #{id} (commit\_crashed)",
    ("new_word", None): "[改善] 終了 #{id}",
}


@pytest.mark.parametrize("pair", sorted(OLD_HEADINGS, key=str))
@pytest.mark.parametrize("state", sorted(REPORT_PHRASES))
def test_the_short_improve_heading_is_not_longer_than_the_old_one(pair, state):
    result, reason = pair
    old = OLD_HEADINGS[pair]
    if result == "report" and state == "failed":
        old = "[改善] レポートの公開に失敗 #{id}"
    long, short = improve_render._headings(7840, result, reason, state, "x" * 64)
    assert len(short) <= len(old.format(id=7840)) < len(long)
    assert short.split("\n")[0] == "[改善]" and short.split("\n")[1].startswith("#7840 ")


@pytest.mark.parametrize("state,short", [
    ("published", "レポートを公開"), ("prepared", "公開準備中"), ("none", "公開は未確認"),
    ("failed", "レポートの公開に失敗")])
def test_the_short_report_words_do_not_claim_more_than_the_long_ones(state, short):
    assert improve_render._headings(7, "report", None, state, None)[1] == f"[改善]\n#7 {short}"


def test_the_start_notice_uses_the_short_heading_before_dropping_the_body(monkeypatch):
    payload = {"ref": "improve:7840", "trigger": "manual"}
    detail = {"backend": "codex", "model": "m"}
    old = "[改善] 開始 #7840 (手動)\nbackend codex / m"
    for spare in range(3):
        monkeypatch.setattr(improve_render, "IMPROVE_BODY_LIMIT", len(old) + spare)
        assert render_improve_start(payload, detail) == (
            "[改善]\n#7840 開始 (手動)\nbackend codex / m")


def test_the_body_without_a_summary_keeps_every_line_at_the_old_length(monkeypatch):
    approval = {"id": 170, "plugin": "x" * 64, "kind": "strategy"}
    body = f"plugin {'x' * 64} (strategy) / 承認 #170\n所要 1分01秒 / tool 11 回"
    old = f"[改善] 候補を提出 #7840\n{body}"
    for spare in range(3):
        monkeypatch.setattr(improve_render, "IMPROVE_BODY_LIMIT", len(old) + spare)
        assert finish("submitted", None, approval=approval) == (
            f"[改善]\n#7840 候補を提出\n{body}")


# ---------------------------------------------------------------- 依頼の done

PARTIAL_KINDS = ("policy_add", "policy_remove", "policy_replace", "settings_apply")
COMPLETE_KINDS = ("strategy_stop", "news_source_set", "news_source_add")


def test_every_request_kind_is_either_complete_or_partial():
    assert sorted(PARTIAL_KINDS + COMPLETE_KINDS) == sorted(render.REQUEST_KIND_WORDS)
    assert render.REQUEST_COMPLETE_KINDS == set(COMPLETE_KINDS)


@pytest.mark.parametrize("kind", PARTIAL_KINDS)
def test_a_done_request_that_may_be_partial_does_not_claim_it_was_carried_out(kind):
    text = render_event(asked("done", kind)).content
    word = render.REQUEST_KIND_WORDS[kind]
    assert text == f"[依頼]\n#r18 {word} - 変更しました\n{CHECK}"


@pytest.mark.parametrize("kind", COMPLETE_KINDS)
def test_a_done_request_that_cannot_be_partial_says_it_was_carried_out(kind):
    word = render.REQUEST_KIND_WORDS[kind]
    assert render_event(asked("done", kind)).content == f"[依頼]\n#r18 {word} - 実行しました"


@pytest.mark.parametrize("kind", [None, "new_kind"])
def test_a_done_request_of_an_unreadable_kind_only_says_it_ended(kind):
    assert render_event(asked("done", kind)).content == (
        f"[依頼]\n#r18 - 処理が終わりました\n{CHECK}")


def test_the_finish_without_detail_keeps_everything_it_had():
    assert render_improve_finish(_finished("observation", None), None) == (
        "[改善]\n#7840 - 提出なし (agent の申告)\ntool 11 回\n(詳細を取得できませんでした)")


def test_the_start_heading_and_omitted_bodies_keep_both_heading_lines():
    payload = {"ref": "improve:7840", "trigger": "manual"}
    assert render_improve_start(payload, None) == "[改善]\n#7840 - 開始しました (手動)"
    huge = {"backend": "x" * 64, "model": "y" * 64}
    assert render_improve_start(payload, huge).startswith(
        "[改善]\n#7840 - 開始しました (手動)\nbackend ")


@pytest.mark.parametrize("with_summary", [False, True])
def test_an_over_long_finish_keeps_both_heading_lines(monkeypatch, with_summary):
    monkeypatch.setattr(improve_render, "IMPROVE_BODY_LIMIT", 10)
    text = finish("observation", None, **({"name": "sma_cross"} if with_summary else {}))
    target = r" sma\_cross" if with_summary else ""
    assert text == f"[改善]\n#7840{target} - 提出なし (agent の申告)\n(本文を省略)"


# ---------------------------------------------------------------- 承認のカード

def _card(**extra):
    return {"kind": "plugin", "status": "pending", "eval_timeframe": "1h", "base_interval": "5m",
            "warnings": [], "change": {
                "name": "sma_cross", "kind": "strategy", "classification": "new", "reason": None,
                "summary": "申告", "params": {"items": [], "omitted": 0, "invalid_keys": 0,
                                           "flatten_omitted": 0, "reason": None},
                "performance": {"in_sample": [{"pair": "USDJPY", "trades": 10, "pf": 1.2,
                                               "avg_r": 0.1, "max_drawdown": 0.1}]}}, **extra}


def _reeval_card(**extra):
    return _card(candidate_origin="reevaluation", reevaluation={
        "name": "sma_cross", "reevaluates_approval_id": 3, "rows": [
            {"pair": "USDJPY", "scope": "in_sample", "previous": {}, "current": {}}]}, **extra)


def _head(text):
    return text.split("\n")[:2]


def test_the_pending_and_finished_approval_cards():
    assert _head(render_approval(_record(), _card())) == [
        "[承認]", r"#170 戦略 sma\_cross - 承認待ち (新規)"]
    assert _head(render_approval(_record(), _reeval_card())) == [
        "[承認]", r"#170 戦略 sma\_cross - 承認待ち (再評価・新規)"]
    for status, word in [("approved", "承認済み"), ("rejected", "却下"), ("expired", "失効"),
                         ("invalidated", "無効")]:
        text = render_terminal(_record(), _card(status=status))
        assert _head(text) == ["[承認]", rf"#170 戦略 sma\_cross - {word} (新規)"]
        assert f"状態: {word}" in text and "詳細: web の承認 #170" in text


@pytest.mark.parametrize("phase,word", [("done", "却下"), ("needs_retry", "却下・後始末が未完"),
                                        ("foreign", "却下・後始末が未完")])
def test_a_rejected_reevaluation_card_says_when_the_cleanup_is_left(phase, word):
    text = render_terminal(_record(), _reeval_card(status="rejected", deploy_phase=phase))
    assert _head(text) == ["[承認]", rf"#170 戦略 sma\_cross - {word} (再評価・新規)"]


@pytest.mark.parametrize("detail", [None, {"status": "pending"}])
def test_a_card_without_materials(detail):
    word = "状態を確認できません" if detail is None else "承認待ち"
    reason = "詳細を取得できません" if detail is None else "旧形式のため要約なし"
    assert render_approval(_record(), detail) == f"[承認]\n#170 - {word}\n{reason}"


def test_a_finished_card_without_materials():
    assert render_terminal(_record(), {"status": "approved"}) == (
        "[承認]\n#170 - 承認済み\n\n状態: 承認済み\n\n旧形式のため要約なし")


def test_a_long_heading_is_shortened_only_when_it_would_cost_materials():
    def warned(size):
        return _card(eval_timeframe=None, base_interval=None,
                     warnings=[{"code": "floor_failed", "text": "x" * min(400, size - at)}
                               for at in range(0, size, 400)],
                     change={**_card()["change"], "summary": "",
                             "params": {"items": [], "omitted": 0, "invalid_keys": 0,
                                        "flatten_omitted": 0, "reason": None}})
    from afx_ops.gate import render
    full, short = r"#170 戦略 sma\_cross - 承認待ち (新規)", r"#170 戦略 sma\_cross (新規)"
    body = render_approval(_record(), warned(100))
    assert _head(body) == ["[承認]", full]
    limit = len(body) - len(full) + len(short)
    original = render.BODY_CHARS
    try:
        render.BODY_CHARS = limit
        cut = render_approval(_record(), warned(100))
        assert _head(cut) == ["[承認]", short] and len(cut) == limit
        assert render.approval_blocks(170, warned(100)) == (False, False)
    finally:
        render.BODY_CHARS = original


def test_cutting_the_heading_keeps_the_category_and_the_number(monkeypatch):
    from afx_ops.gate import render
    heading = notice_heading("承認", "承認待ち (新規)", number="#170", target="戦略 " + "x" * 60)
    for limit in (12, 30, 60):
        monkeypatch.setattr(render, "BODY_CHARS", limit)
        out = render._assemble([(heading, 0), ("警告" * 40, 0)])
        assert out.startswith("[承認]\n#170") and len(out) <= limit


# ---------------------------------------------------------------- 依頼のカード

def _request(state="waiting", kind="policy_add", origin="supervisor", **extra):
    return {"id": 18, "kind": kind, "state": state, "origin": origin, "choices": ["approve", "reject"],
            "target": {}, "before": {"policies": 1}, "after": {"policies": 2},
            "effects": [], "warnings": [], "unreadable": [],
            "written": [{"label": "reason", "text": "r"}, {"label": "policy_text", "text": "t"}],
            **extra}


def test_request_cards():
    assert _head(request_card.request_card(-18, _request()).text) == [
        "[依頼]", "#r18 取引方針の追加 - 承認待ち (作成: 監理)"]
    assert _head(request_card.request_card(-18, _request(origin=None, state="running")).text) == [
        "[依頼]", "#r18 取引方針の追加 - 実行中"]
    assert _head(request_card.request_card(-18, _request(kind="settings_apply")).text) == [
        "[依頼]", "#r18 設定の反映 - 承認待ち (作成: 監理)"]
    assert request_card.request_card(-18, None).text == (
        "[依頼]\n#r18 - 状態を確認できません\n詳細を取得できません")


@pytest.mark.parametrize("state,outcome,word", [
    ("done", "applied", "実行しました"), ("done", None, "実行済み・結果は要確認"),
    ("done", "applied_file_pending", "変更済み・file への反映待ち"),
    ("done", "applied_unverified", "反映済み・保護は未確認"),
    ("done", "needs_retry", "停止済み・後始末が未完"),
    ("done", "disabled", "実行しました"), ("done", "applied_protected", "実行しました"),
    ("done", "outcome_unknown", "実行済み・結果は要確認"),
    ("done", "incomplete", "実行済み・結果は要確認"), ("done", "new_word", "実行済み・結果は要確認"),
    ("failed", "error", "失敗"), ("rejected", None, "却下"), ("withdrawn", None, "取下げ"),
    ("expired", None, "期限切れ"), ("invalidated", None, "無効 (対象が変わった)"),
    ("unknown", None, "結果不明")])
def test_finished_request_posts(state, outcome, word):
    text = request_card.request_terminal(-18, _request(state, outcome=outcome))
    assert _head(text) == ["[依頼]", f"#r18 取引方針の追加 - {word}"]
    assert "\n状態: " in text and "対象: 取引方針を 1 件追加" in text


def test_a_done_request_without_an_outcome_is_complete_only_for_complete_kinds():
    text = request_card.request_terminal(-18, _request("done", kind="strategy_stop", outcome=None))
    assert _head(text)[1] == "#r18 戦略の停止 - 実行しました"


@pytest.mark.parametrize("origin", ["supervisor", "weekly", None])
def test_a_long_request_card_keeps_the_room_for_the_approve_button(monkeypatch, origin):
    from afx_ops.gate import render

    def card(length):
        return request_card.request_card(-18, _request(origin=origin, written=[
            {"label": "reason", "text": "r"}, {"label": "policy_text", "text": "a" * length}]))
    old = "依頼 r18 取引方針の追加" + {"supervisor": " (作成: 監理)", "weekly": " (作成: 週次の評価)",
                                   None: ""}[origin]
    fitted = []
    for length in range(1600, 2000):
        with monkeypatch.context() as patch:
            patch.setattr(render, "BODY_CHARS", 10 ** 6)
            rest = card(length).text.split("\n", 2)[2]
        # 1 行の見出しで全部入る長さは、入り続ける
        if len(old) + 1 + len(rest) <= BODY_CHARS:
            shown = card(length)
            assert shown.approve and len(shown.text) <= BODY_CHARS, length
            assert shown.text.startswith("[依頼]\n#r18") and shown.text.endswith(rest)
            fitted.append(length)
    assert fitted and not card(fitted[-1] + 60).approve


@pytest.mark.parametrize("origin", ["supervisor", "weekly", None])
def test_a_long_settings_card_keeps_the_written_lines_that_used_to_fit(monkeypatch, origin):
    from afx_ops.gate import render

    def card(length):
        return request_card.request_card(-18, _request(
            kind="settings_apply", origin=origin, target={"paths": ["a.b"]},
            written=[{"label": "reason", "text": "a" * length}]))
    old = "依頼 r18 設定の反映" + {"supervisor": " (作成: 監理)", "weekly": " (作成: 週次の評価)",
                                 None: ""}[origin]
    with monkeypatch.context() as patch:
        patch.setattr(render, "BODY_CHARS", 10 ** 6)
        rest = card(300).text.split("\n", 2)[2]
    # 1 行の見出しで全部入る上限では、書いた文も残る
    for spare in range(4):
        monkeypatch.setattr(render, "BODY_CHARS", len(old) + 1 + len(rest) + spare)
        shown = card(300)
        assert len(shown.text) <= render.BODY_CHARS and shown.text.endswith(rest), spare
        assert shown.text.startswith("[依頼]\n#r18") and not shown.approve


def test_the_retired_post_does_not_claim_a_result():
    assert reconcile.no_longer_active(170) == (
        "[承認]\n#170 - この投稿は操作できません\nApproval is no longer active.")
    assert reconcile.no_longer_active(-18) == (
        "[依頼]\n#r18 - この投稿は操作できません\nApproval is no longer active.")


# ---------------------------------------------------------------- 表

@pytest.mark.parametrize("event,kwargs,expected", EVENTS.values(), ids=EVENTS.keys())
def test_every_event_notice(event, kwargs, expected):
    text = render_event(event, **kwargs).content
    assert text == expected
    lines = text.split("\n")
    assert lines[0] in CATEGORIES and len(lines) in (2, 3)
    assert lines[1] and not lines[1].startswith("# ")


def test_the_table_covers_every_event_code():
    from afx_ops.gate.render import OPS_EVENT_SPECS
    assert {event["code"] for event, _, _ in EVENTS.values()} == set(OPS_EVENT_SPECS)


def test_the_heading_joins_only_the_words_it_has():
    assert notice_heading("運用", "終了", number="#1", target="x") == "[運用]\n#1 x - 終了"
    assert notice_heading("運用", "終了") == "[運用]\n終了"
    assert notice_heading("運用", "", target="x") == "[運用]\nx"
    # 行頭の箇条書きの記法は成立させない
    assert notice_heading("運用", "終了", target="- x") == "[運用]\n\\- x - 終了"
    assert notice_heading("運用", "終了", target="1. x") == "[運用]\n1\\. x - 終了"


@pytest.mark.parametrize("reeval,old", [
    (False, r"承認 #170 / 戦略 sma\_cross (新規)"), (True, r"承認 #170 再評価 / 戦略 sma\_cross (新規)")])
def test_the_short_approval_heading_is_no_longer_than_the_one_line_heading(reeval, old):
    from afx_ops.gate import render
    short = render._approval_headings(170, _card()["change"], "承認待ち", reeval)[1]
    assert len(short) == len(old)
