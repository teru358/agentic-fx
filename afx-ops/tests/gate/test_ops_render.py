from __future__ import annotations

import pytest

from afx_ops.improve_events import CODE as IMPROVE_CODE
from afx_ops.gate.improve_render import render_improve_start
from afx_ops.gate.render import OPS_EVENT_SPECS, escape_discord, render_event
from afx_ops.notify.payload import ALLOWED_FIELDS
from afx_ops.trade_events import TRADE_CODES


TS = "2026-10-22T00:00:00+00:00"


def _event(code: str, fields: dict, *, ref: str = "instance") -> dict:
    refs = {"approval_state_changed": "approval:25", "job_state_changed": "job:" + "a" * 32,
            "ops_request_terminal": "audit:7"}
    return {"id": 1, "ts": TS, "code": code, "ref": refs.get(code, ref), "fields": fields}


@pytest.mark.parametrize(("state", "name", "plugin_kind", "expected"), [
    ("approved", "sma_cross", "strategy", "[承認]\n#25 戦略 sma\\_cross - 承認・配備しました (経路: Discord)"),
    ("approved", "rsi", "indicator", "[承認]\n#25 指標 rsi - 承認・配備しました (経路: Discord)"),
    ("approved", "unknown", "signal", "[承認]\n#25 plugin unknown - 承認・配備しました (経路: Discord)"),
    ("approved", None, None, "[承認]\n#25 - 承認・配備しました (経路: Discord)"),
    ("rejected", "sma_cross", "strategy", "[承認]\n#25 戦略 sma\\_cross - 却下しました (経路: Discord)"),
    ("expired", "sma_cross", "strategy", "[承認]\n#25 戦略 sma\\_cross - 期限切れになりました"),
    ("expired", None, None, "[承認]\n#25 - 期限切れになりました"),
])
def test_ac17_approval_event_has_a_fixed_human_sentence(state, name, plugin_kind, expected):
    rendered = render_event(_event("approval_state_changed", {
        "state": state, "decision_code": "approve", "decided_by": "api:ops-bot",
        "plugin_kind": plugin_kind}),
                            plugin_name=name)
    assert rendered.content == expected
    assert "=" not in rendered.content
    assert "配備ジョブを開始" not in rendered.content
    assert "api:ops-bot" not in rendered.content


def test_event_generation_omits_values_wider_than_the_approval_reference_limit():
    event = lambda generation: _event("guard_state_changed", {
        "guard_kind": "kill_switch", "state": "latched", "generation": generation})
    assert render_event(event(int("9" * 18))).content == "[警告]\nkill switch - 作動しました (世代 " + "9" * 18 + ")"
    assert render_event(event(int("9" * 19))).content == "[警告]\nkill switch - 作動しました"


def test_event_body_uses_the_limited_generation_sentence_without_a_second_fallback():
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "kill_switch", "state": "latched", "generation": int("9" * 2100)}))
    assert rendered.content == "[警告]\nkill switch - 作動しました"
    assert len(rendered.content) <= 2000


@pytest.mark.parametrize(("code", "fields", "expected"), [
    ("job_state_changed", {"job_kind": "approve", "state": "failed", "result_code": "unavailable"},
     "[運用]\nジョブ approve - 失敗しました (理由 code: unavailable)"),
    ("job_state_changed", {"job_kind": "ask", "state": "done", "result_code": "ok"},
     "[運用]\nジョブ ask - 完了しました"),
    ("guard_state_changed", {"guard_kind": "kill_switch", "state": "latched", "generation": 3},
     "[警告]\nkill switch - 作動しました (世代 3)"),
    ("guard_state_changed", {"guard_kind": "data_feed", "state": "resume_requested", "generation": None},
     "[運用]\nデータの取得 - 再開を要求しました\nデータ取得の再開を要求しました。"),
    ("service_health_changed", {"component_code": "trade-sink", "health_code": "degraded"},
     "[警告]\ntrade-sink - 健全性が degraded になりました"),
    ("ops_request_terminal", {"endpoint_code": "approve", "result_code": "ok",
                              "authenticated_principal": "api:ops-bot"},
     "[運用]\n操作 approve - 終了しました (結果 code: ok)"),
    ("event_stream_health", {"failure_count": 3, "first_failed_at": "x", "last_failed_at": "y"},
     "[運用]\nイベント event\\_stream\\_health - 記録されました"),
])
def test_ac20_event_templates_only_show_the_allowed_values(code, fields, expected):
    rendered = render_event(_event(code, fields))
    assert rendered.content == expected
    assert "api:ops-bot" not in rendered.content


