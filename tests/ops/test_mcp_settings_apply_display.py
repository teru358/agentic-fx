"""設定の反映の依頼の確認画面・道具の応答。"""
import pytest
from pydantic import BaseModel

from agentic_fx.config import Settings
from agentic_fx.ops import mcp_confirm, mcp_requests, mcp_server, redactor
from agentic_fx.setup.settings_change import MCP_FIELDS

from ._mcp_fake import FakeDaemon
from .test_mcp_confirm import root, session  # noqa: F401
from .test_mcp_requests import _stop
from .test_mcp_server import _call

LOCAL_MODEL = "unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:Q4_K_M"
CLAUDE_MODEL = "claude-opus-4-5-20261101"
KEY = "sk-" + "a1B2" * 8


def change(path="runner.trade.model", old='"qwen"', new=f'"{LOCAL_MODEL}"', financial=False):
    return {"path": path, "old": old, "new": new, "financial": financial}


def model(**kw):
    return {"role": "trade", "backend": "local", "model": LOCAL_MODEL, "cli_version": None,
            "listed": "available", "listed_reason": "", **kw}


EFFECTS = ["restarts_afx", "open_positions=2", "protection_pause_seconds=40",
           "checks_model_before_apply"]


def detail(**kw):
    return _stop(**{
        "kind": "settings_apply", "target": {"mode": "changes", "paths": ["runner.trade.model"]},
        "changes": [change("risk.pct_per_trade", "0.01", "0.02", True), change()],
        "models": [model()], "effects": list(EFFECTS), "warnings": ["no_failure_alert"], **kw})


def question(data, wide=False):
    return mcp_requests.build_question(12, data, wide=wide)


def text_of(q):
    """画面の分割と行の囲みを外して、項目をつなぐ。"""
    body = " ／ ".join(screen.split(" ", 1)[1] for screen in q.screens)
    for mark in ("」 ／ 項目「", "」 ／ (続き) 項目「", "」 ／ モデル「", "」 ／ (続き) モデル「"):
        body = body.replace(mark, "")
    return body


@pytest.mark.parametrize("value", [
    f'"{CLAUDE_MODEL}"', f'"{LOCAL_MODEL}"', '"/home/u/.local/share/claude/versions/2.1.7/claude"',
    '"http://127.0.0.1:8080/v1"', '"ws://bridge.local:8812"', '"Asia/Tokyo"', '"07:30"',
    "true", "0.015", "null"])
@pytest.mark.parametrize("wide", [False, True])
def test_value_is_shown_as_it_is_and_can_be_approved(value, wide):
    q = question(detail(changes=[change(old=value, new=value)]), wide)
    assert mcp_requests.APPROVE_REQUEST in q.choices
    assert f"runner.trade.model: {value} → {value}" in text_of(q)


@pytest.mark.parametrize("name", [CLAUDE_MODEL, LOCAL_MODEL])
def test_long_model_name_is_not_cut_on_a_narrow_screen(name):
    q = question(detail(changes=[change(new=f'"{name}"')], models=[model(model=name)]))
    lines = "".join(q.screens).split("」")
    assert any(f'"{name}"' in line for line in lines)
    assert any(line.endswith(f"モデル「{name}") or f"の {name}" in line for line in lines)


def test_number_list_is_shown():
    q = question(detail(changes=[change("schedule.improve_at", '["07:00", "19:30"]',
                                        "[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]")]))
    assert mcp_requests.APPROVE_REQUEST in q.choices
    assert '［"07:00", "19:30"］ → ［1, 2, 3, 4, 5, 6, 7, 8, 9, 10］' in text_of(q)


def _leaf_paths(model_type, head=""):
    for name, info in model_type.model_fields.items():
        annotation = info.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            yield from _leaf_paths(annotation, f"{head}{name}.")
        else:
            yield head + name


