"""承認カード (Discord) の「土台」の警告行と、無効になった依頼の終端カード。"""
from __future__ import annotations

import pytest

from afx_ops import base_text
from afx_ops.gate import render
from afx_ops.gate.render import BODY_CHARS, render_approval, render_terminal
from afx_ops.gate.state import ApprovalRecord

RECORD = ApprovalRecord(approval_id=7, message_id=101, guild_id=12345678901234567,
                        channel_id=12345678901234568, payload_sha256="a" * 64,
                        display_generation=1, state="fresh")
CHANGE = {"name": "sma_cross", "kind": "strategy", "classification": "updated",
          "candidate_hash": "b" * 64, "baseline_hash": "c" * 64,
          "computed_at": "2026-10-19T00:00:00+00:00", "reason": None,
          "params": {"items": [{"key": "params.period", "old": "14", "new": "10"}],
                     "omitted": 0, "invalid_keys": 0, "flatten_omitted": 0, "reason": None},
          "performance": {"in_sample": [{"pair": "USDJPY", "trades": 120, "pf": 1.25,
                                         "avg_r": 0.05}], "holdout": []},
          "summary": "短い申告です"}
MISMATCH = {"state": "mismatch", "base": "a" * 12, "live": "b" * 12}
NONE_BUT_LIVE = {"state": "none_but_live", "base": "none", "live": "c" * 12}
UNREADABLE = {"state": "unreadable", "base": "d" * 12, "live": "unreadable"}


def _detail(base_check=None, status="pending", **fields):
    data = {"kind": "plugin", "status": status, "change": dict(CHANGE),
            "expires_at": "2026-10-26T00:00:00+00:00", "base_check": base_check}
    data.update(fields)
    return data


def _sections(content):
    return content.split("\n\n")


def _plain(text):
    return text.replace("\\", "")


# 受入 14 (Discord): 警告が出る 3 状態

@pytest.mark.parametrize("view,expected", [
    (MISMATCH, "警告: この候補の土台は配備中の版と違います (土台 " + "a" * 12 + " / 配備中 "
               + "b" * 12 + ")。このままでは配備できません"),
    ({**MISMATCH, "live": "none"}, "配備中 無し)"),
    ({**MISMATCH, "live": "plain"}, "配備中 plain)"),
    ({**MISMATCH, "base": "unknown"}, "土台 不明 /"),
    (NONE_BUT_LIVE, "警告: この候補は同名の配備中の版を見ずに作られました。"
                    "このままでは配備できません"),
    (UNREADABLE, "警告: 配備中の版を確かめられません"),
])
def test_ac14_the_card_shows_the_base_warning(view, expected):
    content = _plain(render_approval(RECORD, _detail(view)))
    assert expected in content


def test_ac14_the_warning_is_its_own_paragraph_before_the_change():
    sections = _sections(_plain(render_approval(RECORD, _detail(NONE_BUT_LIVE))))
    assert sections[0].startswith("[承認]\n#7 ")
    assert sections[1].startswith("警告: この候補は同名")
    assert sections[2].startswith("変更:")


# 受入 14: 一致・旧形式・bless・無い・壊れている

@pytest.mark.parametrize("view", [
    {"state": "match", "base": "a" * 12, "live": "a" * 12},
    {"state": "legacy", "base": None, "live": None},
    {"state": "unchecked", "base": None, "live": None},
    None, "mismatch", 5, [], {}, {"state": 5}, {"state": ["mismatch"]}, {"state": "nonsense"},
])
def test_ac14_the_card_shows_no_warning_otherwise(view):
    content = render_approval(RECORD, _detail(view))
    assert "警告" not in content
    assert content == render_approval(RECORD, {k: v for k, v in _detail(view).items()
                                              if k != "base_check"})