def test_ac20_discord_syntax_is_escaped_in_permitted_template_values():
    assert escape_discord("<@&1> **x** @here") == r"\<@ &1\> \*\*x\*\* @ here"


def test_event_templates_omit_invalid_fields_and_use_the_generic_sentence_without_a_subject():
    cases = [
        ("job_state_changed", {"job_kind": None, "state": "done", "result_code": "ok"}),
        ("guard_state_changed", {"guard_kind": None, "state": "latched", "generation": 1}),
        ("service_health_changed", {"component_code": None, "health_code": "ok"}),
        ("ops_request_terminal", {"endpoint_code": "approve", "result_code": None,
                                  "authenticated_principal": "api:ops-bot"}),
    ]
    for code, fields in cases:
        content = render_event(_event(code, fields)).content
        assert "  " not in content and "(結果 code: )" not in content
        if code != "ops_request_terminal":
            assert content == f"[運用]\nイベント {escape_discord(code)} - 記録されました"
        else:
            assert content == "[運用]\n操作 approve - 終了しました"


def test_ops_event_table_matches_the_daemon_non_trade_event_schema():
    assert set(OPS_EVENT_SPECS) == set(ALLOWED_FIELDS) - set(TRADE_CODES) - {IMPROVE_CODE}


def test_repeat_render_formats_spans_of_an_hour_like_jobs_get():
    payload = {"ref": "improve:2043", "trigger": "manual",
               "repeat_run": 2, "repeat_max_runs": 10,
               "repeat_elapsed_sec": 3900, "repeat_duration_sec": 7500}
    detail = {"backend": "codex", "model": "gpt-5.6-luna",
              "repeat": {"run": 2, "max_runs": 10, "elapsed_sec": 3900,
                         "duration_sec": 7500}}
    assert render_improve_start(payload, detail) == (
        "[改善]\n#2043 - 開始しました (手動)\nbackend codex / gpt-5.6-luna\n"
        "繰り返し 2/10 回 · 1h05m/2h05m")