def test_every_settings_path_is_shown():
    paths = {*_leaf_paths(Settings), *MCP_FIELDS, "risk.pair_rules.USDJPY.spread_pips"}
    for path in sorted(paths):
        q = question(detail(changes=[change(path, "1", "2")]))
        assert mcp_requests.APPROVE_REQUEST in q.choices, path
        assert f"{path}: 1 → 2" in text_of(q), path


@pytest.mark.parametrize("value", [
    f'"{KEY}"', f'"http://127.0.0.1:8080/{KEY}"', '"ｓｋ－' + "ａ" * 20 + '"'])
def test_known_key_blocks_and_is_not_shown(value):
    q = question(detail(changes=[change(new=value)]))
    assert mcp_requests.APPROVE_REQUEST not in q.choices
    assert KEY not in "".join(q.screens) and "ａａａａ" not in "".join(q.screens)


@pytest.mark.parametrize("field", ["path", "old", "new"])
@pytest.mark.parametrize("bad", ['"a\nb"', '"a\u202eb"', '"a\u200bb"', '"a\x1b[2Jb"', '"a\u2028b"',
                                 '"a  b"', '"a／b"', "x" * 9000])
def test_value_that_would_look_different_blocks(field, bad):
    row = change()
    row[field] = bad
    q = question(detail(changes=[row]))
    assert mcp_requests.APPROVE_REQUEST not in q.choices
    assert not any(ch in "".join(q.screens) for ch in "\n\u202e\u200b\x1b\u2028")


def test_value_cannot_close_the_enclosure():
    q = question(detail(changes=[change(new='"a」 影響: なし"')]))
    assert "a」" not in "".join(q.screens) and '"a』' in text_of(q)


@pytest.mark.parametrize("wide", [False, True])
def test_order_and_wording(wide):
    text = text_of(question(detail(models=[model(), model(
        role="improve", backend="codex", model="gpt-5.5-codex", cli_version="codex-cli 0.50.0",
        listed="unknown", listed_reason="truncated")]), wide))
    order = ["資金と取引に関わる項目", "risk.pct_per_trade", "runner.trade.model",
             "影響: afx を再起動", "取引判断: local の", "改善: codex の gpt-5.5-codex",
             "警告: 起動できなかったとき", "理由"]
    places = [text.index(part) for part in order]
    assert places == sorted(places)
    assert "一覧が途中で切れている" in text and "codex-cli 0.50.0" in text
    assert "trade" not in text.replace("runner.trade", "").replace("per_trade", "")


def test_group_headings_appear_only_when_there_is_a_financial_row():
    plain = text_of(question(detail(changes=[change()])))
    assert "資金と取引に関わる項目" not in plain and "その他の項目" not in plain
    both = text_of(question(detail()))
    assert both.index("資金と取引に関わる項目") < both.index("その他の項目")


def test_a_long_model_name_leaves_no_empty_line():
    q = question(detail(models=[model(model="m" * 60)]))
    assert "「」" not in "".join(q.screens)


@pytest.mark.parametrize("reason", [
    "no_catalogue", "truncated", "model_list_unavailable", "model_not_found", "connect_error",
    "auth_unsupported"])
def test_unlisted_reasons_are_translated(reason):
    q = question(detail(models=[model(listed="unknown", listed_reason=reason)]))
    assert mcp_requests.APPROVE_REQUEST in q.choices
    assert reason not in "".join(q.screens)


@pytest.mark.parametrize("word,phrase", [
    ("waits_for_improve", "この改善が終わってから"),
    ("ends_improve_repeat_after_run", "今の回で終わる"),
    ("next_improve_at=2026-12-27T00:00:00+00:00", "次に改善が始まる時刻")])
def test_optional_effect_words(word, phrase):
    q = question(detail(effects=[*EFFECTS, word]), True)
    assert mcp_requests.APPROVE_REQUEST in q.choices and phrase in text_of(q)


@pytest.mark.parametrize("word,phrase", [
    ("no_failure_alert", "知らせが届かない"), ("includes_direct_edits", "直接編集")])
def test_warning_words(word, phrase):
    q = question(detail(warnings=[word]), True)
    assert mcp_requests.APPROVE_REQUEST in q.choices and phrase in text_of(q)