@pytest.mark.parametrize("view", [
    {"state": "mismatch", "base": {"x": 1}, "live": ["y"]},
    {"state": "mismatch"},
    {"state": "mismatch", "base": "<@123>\n@everyone", "live": "x" * 500},
])
def test_ac14_a_malformed_value_in_the_view_never_raises_and_is_never_echoed(view):
    content = render_approval(RECORD, _detail(view))
    assert "警告: この候補の土台は配備中の版と違います (土台 不明 / 配備中 不明)" in _plain(content)
    assert "everyone" not in content and "<@" not in content and "x" * 20 not in content


def test_ac14_a_terminal_card_never_shows_the_warning():
    content = render_terminal(RECORD, _detail(MISMATCH, status="approved",
                                              decided_at="2026-10-19T14:16:00+00:00"))
    assert "警告" not in content


# 受入 14: 文字数で省くとき、警告は比較成績より先に残る

def test_ac14_the_warning_outlives_the_performance_when_the_card_is_too_long(monkeypatch):
    change = dict(CHANGE, summary="申" * 300)
    change["params"] = {"items": [{"key": f"params.k{i}", "old": "o" * 30, "new": "n" * 30}
                                  for i in range(10)], "omitted": 0, "invalid_keys": 0,
                        "flatten_omitted": 0, "reason": None}
    full = render_approval(RECORD, _detail(None, change=change))
    assert "成績 (in-sample)" in full and "agent の申告" in full
    # 申告を省けばちょうど収まる上限。警告を足すと成績も省かないと収まらない
    budget = len(render_approval(RECORD, _detail(None, change=dict(change, summary=None)))) + 1
    # 読めない土台では、ボタンを外した理由の段落が足される
    budget += len(render.MATERIALS_HIDDEN_NOTE.format(id=7)) + 2
    monkeypatch.setattr(render, "BODY_CHARS", budget)
    shown = render_approval(RECORD, _detail(UNREADABLE, change=change))
    assert len(shown) <= budget
    plain = _plain(shown)
    assert "警告: 配備中の版を確かめられません" in plain
    assert "成績 (in-sample)" not in plain and "agent の申告" not in plain
    assert "変更:" in plain


def test_ac14_the_warning_survives_an_overlong_card_at_the_real_limit():
    change = dict(CHANGE, summary="申" * 300)
    change["params"] = {"items": [{"key": f"params.k{i}", "old": "o" * 40, "new": "n" * 40}
                                  for i in range(10)], "omitted": 0, "invalid_keys": 0,
                        "flatten_omitted": 0, "reason": None}
    change["performance"] = {"in_sample": [{"pair": f"P{i}", "trades": 9, "pf": 1.1, "avg_r": 0.1}
                                           for i in range(8)], "holdout": []}
    content = render_approval(RECORD, _detail(MISMATCH, change=change))
    assert len(content) <= BODY_CHARS
    assert "警告: この候補の土台は配備中の版と違います" in _plain(content)


# 受入 13 (Discord): invalidated の終端カード

def _terminal(reason, status="invalidated"):
    return _detail(None, status=status, decided_at="2026-10-19T14:16:00+00:00", reason=reason)


def test_ac13_status_labels_has_invalidated():
    assert render.STATUS_LABELS["invalidated"] == "無効"


def test_ac13_base_changed_adds_the_fixed_paragraph():
    content = render_terminal(RECORD, _terminal("base_changed"))
    sections = _sections(content)
    assert "状態: 無効 (2026-10-19 14:16 +00:00)" in sections
    assert base_text.BASE_CHANGED_TEXT in sections
    assert sections[0] == "[承認]\n#7 戦略 sma\\_cross - 無効 (更新)"
    assert any(s.startswith("変更:") for s in sections)
    assert content.count(base_text.BASE_CHANGED_TEXT) == 1


@pytest.mark.parametrize("reason", [None, "", "reevaluation_stale", "base_changed2", 5,
                                    "REJECT_REASON <@1>"])
def test_ac13_an_invalidated_card_without_that_reason_has_no_fixed_paragraph(reason):
    content = render_terminal(RECORD, _terminal(reason))
    assert "状態: 無効 (2026-10-19 14:16 +00:00)" in content
    assert base_text.BASE_CHANGED_TEXT not in content
    assert "REJECT_REASON" not in content and "reevaluation_stale" not in content