@pytest.mark.parametrize(("code", "fields", "expected"), [
    ("job_state_changed", {"job_kind": "a_b", "state": "failed", "result_code": "r_c"},
     "[運用]\nジョブ a\\_b - 失敗しました (理由 code: r\\_c)"),
    ("job_state_changed", {"job_kind": "a_b", "state": "cancelled", "result_code": "r_c"},
     "[運用]\nジョブ a\\_b - 取り消されました (理由 code: r\\_c)"),
    ("job_state_changed", {"job_kind": "a_b", "state": "shutdown", "result_code": "r_c"},
     "[運用]\nジョブ a\\_b - 停止で中断しました (理由 code: r\\_c)"),
    ("job_state_changed", {"job_kind": "approve", "state": "cancelled", "result_code": None},
     "[運用]\nジョブ approve - 取り消されました"),
    ("job_state_changed", {"job_kind": "approve", "state": "queued", "result_code": "ok"},
     "[運用]\nジョブ approve - 受け付けられました"),
    ("job_state_changed", {"job_kind": "approve", "state": "running", "result_code": "ok"},
     "[運用]\nジョブ approve - 実行中です"),
    ("job_state_changed", {"job_kind": "approve", "state": "paused", "result_code": "ok"},
     "[運用]\nジョブ approve - 状態が変わりました"),
    ("guard_state_changed", {"guard_kind": "g_k", "state": "s_t", "generation": 2},
     "[運用]\nガード g\\_k - 状態が s\\_t になりました"),
    ("guard_state_changed", {"guard_kind": "kill_switch", "state": "released", "generation": 4},
     "[回復]\nkill switch - 解除されました (世代 4)"),
    ("guard_state_changed", {"guard_kind": "kill_switch", "state": "released", "generation": None},
     "[回復]\nkill switch - 解除されました"),
    ("guard_state_changed", {"guard_kind": "kill_switch", "state": "latched", "generation": None},
     "[警告]\nkill switch - 作動しました"),
    ("guard_state_changed", {"guard_kind": "kill_switch", "state": "resume_requested", "generation": 1},
     "[運用]\nガード kill\\_switch - 状態が resume\\_requested になりました"),
    ("guard_state_changed", {"guard_kind": "data_feed", "state": "latched", "generation": 1},
     "[運用]\nガード data\\_feed - 状態が latched になりました"),
    ("service_health_changed", {"component_code": "a_b", "health_code": "d_e"},
     "[運用]\na\\_b - 健全性が d\\_e になりました"),
    ("ops_request_terminal", {"endpoint_code": "e_p", "result_code": "r_c",
                              "authenticated_principal": "api:ops-bot"},
     "[運用]\n操作 e\\_p - 終了しました (結果 code: r\\_c)"),
])
def test_event_templates_escape_every_value_and_pick_the_right_branch(code, fields, expected):
    assert render_event(_event(code, fields)).content == expected


def test_approval_state_outside_the_known_pair_is_escaped_in_the_fallback_sentence():
    rendered = render_event(_event("approval_state_changed", {
        "state": "e_x", "decision_code": "approve", "decided_by": "api:ops-bot"}),
                            plugin_name="sma_cross")
    assert rendered.content == "[承認]\n#25 plugin sma\\_cross - 状態が変わりました (e\\_x)"


@pytest.mark.parametrize("name", ["../x", "@everyone", "with space", "", "A", 3])
def test_a_plugin_name_outside_the_name_grammar_is_never_written(name):
    rendered = render_event(_event("approval_state_changed", {
        "state": "approved", "decision_code": "approve"}), plugin_name=name)
    assert rendered.content == "[承認]\n#25 - 承認・配備しました (経路: 不明)"


@pytest.mark.parametrize(("state", "result_code", "expected"), [
    ("failed", "unavailable", "[運用]\n#7 承認の配備ジョブ - 失敗しました (理由 code: unavailable)"),
    ("failed", None, "[運用]\n#7 承認の配備ジョブ - 失敗しました"),
    ("cancelled", "unavailable", "[運用]\nジョブ approve - 取り消されました (理由 code: unavailable)"),
    ("shutdown", "unavailable", "[運用]\nジョブ approve - 停止で中断しました (理由 code: unavailable)"),
    ("done", "ok", "[運用]\nジョブ approve - 完了しました"),
])
def test_a_deploy_job_failure_names_its_approval_only_when_one_is_given(state, result_code, expected):
    rendered = render_event(_event("job_state_changed", {
        "job_kind": "approve", "state": state, "result_code": result_code}), approval_id=7)
    assert rendered.content == expected


_DATA_FEED_SENTENCES = {
    "stopped": "データの取得が止まり、新しい取引を止めています。既存の保護は続けています。回復すると自動で再開します",
    "awaiting_resume": "監視対象の価格系列でデータ取得の回復を確認しました。人の再開操作を待っていた記録です。SSH の端末から `afx ctl status` を確認してください。",
    "contact_stopped": "監視対象の価格系列で、停止中に届いた足が建玉の保護価格または指値に触れた可能性を検知した、または触れたかどうかを判定できなかったため、停止しました。SSH の端末から `afx ctl status` を確認してください。対象の注文と足を確認してください。",
    "resume_accepted": "再開要求を受理しました。SSH の端末から `afx ctl status` を確認してください。",
    "resume_already_ready": "既に停止は解除されています。SSH の端末から `afx ctl status` を確認してください。",
    "resume_rejected": "再開要求は受理されませんでした。SSH の端末から `afx ctl status` で理由を確認してください。",
    "resumed": "監視対象の価格系列のデータ停止から復帰し、データによる停止を解除しました。SSH の端末から `afx ctl status` を確認してください。他の停止条件は同画面で確認できます。",
}