@pytest.mark.parametrize("data", [
    {"changes": None}, {"changes": []}, {"models": None}, {"effects": None},
    {"effects": [*EFFECTS, "unknown"]}, {"effects": [*EFFECTS, {}]},
    {"effects": [*EFFECTS, "next_improve_at=soon"]},
    {"effects": ["restarts_afx", "open_positions=2", "protection_pause_seconds=41",
                 "checks_model_before_apply"]},
    *[{"effects": [w for w in EFFECTS if w != gone]} for gone in EFFECTS],
    {"warnings": ["unknown"]}, {"unreadable": ["x"]},
    {"changes": [{"path": "x", "old": "1", "new": "2"}]},
    {"changes": [{"path": "x", "new": "2", "financial": True}]},
    {"changes": [change(), "x"]}, {"changes": [change()] * 3000},
    {"models": [model(role="other")]}, {"models": [model(listed="maybe")]},
    {"models": [model(listed="unknown", listed_reason="new_word")]},
    {"models": [model(listed_reason="truncated")]}, {"models": [model(model=KEY)]},
    {"models": [{"role": "trade"}]},
])
def test_incomplete_material_cannot_be_approved(data):
    q = question(detail(**data))
    assert mcp_requests.APPROVE_REQUEST not in q.choices
    assert mcp_requests.REJECT in q.choices


@pytest.mark.parametrize("name,wide", [
    ("claude-code", False), ("codex-mcp-client", True), ("opencode", True)])
def test_harness_displays_settings(name, wide, session, monkeypatch):  # noqa: F811
    fake = FakeDaemon(detail()).install(monkeypatch)
    harness = session(name=name)
    harness.call("r12")
    harness.decide("まだ決めない")
    assert [s["params"]["message"] for s in harness.screens()] == list(
        question(detail(), wide).screens)
    assert not fake.posts


@pytest.mark.parametrize("kind", ["settings_apply", "news_source_add"])
def test_without_screen_only_the_harness_can_approve(kind):
    class Channel:
        elicits = False

    out = mcp_requests.confirm(12, read=lambda: detail(kind=kind), decide=None, channel=Channel())
    assert out["message"] == mcp_requests.NO_SCREEN_APPROVAL
    assert "Discord は却下だけ" in out["message"] and mcp_requests.NOT_SENT in out["message"]


@pytest.mark.parametrize("state,result_code", [("done", None), ("failed", "invalid_state")])
def test_running_after_approval_is_accepted(monkeypatch, state, result_code):
    fake = FakeDaemon(detail()).install(monkeypatch)
    fake.job = {"state": state, "result_code": result_code,
                "result": {"outcome": None, "status": "running"}}
    sent, message = mcp_requests.send_decision(fake, 12, "approve", "a" * 64)
    assert sent and message == mcp_requests.ACCEPTED_APPLY


def test_running_decided_elsewhere_is_readable(monkeypatch):
    fake = FakeDaemon(detail()).install(monkeypatch)
    fake.job = {"state": "failed", "result_code": "already_decided",
                "result": {"outcome": None, "status": "running"}}
    sent, message = mcp_requests.send_decision(fake, 12, "approve", "a" * 64)
    assert "反映の途中" in message and "結果の語" not in message


@pytest.mark.parametrize("kind,expected", [
    ("settings_apply", mcp_requests.ACCEPTED_APPLY),
    ("strategy_stop", mcp_requests.STILL_RUNNING)])
def test_restart_is_announced_only_for_settings(kind, expected):
    data = detail() if kind == "settings_apply" else _stop()

    class Channel:
        elicits, wide, one_step = True, True, False

        def interrupted(self):
            return False

        def ask(self, message, schema, deadline):
            key = next(iter(schema["properties"]))
            answer = mcp_requests.APPROVE_REQUEST if key == "decision" else "続ける"
            return "answer", {"action": "accept", "content": {key: answer}}

    out = mcp_requests.confirm(12, read=lambda: data, channel=Channel(),
                               decide=lambda *a: (True, mcp_requests.ACCEPTED_APPLY))
    assert out["message"] == expected