def test_ac13_the_superseded_invalidated_card_is_a_plain_invalid_card():
    content = render_terminal(RECORD, _terminal(None))
    sections = _sections(content)
    assert len(sections) == 6
    assert sections[:3] == ["[承認]\n#7 戦略 sma\\_cross - 無効 (更新)",
                            "状態: 無効 (2026-10-19 14:16 +00:00)",
                            "変更:\nparams.period: 14 → 10"]
    assert sections[3].startswith("成績 (in-sample):")
    assert sections[4:] == ["agent の申告 (未検証):\n> 短い申告です", render._guide(7)]


def test_ac13_a_pending_card_ignores_a_stale_base_changed_reason():
    content = render_approval(RECORD, _detail(None, reason="base_changed"))
    assert base_text.BASE_CHANGED_TEXT not in content


def test_ac13_a_legacy_invalidated_card_keeps_the_fixed_sentence_path():
    detail = {"status": "invalidated", "change": None, "reason": "base_changed",
              "decided_at": "2026-10-19T14:16:00+00:00"}
    content = render_terminal(RECORD, detail)
    assert content.startswith("[承認]\n#7 - 無効\n\n状態: 無効")
    assert "旧形式のため要約なし" in content


# 確認文 (Approve / Retry) の警告

from afx_ops.api_client import Reply
from afx_ops.bot.adapter import BotAdapter
from afx_ops.gate.render import ViewModel
from afx_ops.gate.types import GateResult, Interaction, encode_custom_id
from afx_ops.warning_text import WARNINGS_NOT_FETCHED

CONFIRM = GateResult("Confirm this decision.", confirm_view=ViewModel(()))


class _Client:
    def __init__(self, reply):
        self.reply, self.asked = reply, []

    def approval(self, approval_id):
        self.asked.append(approval_id)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class _State:
    def record(self, approval_id):
        return None


class _Gate:
    def __init__(self):
        self.released = []
        self.state = _State()

    def release_claim(self, approval_id):
        self.released.append(approval_id)


def _adapter(client):
    adapter = BotAdapter.__new__(BotAdapter)
    adapter.gate = _Gate()
    adapter.client = client
    adapter._next_poll_at = {}
    adapter._now = lambda: 100.0
    return adapter


def _request(action):
    return Interaction(custom_id=encode_custom_id(action, 7), guild_id=1, channel_id=2,
                       user_id=3, message_id=4, display_generation=1)


@pytest.mark.parametrize("action", ["claim", "approve", "retry"])
def test_the_confirmation_carries_the_base_warning(action):
    client = _Client(Reply(200, _detail(MISMATCH), None))
    result = _adapter(client)._with_base_warning(_request(action), CONFIRM)
    assert result.text == ("Confirm this decision.\n"
                           + base_text.warning_line(MISMATCH))
    assert result.confirm_view is CONFIRM.confirm_view and client.asked == [7]


@pytest.mark.parametrize("base_check", [None, {"state": "match", "base": "a" * 12,
                                               "live": "a" * 12}, "broken", [1]])
def test_the_confirmation_stays_plain_without_a_warning_state(base_check):
    result = _adapter(_Client(Reply(200, _detail(base_check), None)))._with_base_warning(
        _request("claim"), CONFIRM)
    assert result is CONFIRM


@pytest.mark.parametrize("reply", [RuntimeError("down"), Reply(500, None, None),
                                   Reply(404, None, None), Reply(429, None, 30),
                                   Reply(200, "not-a-dict", None),
                                   Reply(503, {"status": "pending"}, "busy"),
                                   Reply(200, {"warnings": None}, None),
                                   Reply(200, {"warnings": "x"}, None),
                                   Reply(200, {"warnings": [None]}, None),
                                   Reply(200, {"warnings": [{"text": ""}]}, None),
                                   Reply(200, {"warnings": [{"code": "warnings_unreadable",
                                                             "text": "x"}]}, None)])