_DATA_FEED_HEADS = {
    "stopped": ("警告", "停止しました"),
    "awaiting_resume": ("警告", "再開の操作を待っていた記録です"),
    "contact_stopped": ("警告", "停止しました (注文と足の確認が必要)"),
    "resume_accepted": ("運用", "再開の要求を受理しました"),
    "resume_already_ready": ("回復", "停止は既に解除されています"),
    "resume_rejected": ("警告", "再開の要求は受理されませんでした"),
    "resumed": ("回復", "再開しました"),
}


@pytest.mark.parametrize(("state", "expected"), sorted(_DATA_FEED_SENTENCES.items()))
def test_data_feed_guard_event_renders_a_fixed_sentence_without_internal_values(state, expected):
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "data_feed", "state": state, "generation": 66}))
    category, what = _DATA_FEED_HEADS[state]
    assert rendered.content == f"[{category}]\nデータの取得 - {what}\n{expected}"
    assert "66" not in rendered.content
    assert "世代" not in rendered.content


@pytest.mark.parametrize("generation", [0, 7, 66])
def test_data_feed_request_with_an_epoch_promises_a_result_notice(generation):
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "data_feed", "state": "resume_requested", "generation": generation}))
    assert rendered.content == ("[運用]\nデータの取得 - 再開の要求を記録しました\n"
                                "再開要求を記録しました。次の開場中の判定で結果を通知します。")


@pytest.mark.parametrize("generation", [None])
def test_data_feed_request_without_a_valid_epoch_keeps_the_compatible_sentence(generation):
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "data_feed", "state": "resume_requested", "generation": generation}))
    assert rendered.content == "[運用]\nデータの取得 - 再開を要求しました\nデータ取得の再開を要求しました。"
    assert "通知します" not in rendered.content


@pytest.mark.parametrize("state", sorted(_DATA_FEED_SENTENCES) + ["resume_requested"])
def test_kill_switch_guard_event_never_takes_a_data_feed_sentence(state):
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "kill_switch", "state": state, "generation": 3}))
    assert rendered.content == f"[運用]\nガード kill\\_switch - 状態が {escape_discord(state)} になりました"


def test_data_feed_guard_sentences_carry_no_amounts_counts_or_durations():
    for text in [*_DATA_FEED_SENTENCES.values()]:
        assert not any(ch.isdigit() for ch in text) and "%" not in text
        assert len(text) <= 600


def test_paper_dd_trip_text_names_the_ledger_id_and_carries_no_percentage():
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "paper_dd", "state": "tripped", "generation": 7})).content
    assert rendered == ("[警告]\npaper の DD - 作動を記録しました (作動 #7)\n"
                        "paper の DD 作動を記録しました (作動 #7)。記録のみで、取引は続けています。"
                        "操作は不要です。live なら新規の約定を止めていた地点で、HWM を付け直しました。")
    assert "%" not in rendered and "kill switch" not in rendered


@pytest.mark.parametrize("generation", [10**18, 2**63 - 1])
def test_paper_dd_trip_text_shows_the_ledger_id_up_to_the_sqlite_maximum(generation):
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "paper_dd", "state": "tripped", "generation": generation})).content
    assert rendered.startswith(
        f"[警告]\npaper の DD - 作動を記録しました (作動 #{generation})\n"
        f"paper の DD 作動を記録しました (作動 #{generation})。")


@pytest.mark.parametrize("generation", [2**63, int("9" * 19), 0])
def test_paper_dd_trip_text_without_a_usable_id_omits_the_number(generation):
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "paper_dd", "state": "tripped", "generation": generation})).content
    assert rendered.startswith(
        "[警告]\npaper の DD - 作動を記録しました (作動)\npaper の DD 作動を記録しました (作動)。")