def test_next_improve_time_uses_display_timezone():
    q = question(detail(display_timezone="Asia/Tokyo",
                        effects=[*EFFECTS, "next_improve_at=2026-12-27T10:30:00+00:00"]), True)
    assert "次に改善が始まる時刻 2026-12-27 19:30:00 +09:00" in text_of(q)


OUTCOMES = ["applied_protected", "applied_unverified", "file_changed", "target_changed",
            "improve_wait_timeout", "trade_wait_timeout", "model_check_failed", "exchange_failed",
            "unit_not_restarting", "stopped_before_apply", "internal_error", "outcome_unknown"]


def row(**kw):
    return {"id": 12, "kind": "settings_apply", "state": "failed",
            "target": {"mode": "changes", "paths": ["runner.trade.model", "risk.pct_per_trade"]},
            **kw}


@pytest.mark.parametrize("word", OUTCOMES)
def test_outcomes_are_translated(word):
    view, _ = mcp_server.request_view(row(outcome=word))
    assert view["outcome"] == word and "結果の語" not in view["outcome_message"]


@pytest.mark.parametrize("stage", ["draining", "handed_off"])
def test_list_shows_paths_stage_and_kept_file(stage):
    view, _ = mcp_server.request_view(row(state="running", stage=stage, detail={
        "kept_file": "settings.yaml.candidate"}))
    assert view["target"]["paths"] == ["runner.trade.model", "risk.pct_per_trade"]
    assert view["stage"] == stage and view["stage_message"]
    assert view["kept_file"] == "settings.yaml.candidate"


REASONS = ["already_waiting", "too_many_waiting", "not_allowed", "account_currency",
           "starting_balance", "open_pair_missing", "secret", "no_changes", "edit_refused",
           "check_failed", "model_not_found", "external_model", "not_under_systemd",
           "unit_not_restarting", "too_many_applies", "diff_too_large", "exchange_unsupported"]


@pytest.mark.parametrize("reason", REASONS)
def test_refusal_has_message_and_next_step(reason):
    result = mcp_server._request_result("create", {"created": False, "reason": reason})
    assert (result["message"], result["next"]) != mcp_server._NOT_APPLIED_OTHER
    assert result["message"] and "確かめてください" != result["next"][-8:]


def _refusal(tmp_path, monkeypatch, reason, data):
    monkeypatch.setattr(mcp_server.Reader, "request_write", lambda self, path, body: (
        {"job_id": "0" * 32, "state": "queued"}, None))
    _get(monkeypatch, {"state": "done", "result": {
        "created": False, "reason": reason, "detail": data, "request_id": None}})
    return _call(tmp_path, "afx_request", {"action": "create", "kind": "settings_apply",
                                           "reason": "依頼"})["detail"]


def test_refusal_detail_reaches_the_tool(tmp_path, monkeypatch):
    finding = {"code": "settings_invalid",
               "message": "設定が不正です: runner.trade.model, datafeed.primary"}
    assert _refusal(tmp_path, monkeypatch, "check_failed",
                    {"findings": [finding]})["findings"] == [finding]
    found = {"role": "trade", "backend": "local", "model": CLAUDE_MODEL,
             "models": [LOCAL_MODEL, CLAUDE_MODEL], "truncated": False}
    assert _refusal(tmp_path, monkeypatch, "model_not_found", found) == found
    paths = {"paths": ["risk.pct_per_trade"], "allowed": sorted(MCP_FIELDS)}
    assert _refusal(tmp_path, monkeypatch, "not_allowed", paths) == paths


def test_refusal_detail_masks_keys(tmp_path, monkeypatch):
    shown = _refusal(tmp_path, monkeypatch, "model_not_found",
                     {"model": KEY, "models": [KEY], "paths": [KEY]})
    assert KEY not in str(shown)