@pytest.mark.parametrize("action", ["claim", "approve", "retry"])
def test_no_confirmation_is_offered_when_the_warnings_cannot_be_read(action, reply):
    adapter = _adapter(_Client(reply))
    result = adapter._with_base_warning(_request(action), CONFIRM)
    assert result.confirm_view is None and result.text == WARNINGS_NOT_FETCHED
    assert adapter.gate.released == [7]


def test_a_reject_confirmation_never_asks_for_the_base():
    client = _Client(Reply(200, _detail(MISMATCH), None))
    assert _adapter(client)._with_base_warning(_request("reject"), CONFIRM) is CONFIRM
    assert client.asked == []


def test_a_throttled_detail_defers_the_next_warning_question():
    client = _Client(Reply(429, None, 30))
    adapter = _adapter(client)
    adapter._with_base_warning(_request("claim"), CONFIRM)
    assert adapter._with_base_warning(_request("claim"), CONFIRM).confirm_view is None
    assert client.asked == [7]


def test_a_pressed_approve_returns_the_warning_through_the_real_gate(tmp_path):
    import os
    from afx_ops.bot.adapter import BotAdapter as Adapter
    from afx_ops.gate.service import GateService
    from afx_ops.gate.state import BotState
    guild, channel, user = 12345678901234567, 12345678901234568, 12345678901234569
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    client = _Client(Reply(200, _detail(MISMATCH), None))
    gate = GateService(BotState.empty().with_record(RECORD), guild_id=guild, channel_id=channel,
                       allowlist_user_ids=(user,), client=client, state_dir_fd=fd,
                       nonce_factory=lambda: "n" * 32)
    adapter = Adapter.__new__(Adapter)
    adapter.gate, adapter.client = gate, client
    adapter._next_poll_at = {}
    adapter._now = lambda: 1000.0
    adapter._reconcile_in_flight = lambda *_: None
    try:
        result = adapter._decide(Interaction(
            custom_id=encode_custom_id("claim", 7), guild_id=guild, channel_id=channel,
            user_id=user, message_id=101, display_generation=1))
        assert result.text == "Confirm this decision.\n" + base_text.warning_line(MISMATCH)
        assert gate.state.record(7).state == "claimed"
    finally:
        os.close(fd)


def test_a_press_without_warnings_leaves_no_confirmation_behind(tmp_path):
    """確認を出せなかった claim は解き、古い確認からは決定できず、押し直せて、却下も使える。"""
    import os
    from afx_ops.gate.service import GateService
    from afx_ops.gate.state import BotState
    guild, channel, user = 12345678901234567, 12345678901234568, 12345678901234569
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    client = _Client(Reply(503, None, None))
    gate = GateService(BotState.empty().with_record(RECORD), guild_id=guild, channel_id=channel,
                       allowlist_user_ids=(user,), client=client, state_dir_fd=fd,
                       nonce_factory=lambda: "n" * 32)
    adapter = BotAdapter.__new__(BotAdapter)
    adapter.gate, adapter.client = gate, client
    adapter._next_poll_at = {}
    adapter._now = lambda: 1000.0
    adapter._reconcile_in_flight = lambda *_: None

    def press(action, message_id=101):
        return adapter._decide(Interaction(
            custom_id=encode_custom_id(action, 7), guild_id=guild, channel_id=channel,
            user_id=user, message_id=message_id, display_generation=1))

    try:
        refused = press("claim")
        assert refused.confirm_view is None and refused.text == WARNINGS_NOT_FETCHED
        assert gate.state.record(7).state == "fresh"
        late = press("confirm", message_id=300)
        assert late.decision is None
        client.reply = Reply(200, _detail(), None)
        adapter._next_poll_at = {}
        assert press("claim").confirm_view is not None
        press("cancel", message_id=300)
        client.reply = Reply(503, None, None)
        gate._replace(gate.state, RECORD)
        assert press("reject").confirm_view is not None
    finally:
        os.close(fd)