def test_paper_dd_trip_with_a_negative_id_is_rejected_before_rendering():
    with pytest.raises(Exception):
        render_event(_event("guard_state_changed", {
            "guard_kind": "paper_dd", "state": "tripped", "generation": -1}))


@pytest.mark.parametrize("health", ["failed", "residual", "restored"])
def test_paper_account_record_health_text_uses_the_fault_word(health):
    rendered = render_event(_event("service_health_changed", {
        "component_code": "paper_account_record", "health_code": health})).content
    assert "口座記録の故障 (DD 記録を含む)" in rendered
    assert "paper_account_record" not in rendered


def test_the_residual_text_says_exits_may_be_stopped_and_the_ordinary_one_keeps_exits():
    def text(code):
        return render_event(_event("service_health_changed", {
            "component_code": "paper_account_record", "health_code": code})).content
    assert "exits・強制決済も止まっている" in text("residual")
    assert "続けています" not in text("residual")
    assert "決済・取消・exits は続けています" in text("failed")


def test_other_service_health_events_keep_the_generic_sentence():
    rendered = render_event(_event("service_health_changed", {
        "component_code": "trade_event_sink", "health_code": "degraded"})).content
    assert rendered == "[警告]\ntrade\\_event\\_sink - 健全性が degraded になりました"


def test_the_app_state_failure_text_names_the_scope_and_the_recovery_section():
    text = render_event(_event("service_health_changed", {
        "component_code": "app_state", "health_code": "failed"})).content
    assert "状態ファイル" in text
    assert "新規発注・指値約定・判断の起動を止めています" in text
    assert "建玉の保護は続いています" in text
    assert "docs/operations/bot-and-killswitch.md の『状態ファイルの復旧』" in text
    assert "daemon は止めないでください" in text
    assert "app_state" not in text


def test_the_app_state_recovery_text_does_not_promise_that_trading_resumed():
    text = render_event(_event("service_health_changed", {
        "component_code": "app_state", "health_code": "ok"})).content
    assert "状態ファイルの読取が回復しました" in text
    assert "状態ファイルによる停止を解除しました" in text
    # データ停止などの別の停止が重なっていれば再開していない
    assert "再開しました" not in text
    assert "app_state" not in text


def test_an_unknown_app_state_health_word_keeps_the_generic_sentence():
    rendered = render_event(_event("service_health_changed", {
        "component_code": "app_state", "health_code": "weird"})).content
    assert rendered == "[運用]\napp\\_state - 健全性が weird になりました"


@pytest.mark.parametrize("generation,label", [(17, "注文 #17"), (0, "注文"),
                                               ("17", "注文"), (None, "注文")])
def test_late_bar_notice_describes_the_unchanged_result_without_requesting_action(generation, label):
    rendered = render_event(_event("guard_state_changed", {
        "guard_kind": "late_bar", "state": "uncertain", "generation": generation}))
    assert rendered.content == (
        f"[警告]\n{label.removeprefix('注文 ') + ' ' if '#' in label else ''}注文 - "
        "後から届いた足が記録と合わないか、照合できません\n"
        f"{label}: 後から届いた足が注文の記録と食い違うか、照合できませんでした。"
        "注文の記録は変えていません。この通知への操作は不要です。")


@pytest.mark.parametrize("generation", [-2, True])
def test_invalid_generation_has_no_order_number_in_late_bar_text(generation):
    from afx_ops.gate.render import _event_notice
    text = _event_notice({"code": "guard_state_changed", "guard_kind": "late_bar",
                                 "state": "uncertain", "generation": generation}, None, None).text()
    assert text.startswith("[警告]\n注文 - ")
    assert "#" not in text


def test_idle_stop_notice_uses_the_configured_count():
    rendered = render_event(_event("job_state_changed", {
        "job_kind": "improve", "state": "done", "result_code": "idle_runs"}))
    assert rendered.content == "[運用]\n改善 - 止めました\nbacktest も提出も無い回が決めた回数続きました。"