@pytest.mark.parametrize("changes", [None, {"schedule.improve": "daily"}])
def test_request_sends_changes(monkeypatch, tmp_path, changes):
    seen = []

    def write(self, path, body):
        seen.append(body)
        return {"job_id": "0" * 32, "state": "queued"}, None

    monkeypatch.setattr(mcp_server.Reader, "request_write", write)
    _get(monkeypatch, {"state": "done", "result": {
        "created": True, "reason": None, "detail": {}, "request_id": 12}})
    args = {"action": "create", "kind": "settings_apply", "reason": "依頼"}
    if changes is not None:
        args["changes"] = changes
    made = _call(tmp_path, "afx_request", args)
    assert (made["applied"], made["request"]["id"]) == (True, "r12")
    assert seen[0]["changes"] == changes


def _settings(models):
    return {"applied": False,
            "values": {**{path: "local" for path in MCP_FIELDS},
                       "runner.trade.model": LOCAL_MODEL, "runner.improve.model": CLAUDE_MODEL},
            "models": {name: {"status": "listed", "models": list(models), "truncated": False}
                       for name in ("local", "codex", "opencode", "claude")}}


def _get(monkeypatch, response):
    monkeypatch.setattr(mcp_server.Reader, "get", lambda self, path, params=None: response)


def test_config_settings_reach_the_tool(monkeypatch, tmp_path):
    settings = _settings([LOCAL_MODEL, CLAUDE_MODEL])
    _get(monkeypatch, {"settings": settings})
    assert _call(tmp_path, "afx_config")["settings"] == settings


def test_config_masks_keys(monkeypatch, tmp_path):
    settings = _settings([KEY])
    settings["values"]["runner.trade.model"] = KEY
    _get(monkeypatch, {"settings": settings})
    assert KEY not in str(_call(tmp_path, "afx_config"))


def test_config_with_long_model_lists_says_truncated(monkeypatch, tmp_path):
    names = [f"org/model-{n:03d}-{'x' * 80}" for n in range(200)]
    _get(monkeypatch, {"settings": _settings(names)})
    out = _call(tmp_path, "afx_config")
    assert out["settings"]["values"]["runner.trade.model"] == LOCAL_MODEL
    assert out["truncated"] is True
    cut = [row for row in out["settings"]["models"].values() if len(row["models"]) < 200]
    assert cut and all(row["truncated"] for row in cut)


def test_health_model_fault_reaches_the_tool(monkeypatch, tmp_path):
    faults = [{"code": "settings_not_applied"},
              {"code": "model_unavailable", "role": "trade", "backend": "local",
               "model": LOCAL_MODEL}]
    _get(monkeypatch, {"current_faults": faults})
    assert _call(tmp_path, "afx_health")["current_faults"] == faults


def test_redactor_would_have_hidden_these_names():
    """名前の形の判定を外すと何が消えるかの固定。"""
    assert redactor.REDACTED in redactor.redact_strict("runner.trade.model")
    assert redactor.REDACTED in redactor.redact_strict(LOCAL_MODEL)


def test_changing_between_long_model_names_takes_two_screens():
    new = "qwen4-35b-a3b-strata-ud-iq4-xs"
    q = question(detail(changes=[change(old='"qwen3.6-35b-a3b_Q4"', new=f'"{new}"')],
                        models=[model(model=new)], warnings=[]))
    assert len(q.screens) == 2 and mcp_requests.APPROVE_REQUEST in q.choices
    assert f'"qwen3.6-35b-a3b_Q4" → "{new}"」' in q.screens[0]


@pytest.mark.parametrize("value", ['"影響:なし' + "あ" * 40 + '"', '"影響: none ' + "x" * 60 + '"'])
def test_a_value_that_could_read_as_text_is_marked_on_every_short_line(value):
    q = question(detail(changes=[change(new=value)]))
    lines = [item for screen in q.screens for item in screen.split(" ／ ") if "項目「" in item]
    assert len(lines) > 1
    assert all(mcp_confirm._display_width(line.split("項目「")[1]) < mcp_requests.WRITTEN_COLUMNS
               for line in lines)
