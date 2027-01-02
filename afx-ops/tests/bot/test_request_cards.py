"""依頼のカード: 本文と選べる答え、承認との取り違え、決定と結果の文、再起動後の突き合わせ。"""
from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from types import SimpleNamespace

import discord
import pytest

from afx_ops.api_client import Decision, DecisionJob, Reply
from afx_ops.bot.adapter import WARNINGS_NOT_FETCHED, BotAdapter, BotSettings
from afx_ops.gate import render, request_card as cards
from afx_ops.gate import state as gate_state
from afx_ops.gate.service import BUTTON_HIDDEN_NOTE, REQUEST_UNKNOWN, GateService
from afx_ops.gate.state import ApprovalRecord, BotState
from afx_ops.gate.types import CustomIdError, Interaction, decode_custom_id, encode_custom_id

from _readable import READABLE

GUILD = 12345678901234567
CHANNEL = 12345678901234568
USER = 12345678901234570
SETTINGS = BotSettings(guild_id=GUILD, channel_id=CHANNEL, mention_role_id=None,
                       mention_user_ids=())
DIGEST = "d" * 64
OTHER = "e" * 64
JOB = "0" * 32


def material(**changes) -> dict:
    """daemon の依頼の詳細の形。"""
    data = {"id": 7, "kind": "policy_add", "state": "waiting", "origin": "supervisor",
            "created_at": "2026-12-26T00:00:00+00:00",
            "expires_at": "2026-12-27T00:00:00+00:00", "decided_at": None, "decided_via": None,
            "finished_at": None, "outcome": None, "target": {}, "reason_text": "理由の文",
            "digest": DIGEST, "before": {"policies": 1}, "after": {"policies": 2},
            "effects": ["changes_policy_of_every_mission"], "warnings": [],
            "written": [{"label": "reason", "text": "理由の文"},
                        {"label": "policy_text", "text": "本文"}],
            "unreadable": [], "choices": ["approve", "reject"]}
    data.update(changes)
    return data


def event(state: str, event_id: int = 1, kind: str = "policy_add") -> dict:
    return {"id": event_id, "ts": "2026-12-26T00:00:00+00:00", "code": "request_state_changed",
            "ref": "request:7", "fields": {"kind": kind, "state": state, "origin": "supervisor"}}


# ------------------------------------------------------------------ 本文と選べる答え

@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("choices", [[], ["approve"], ["reject"], ["approve", "reject"]])
def test_the_buttons_are_the_daemon_choices_and_never_more(choices, complete):
    data = material(choices=choices, unreadable=[] if complete else ["orders"])
    approve_blocked, reject_blocked = cards.blocks(-7, data)
    assert approve_blocked is not ("approve" in choices and complete)
    assert reject_blocked is ("reject" not in choices)
    labels = [c.label for c in render.primary_view(_record(
        approve_blocked=approve_blocked, reject_blocked=reject_blocked)).components]
    assert labels == (["Approve"] if not approve_blocked else []) + (
        ["Reject"] if not reject_blocked else [])


@pytest.mark.parametrize("changes", [
    {"effects": ["unknown_effect"]}, {"effects": "x"}, {"effects": [5]},
    {"warnings": ["unknown_warning"]}, {"warnings": None}, {"warnings": ["open_positions=x"]},
    {"unreadable": ["target"]}, {"unreadable": None},
    {"written": None}, {"written": [{"label": "reason", "text": 5}]},
    {"written": [{"label": "other", "text": "x"}]},
    {"written": [{"label": "reason", "text": "x"}]},
    {"written": [{"label": "policy_text", "text": "x"}]},
    {"kind": "unknown"}, {"target": None}, {"before": {}}, {"after": None},
    {"kind": "policy_remove", "target": {}},
    {"kind": "strategy_stop", "target": {"name": "Bad Name", "content_hash": "a"}},
    {"kind": "news_source_set", "target": {"source_id": 1, "name": "x" * 300, "enabled": True},
     "before": {"enabled": False}},
])
def test_anything_the_card_cannot_show_removes_the_approve_button(changes):
    data = material(**changes)
    assert cards.blocks(-7, data) == (True, False)
    assert "承認のボタンを" in cards.request_card(-7, data).text


def test_a_detail_of_another_request_offers_nothing():
    assert cards.blocks(-7, material(id=8)) == (True, True)


HOSTILE = ("x\n警告: 偽の警告\n依頼 r99 戦略の停止\n# 見出し <@123> <@&456> @everyone "
           "[link](https://example.invalid) ||s|| ```c``` \u202e\x1b[31m\u2028影響:")


def _written_lines(text: str) -> list[str]:
    lines = text.split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("書いた文 ("))
    end = next(i for i, line in enumerate(lines) if line.startswith(("期限:", "…(続き")))
    return lines[start + 1:end]


@pytest.mark.parametrize("repeat", [1, 8])
def test_every_line_of_a_written_text_is_marked_and_inert(repeat):
    text = HOSTILE * repeat
    data = material(written=[{"label": "reason", "text": text},
                             {"label": "policy_text", "text": text}])
    shown = cards.request_card(-7, data).text
    for line in shown.split("\n"):
        if "偽の警告" in line or "見出し" in line or "example" in line:
            assert line.startswith(cards.WRITTEN_MARK), line
    assert _written_lines(shown)
    assert all(line.startswith(cards.WRITTEN_MARK) for line in _written_lines(shown))
    for forbidden in ("<@123>", "<@&456>", "@everyone", "https://", "\u202e", "\x1b", "\u2028",
                      "```", "||s||"):
        assert forbidden not in shown
    assert not any(line.startswith(("警告:", "影響:", "#")) for line in shown.split("\n")
                   if "偽" in line or "見出し" in line)
    assert len(shown) <= render.BODY_CHARS


def test_folding_never_splits_an_escape():
    data = material(written=[{"label": "reason", "text": "*" * 300},
                             {"label": "policy_text", "text": "@" * 100}])
    for line in _written_lines(cards.request_card(-7, data).text):
        body = line[len(cards.WRITTEN_MARK):]
        assert not body.startswith("*") and not body.startswith(" ")
        assert (len(body) - len(body.rstrip("\\"))) % 2 == 0 and not body.endswith("@")


def test_a_text_too_long_to_show_loses_the_approve_button_only():
    fits = material(written=[{"label": "reason", "text": "r"},
                             {"label": "policy_text", "text": "a" * 1000}])
    assert cards.blocks(-7, fits) == (False, False)
    long = material(written=[{"label": "reason", "text": "r"},
                             {"label": "policy_text", "text": "a" * 4000}])
    card = cards.request_card(-7, long)
    assert (card.approve, card.reject) == (False, True)
    assert cards.LONG_NOTE in card.text and "…(続きがあります)" in card.text
    assert len(card.text) <= render.BODY_CHARS


# ------------------------------------------------------------------ 承認との取り違え

def _record(**changes):
    values = dict(approval_id=-7, message_id=102, guild_id=GUILD, channel_id=CHANNEL,
                  payload_sha256=DIGEST, display_generation=1, state="fresh")
    values.update(changes)
    return ApprovalRecord(**values)


def test_the_same_number_of_an_approval_and_a_request_never_meet():
    assert encode_custom_id("approve", 7) == "afx:v1:approve:7"
    assert encode_custom_id("approve", -7) == "afx:v1:approve:r7"
    assert decode_custom_id("afx:v1:approve:r7") == ("approve", -7)
    assert decode_custom_id("afx:v1:approve:7") == ("approve", 7)
    assert render.footer(-7, DIGEST, 1) != render.footer(7, DIGEST, 1)
    assert render.footer(-7, DIGEST, 1).startswith("afx-request:7:")
    for bad in ("afx:v1:approve:r0", "afx:v1:approve:-7", "afx:v1:approve:rr7"):
        with pytest.raises(CustomIdError):
            decode_custom_id(bad)


@pytest.mark.parametrize("record,custom,answer", [
    (_record(), "retry", "This control is invalid."),
    (_record(approve_blocked=True), "approve", BUTTON_HIDDEN_NOTE),
    (_record(reject_blocked=True), "reject", BUTTON_HIDDEN_NOTE),
])
def test_a_button_the_card_does_not_show_is_refused(record, custom, answer):
    gate = GateService(BotState.empty().with_record(record), guild_id=GUILD, channel_id=CHANNEL,
                       allowlist_user_ids=(USER,))
    result = gate.handle(Interaction(encode_custom_id(custom, -7), GUILD, CHANNEL, USER, 102, 1),
                         now=1)
    assert result.text == answer and gate.state.record(-7).state == "fresh"


@pytest.mark.parametrize("user,guild,generation", [
    (USER + 1, GUILD, 1), (USER, GUILD + 1, 1), (USER, GUILD, 2)])
def test_only_the_listed_user_on_the_current_card_can_start_a_decision(user, guild, generation):
    gate = GateService(BotState.empty().with_record(_record()), guild_id=GUILD,
                       channel_id=CHANNEL, allowlist_user_ids=(USER,))
    result = gate.handle(Interaction(encode_custom_id("approve", -7), guild, CHANNEL, user, 102,
                                     generation), now=1)
    assert result.confirm_view is None and gate.state.record(-7).state == "fresh"


# ------------------------------------------------------------------ 決定と結果

class Daemon:
    def __init__(self) -> None:
        self.data: dict | None = material()
        self.status = 200
        self.events_list: list[dict] = []
        self.posted: list[tuple] = []
        self.post: Reply | Exception = Reply(202, {"job_id": JOB, "state": "queued"}, None)
        self.job = Reply(200, {"state": "done", "result": None, "result_code": None}, None)
        #: POST を受けた後の依頼
        self.after: dict | None = None
        self.reads = 0

    def supervise_request(self, request_id, *, timeout=None):
        self.reads += 1
        if self.status != 200:
            return Reply(self.status, None, "x")
        return (Reply(404, None, "not_found") if self.data is None
                else Reply(200, dict(self.data), None))

    def decide_request(self, actor, request_id, decision, *, digest):
        self.posted.append((actor.value, request_id, decision, digest))
        if isinstance(self.post, Exception):
            raise self.post
        if self.after is not None:
            self.data = self.after
        job_id = (self.post.data or {}).get("job_id")
        return Decision(self.post, DecisionJob(job_id, actor) if job_id else None)

    def poll(self, job):
        return self.job

    def events(self, *, after, limit):
        page = [e for e in self.events_list if e["id"] > after]
        high = max((e["id"] for e in self.events_list), default=after)
        return Reply(200, {"events": page, "high_watermark": high}, None)

    def approvals(self, *, limit):
        return Reply(200, {"approvals": []}, None)

    def approval(self, approval_id, *, timeout=None):
        raise AssertionError("a request must never be read as an approval")


class Channel:
    def __init__(self) -> None:
        self.messages: dict[int, dict] = {}
        self.sent: list[dict] = []
        self._next = 900

    async def send(self, content=None, **kwargs):
        self._next += 1
        message = {"content": content, **kwargs}
        self.sent.append(message)
        self.messages[self._next] = message
        return SimpleNamespace(id=self._next)

    def get_partial_message(self, message_id):
        async def edit(**kwargs):
            self.messages[message_id].update(kwargs)
        return SimpleNamespace(edit=edit)

    async def history(self, limit=None):
        for item in ():
            yield item

    async def fetch_message(self, message_id):
        message = self.messages[message_id]
        embed = message["embed"]
        return SimpleNamespace(id=message_id, embeds=[embed],
                               channel=SimpleNamespace(id=CHANNEL),
                               author=SimpleNamespace(id=5))


class Bot:
    """state dir を共有する BotAdapter。``restart`` で process の起こし直しを写す。"""

    def __init__(self, tmp_path) -> None:
        self.fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        gate_state.save(self.fd, BotState(0, 0, (), True))
        self.daemon = Daemon()
        self.channel = Channel()
        self.clock = [1000.0]
        self.adapters: list[BotAdapter] = []
        self.start()

    def start(self) -> None:
        gate = GateService(gate_state.load(self.fd), guild_id=GUILD, channel_id=CHANNEL,
                           allowlist_user_ids=(USER,), client=self.daemon, state_dir_fd=self.fd)
        discord_client = SimpleNamespace(
            user=SimpleNamespace(id=5), add_view=lambda view, message_id=None: None,
            get_partial_messageable=lambda channel_id, guild_id=None: self.channel)
        self.adapter = BotAdapter(gate=gate, client=self.daemon, dir_fd=self.fd,
                                  settings=SETTINGS, discord_client=discord_client,
                                  now=lambda: self.clock[0])
        self.adapters.append(self.adapter)

    def restart(self) -> None:
        self.start()

        async def go():
            await self.adapter.prepare()
            await self.adapter.reconcile_startup()
        asyncio.run(go())

    def poll(self, *, later: float = 0.0) -> None:
        self.clock[0] += later
        asyncio.run(self.adapter.poll_once())

    def record(self):
        return self.adapter.gate.state.record(-7)

    def cards(self) -> list[dict]:
        return [m for m in self.channel.sent if "embed" in m]

    def labels(self) -> list[str]:
        card = next(iter(m for m in self.channel.messages.values() if "embed" in m))
        view = card.get("view")
        return [] if view is None else [item.label for item in view.children]

    def card_text(self) -> str:
        return next(iter(m for m in self.channel.messages.values() if "embed" in m))["content"]

    def click(self, action: str, message_id: int | None = None):
        record = self.record()
        request = Interaction(encode_custom_id(action, -7), GUILD, CHANNEL, USER,
                              record.message_id if message_id is None else message_id,
                              record.display_generation)
        result = self.adapter._decide(request)
        asyncio.run(self.adapter._sync_views())
        return result

    def decide(self, action: str = "approve"):
        asked = self.click("claim" if action == "approve" else "reject")
        assert asked.confirm_view is not None, asked.text
        assert self.adapter.gate.bind_confirm(-7, 5000)
        return self.click("confirm", 5000)

    def close(self) -> None:
        for adapter in self.adapters:
            adapter.close()
        os.close(self.fd)


@pytest.fixture
def bot(tmp_path):
    made = Bot(tmp_path)
    yield made
    made.close()


def _posted(bot: Bot) -> Bot:
    bot.daemon.events_list = [event("waiting")]
    bot.poll()
    assert len(bot.cards()) == 1
    return bot


def done(state: str, via: str | None = "discord", **changes) -> dict:
    return material(state=state, choices=[], decided_via=via,
                    decided_at="2026-12-26T01:00:00+00:00", **changes)


def test_a_waiting_event_posts_one_card_and_a_notice(bot):
    _posted(bot)
    bot.poll(later=60)
    assert len(bot.cards()) == 1 and bot.labels() == ["Approve", "Reject"]
    assert "[依頼]\n#r7 取引方針の追加 - 承認待ちです" in [m["content"] for m in bot.channel.sent]
    assert bot.card_text().startswith("[依頼]\n#r7 取引方針の追加 - 承認待ち")
    assert bot.adapter.gate.state.requests_owed == ()


@pytest.mark.parametrize("status", [500, 503, 429])
def test_a_card_that_cannot_be_read_is_remembered_and_posted_after_a_restart(bot, status):
    bot.daemon.status = status
    bot.daemon.events_list = [event("waiting")]
    bot.poll()
    # 後ろの通知を止めない
    assert bot.adapter.gate.state.cursor == 1 and not bot.cards()
    assert bot.adapter.gate.state.requests_owed == (7,)
    bot.daemon.status = 200
    bot.restart()
    bot.poll(later=600)
    assert len(bot.cards()) == 1 and bot.adapter.gate.state.requests_owed == ()


def test_an_old_daemon_without_the_route_does_not_stop_the_bot(bot):
    bot.daemon.data = None
    bot.daemon.events_list = [event("waiting")]
    bot.poll()
    bot.poll(later=60)
    assert not bot.cards() and bot.adapter.gate.state.requests_owed == ()
    bot.restart()
    assert bot.adapter.gate.state.cursor == 1


def test_a_restart_keeps_the_card_and_drops_the_open_confirmation(bot):
    _posted(bot)
    assert bot.click("claim").confirm_view is not None
    bot.restart()
    bot.poll(later=60)
    assert len(bot.cards()) == 1 and bot.record().state == "fresh"
    assert bot.labels() == ["Approve", "Reject"]


@pytest.mark.parametrize("state,word", [("done", "実行済み"), ("rejected", "却下"),
                                        ("expired", "期限切れ"), ("withdrawn", "取下げ"),
                                        ("invalidated", "無効"), ("unknown", "結果不明"),
                                        ("failed", "失敗")])
@pytest.mark.parametrize("how", ["event", "poll", "restart"])
def test_a_finished_request_loses_its_buttons(bot, state, word, how):
    _posted(bot)
    bot.daemon.data = done(state, "mcp")
    if how == "event":
        bot.daemon.events_list.append(event(state, 2))
        bot.poll()
    elif how == "poll":
        bot.poll(later=60)
    else:
        bot.restart()
    assert bot.record() is None
    card = next(m for m in bot.channel.messages.values() if "embed" in m)
    assert card["view"] is None and f"状態: {word}" in card["content"]
    assert "決めた経路: MCP" in card["content"]


def test_a_running_request_has_no_buttons_until_the_result(bot):
    _posted(bot)
    bot.daemon.data = done("running", "mcp")
    bot.poll(later=60)
    assert bot.record().state == "fresh" and bot.labels() == []
    assert "状態: 実行中" in bot.card_text()
    bot.daemon.data = done("done", "mcp")
    bot.poll(later=60)
    assert bot.record() is None and "状態: 実行済み" in bot.card_text()


@pytest.mark.parametrize("action,state,word", [("approve", "done", "実行済み"),
                                               ("reject", "rejected", "却下")])
def test_the_decision_carries_the_digest_and_reports_the_state(bot, action, state, word):
    _posted(bot)
    bot.daemon.after = done(state)
    result = bot.decide(action)
    assert bot.daemon.posted == [(f"discord:{USER}", 7, action, DIGEST)]
    assert result.text == f"依頼 r7: {word} (経路: Discord)"
    assert f"状態: {word}" in bot.card_text()


@pytest.mark.parametrize("code", ["payload_changed", "plugin_busy", "invalid_state",
                                  "internal", None])
def test_a_job_that_failed_without_a_result_says_it_is_still_waiting(bot, code):
    _posted(bot)
    bot.daemon.job = Reply(200, {"state": "failed", "result": None, "result_code": code}, None)
    result = bot.decide()
    words = {"payload_changed": "材料が変わった", "plugin_busy": "使用中", "invalid_state": "待ち",
             "internal": "結果不明", None: "待ちのまま"}
    assert words[code] in result.text
    assert bot.record().state == "fresh" and bot.labels() == ["Approve", "Reject"]


@pytest.mark.parametrize("state", ["failed", "invalidated", "unknown"])
def test_a_failed_job_whose_request_ended_is_terminal(bot, state):
    _posted(bot)
    bot.daemon.after = done(state)
    bot.daemon.job = Reply(200, {"state": "failed", "result": {"status": state},
                                 "result_code": "invalid_state"}, None)
    assert cards.state_word(state) in bot.decide().text
    assert bot.record() is None and bot.labels() == []


@pytest.mark.parametrize("code", [409, 400])
def test_a_request_decided_elsewhere_first_says_so(bot, code):
    _posted(bot)
    bot.daemon.after = done("done", "mcp")
    bot.daemon.post = Reply(code, None, "already_decided")
    result = bot.decide()
    assert result.text == "先に別の経路で決まりました。依頼 r7: 実行済み (経路: MCP)"
    assert bot.record() is None


def test_a_request_decided_before_the_first_press_opens_no_confirmation(bot):
    _posted(bot)
    bot.daemon.data = done("rejected", "mcp")
    result = bot.click("claim")
    assert result.confirm_view is None and "先に別の経路で決まりました" in result.text
    assert not bot.daemon.posted


def test_materials_that_changed_after_posting_open_no_confirmation(bot):
    _posted(bot)
    bot.daemon.data = material(digest=OTHER, before={"policies": 2}, after={"policies": 3})
    result = bot.click("claim")
    assert result.confirm_view is None and "材料が変わった" in result.text
    assert bot.record().payload_sha256 == OTHER and "方針 2 件 → 3 件" in bot.card_text()
    bot.daemon.after = done("done")
    bot.decide()
    assert bot.daemon.posted[0][3] == OTHER


def test_materials_that_changed_without_an_event_rewrite_the_card(bot):
    _posted(bot)
    bot.daemon.data = material(digest=OTHER, before={"policies": 2}, after={"policies": 3})
    bot.poll(later=60)
    assert bot.record().payload_sha256 == OTHER and "方針 2 件 → 3 件" in bot.card_text()


def test_an_approval_no_longer_offered_opens_no_confirmation(bot):
    _posted(bot)
    bot.daemon.data = material(choices=["reject"])
    result = bot.click("claim")
    assert result.confirm_view is None and result.text == BUTTON_HIDDEN_NOTE
    assert bot.record().state == "fresh"


def test_materials_that_changed_between_the_two_presses_send_nothing(bot):
    _posted(bot)
    assert bot.click("claim").confirm_view is not None
    bot.adapter.gate.bind_confirm(-7, 5000)
    bot.daemon.data = material(digest=OTHER)
    result = bot.click("confirm", 5000)
    assert "材料が変わった" in result.text and not bot.daemon.posted


@pytest.mark.parametrize("changes", [{"choices": ["reject"]}, {"unreadable": ["orders"]}])
def test_an_approval_that_stopped_being_offered_is_not_sent(bot, changes):
    _posted(bot)
    assert bot.click("claim").confirm_view is not None
    bot.adapter.gate.bind_confirm(-7, 5000)
    bot.daemon.data = material(**changes)
    assert bot.click("confirm", 5000).text == BUTTON_HIDDEN_NOTE and not bot.daemon.posted


def test_a_lost_post_is_reported_as_unknown_and_settled_later(bot):
    _posted(bot)
    bot.daemon.post = TimeoutError()
    assert bot.decide().text == REQUEST_UNKNOWN
    assert bot.record().state == "in_flight"
    bot.daemon.data = done("done")
    bot.poll(later=60)
    assert bot.record() is None and "状態: 実行済み" in bot.card_text()


@pytest.mark.parametrize("after", ["waiting", "done"])
def test_a_job_lost_by_a_daemon_restart_is_decided_from_the_request(bot, after):
    _posted(bot)
    bot.daemon.job = Reply(200, {"state": "running"}, None)
    assert bot.decide().text == "決定を処理中です"
    bot.daemon.job = Reply(404, None, "not_found")
    if after == "done":
        bot.daemon.data = done("done")
    bot.restart()
    bot.poll(later=60)
    if after == "waiting":
        assert bot.record().state == "fresh" and bot.labels() == ["Approve", "Reject"]
    else:
        assert bot.record() is None and "状態: 実行済み" in bot.card_text()


def test_a_failed_decision_job_is_not_called_a_deploy_of_an_approval():
    job = "0123456789abcdef" * 2
    event = {"id": 4, "ts": "2026-10-11T00:00:00+00:00", "code": "job_state_changed",
             "ref": f"job:{job}", "fields": {"job_kind": "request_decide", "state": "failed",
                                             "result_code": "outcome_unknown"}}
    for records, number in (((_record(state="in_flight", job_id=job, actor=f"discord:{USER}",
                                     action="approve", nonce="n", expiry=9, nonce_used=True),), "#r7 "), ((), "")):
        state = BotState.empty()
        for record in records:
            state = state.with_record(record)
        gate = GateService(replace(state, event_cursor_initialized=True), guild_id=GUILD,
                           channel_id=CHANNEL, allowlist_user_ids=(USER,), client=None)
        text = gate.plan_event(event).content
        assert text == (f"[運用]\n{number}依頼の決定の処理 - 完了以外で終わりました (理由 code: outcome\\_unknown)\n"
                        "今の状態は依頼のカードか確認画面で確かめてください。")
        assert "承認 #" not in text and "失敗" not in text


def test_the_event_notice_of_a_running_request_is_not_posted(bot):
    bot.daemon.events_list = [event("running")]
    bot.poll()
    assert not bot.channel.sent and bot.adapter.gate.state.cursor == 1


def test_a_snapshot_without_owed_requests_keeps_its_old_shape(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        gate_state.save(fd, BotState(0, 0, (), True))
        assert b"requests_owed" not in (tmp_path / gate_state.SNAPSHOT_NAME).read_bytes()
        gate_state.save(fd, BotState(0, 0, (_record(reject_blocked=True),), True, (3,)))
        loaded = gate_state.load(fd)
        assert loaded.requests_owed == (3,) and loaded.record(-7).reject_blocked
    finally:
        os.close(fd)


# ------------------------------------------------------------------ 承認のカード

def approval(**changes) -> dict:
    data = {"status": "pending", "payload_sha256": DIGEST,
            "change": {"name": "cand", "kind": "strategy", "classification": "updated",
                       "reason": None,
                       "params": {"items": [{"key": "p", "old": "1", "new": "2"}], "omitted": 0,
                                  "invalid_keys": 0, "flatten_omitted": 0, "reason": None},
                       "performance": {"in_sample": [{"pair": "USDJPY", "trades": 9, "pf": 1.1,
                                                      "avg_r": 0.1, "max_drawdown": 0.1}]}},
            "warnings": [], "base_check": {"state": "match"}}
    data.update(changes)
    return data


def _with_change(**changes):
    return approval(change={**approval()["change"], **changes})


def _params(**changes):
    return _with_change(params={**approval()["change"]["params"], **changes})


ROW = approval()["change"]["performance"]["in_sample"][0]

INCOMPLETE = [
    None, {"status": "pending", "change": None},
    _with_change(reason="too_large"), _with_change(kind=None),
    _with_change(classification="unknown"), _with_change(name="Bad Name"),
    _with_change(params=None), _params(omitted=1), _params(invalid_keys=1),
    _params(flatten_omitted=1), _params(reason="redacted"), _params(items=None),
    _params(items=[{"key": "p", "old": "1", "new": "2"}] * (render.PARAM_ROWS + 1)),
    _params(items=[{"key": "p", "old": "o" * 100, "new": "2"}]),
    _params(items=[{"key": "p", "old": None, "new": None}]),
    _params(items=[{"key": "p", "old": 1, "new": "2"}]),
    _with_change(performance=None), _with_change(performance={"in_sample": []}),
    _with_change(performance={"in_sample": [ROW] * (render.PERFORMANCE_ROWS + 1)}),
    _with_change(performance={"in_sample": [{**ROW, "trades": None}]}),
    _with_change(performance={"in_sample": [{**ROW, "avg_r": None}]}),
    _with_change(performance={"in_sample": [{**ROW, "max_drawdown": None}]}),
    approval(warnings="x"), approval(warnings=[{"code": "warnings_unreadable", "text": "t"}]),
    approval(warnings=[{"code": "c", "text": "w" * 500}]),
    approval(warnings=[{"code": "c", "text": "w…(省略)"}]),
    approval(warnings=[{"code": "c", "text": "w" * 300}] * 6),
    approval(gate_unreadable=True), approval(quality_matches_omitted=2),
    approval(base_check={"state": "unreadable"}),
]


def test_a_complete_approval_keeps_every_button():
    assert cards.blocks(7, approval()) == (False, False)
    assert cards.blocks(7, approval(candidate_origin=None)) == (False, False)


@pytest.mark.parametrize("data", INCOMPLETE)
def test_an_approval_with_unreadable_or_omitted_material_cannot_be_approved(data):
    assert cards.blocks(7, data) == (True, False)


def test_an_approval_that_does_not_fit_in_one_post_cannot_be_approved():
    items = [{"key": f"params.k{i}", "old": "o" * 70, "new": "n" * 70} for i in range(10)]
    data = _params(items=items)
    assert cards.blocks(7, data) == (False, False)
    data["warnings"] = [{"code": "c", "text": "w" * 300}] * 3
    assert cards.blocks(7, data) == (True, False)


# 状態の語を省いた短い見出しで縮む字数。そこまでは段落を落とさずに済む
_SHORTER = len(" - 承認待ち")


@pytest.mark.parametrize("over,blocked", [(0, False), (1, False), (_SHORTER, False),
                                          (_SHORTER + 1, True), (_SHORTER + 8, True)])
def test_a_paragraph_dropped_to_make_room_for_the_omission_mark_counts(monkeypatch, over,
                                                                       blocked):
    data = _with_change(summary=None)
    fits = len(render.render_approval(_record(approval_id=7), data))
    # 申告があると、申告を落として省略の印を足した本文が上限に収まるかで決まる
    mark = len("\n\n" + render.OMITTED_NOTE)
    monkeypatch.setattr(render, "BODY_CHARS", fits + mark - over)
    assert cards.blocks(7, _with_change(summary="申" * 200)) == (blocked, False)


def test_the_agent_claim_being_cut_is_not_an_omission():
    assert cards.blocks(7, _with_change(summary="申" * 900)) == (False, False)


VIEW_ROW = {"pair": "USDJPY", "scope": "in_sample", "previous": {"metrics": None},
            "current": {"pf": 1.0, "trades": 1, "avg_r": 0.1, "max_drawdown": 0.1}}


def reevaluation(rows, **changes) -> dict:
    return approval(candidate_origin="reevaluation",
                    reevaluation={"name": "cand", "rows": rows}, **changes)


def test_a_complete_reevaluation_keeps_reject():
    assert cards.blocks(7, reevaluation([VIEW_ROW])) == (False, False)


@pytest.mark.parametrize("data", [
    reevaluation([]), reevaluation("x"), reevaluation([VIEW_ROW] * 13),
    reevaluation([VIEW_ROW, {"pair": 5}]),
    reevaluation([VIEW_ROW], warnings="x"),
    reevaluation([VIEW_ROW], rejudge_findings=None),
])
def test_an_incomplete_reevaluation_offers_neither_approve_nor_reject(data):
    assert cards.blocks(7, data) == (True, True)
    text = render.render_approval(_record(approval_id=7), data)
    assert "承認と却下" in text
    view = render.primary_view(_record(approval_id=7, approve_blocked=True, reject_blocked=True))
    assert view.components == ()


class _ApprovalClient:
    def __init__(self, data) -> None:
        self.data = data
        self.sent: list[str] = []

    def approval(self, approval_id, *, timeout=None):
        return Reply(200, self.data, None)

    def approve(self, actor, approval_id, *, payload_sha256):
        self.sent.append("approve")

    def reject(self, actor, approval_id, *, payload_sha256, reason=None):
        self.sent.append("reject")


@pytest.mark.parametrize("action,data", [
    ("approve", _with_change(reason="too_large")),
    ("approve", approval(warnings="broken")),
    ("approve", approval(rejudge_findings=None)),
    ("retry", _params(omitted=1)),
    ("reject", reevaluation([])),
])
@pytest.mark.parametrize("stage", ["claim", "confirm"])
def test_material_that_became_unreadable_stops_an_old_card(tmp_path, action, data, stage):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    client = _ApprovalClient(data if stage == "claim" else
                             (reevaluation([VIEW_ROW]) if action == "reject" else approval()))
    gate = GateService(BotState.empty().with_record(_record(approval_id=7)), guild_id=GUILD,
                       channel_id=CHANNEL, allowlist_user_ids=(USER,), client=client)
    adapter = BotAdapter(gate=gate, client=client, dir_fd=fd, settings=SETTINGS,
                         discord_client=None)
    try:
        def press(custom, message_id):
            return adapter._decide(Interaction(encode_custom_id(custom, 7), GUILD, CHANNEL, USER,
                                               message_id, 1))

        asked = press("claim" if action == "approve" else action, 102)
        if stage == "confirm":
            assert asked.confirm_view is not None
            assert gate.bind_confirm(7, 5000)
            client.data = data
            asked = press("confirm", 5000)
        assert asked.confirm_view is None
        assert "ボタン" in asked.text or asked.text == WARNINGS_NOT_FETCHED
        record = gate.state.record(7)
        assert record.state == "fresh" and not client.sent
        # 押しても断るだけのボタンをカードに残さない
        assert record.reject_blocked if action == "reject" else record.approve_blocked
        assert record.edit_pending and record.content_pending
    finally:
        adapter.close()
        os.close(fd)


def test_a_user_removed_between_the_two_presses_sends_nothing(bot):
    _posted(bot)
    assert bot.click("claim").confirm_view is not None
    bot.adapter.gate.bind_confirm(-7, 5000)
    bot.adapter.gate.allowlist_user_ids = frozenset()
    bot.click("confirm", 5000)
    assert not bot.daemon.posted and bot.record().state == "fresh"


def news_add(**changes):
    data = material(kind="news_source_add", target={"name": "源", "fetcher": "feed",
                    "host": "example.org", "final_host": "other.example.org"},
                    before={"exists": False}, after={"enabled": True},
                    checked={"at": "2026-12-26T00:00:00+00:00", "articles": 3,
                             "with_body": 2, "latest": "2026-12-25T23:00:00+00:00"},
                    effects=["starts_news_collection"], written=[{"label": "reason", "text": "理由"}],
                    unreadable=["omitted_for_channel"], choices=["approve", "reject"])
    data.update(changes)
    return data


def test_news_add_card_hides_approval_and_private_written_material():
    data = news_add(written=[{"label": "reason", "text": HOSTILE},
                             {"label": "url", "text": "secret-path"},
                             {"label": "headline_1", "text": "secret-headline"}])
    card = cards.request_card(-7, data)
    for word in ("ニュース源の追加", "源", "feed", "example.org", "other.example.org",
                 "3 件", "2 件", "2026-12-25", "ニュース収集", "理由",
                 "URL はここに出しません。確認画面 (afx_confirm) で決めてください"):
        assert word in card.text
    assert "secret-path" not in card.text and "secret-headline" not in card.text
    assert "<@123>" not in card.text and "@everyone" not in card.text
    assert not card.approve and card.reject and len(card.text) <= 2000
    assert render._request_event(
        {"state": "waiting", "kind": "news_source_add", "ref": "request:7"}).text() == (
        "[依頼]\n#r7 ニュース源の追加 - 承認待ちです")


def test_news_add_name_and_reason_are_inert_and_fit():
    data = news_add(target={"name": HOSTILE * 50, "fetcher": "web", "host": "example.org",
                            "final_host": "example.org"},
                    written=[{"label": "reason", "text": HOSTILE * 50}])
    card = cards.request_card(-7, data)
    assert len(card.text) <= 2000 and not card.approve and card.reject
    assert "<@123>" not in card.text and "@everyone" not in card.text
    assert "```" not in card.text and "\u202e" not in card.text


@pytest.mark.parametrize("changes", [
    {"target": {"name": "x", "fetcher": "feed", "host": "example.org/path", "final_host": "example.org"}},
    {"before": {"exists": True}}, {"after": {"enabled": False}},
    {"checked": None}, {"checked": {"at": "bad", "articles": 3, "with_body": 2, "latest": None}},
    {"checked": {"at": "2026-12-26T00:00:00Z", "articles": 3, "with_body": 2}},
    {"checked": {"at": "2026-12-26T00:00:00Z", "articles": True, "with_body": 2, "latest": None}},
])
def test_news_add_invalid_material_is_not_displayed_as_valid(changes):
    card = cards.request_card(-7, news_add(**changes))
    assert not card.approve and card.reject
    assert "読めません" in card.text


def test_news_add_same_host_and_unknown_latest():
    card = cards.request_card(-7, news_add(target={"name": "源", "fetcher": "web",
                                               "host": "example.org", "final_host": "example.org"},
                                           checked={"at": "2026-12-26T00:00:00Z", "articles": 1,
                                                    "with_body": 0, "latest": None}, unreadable=[]))
    assert card.text.count("example.org") == 1 and "最新" in card.text and "不明" in card.text
    assert not card.approve and card.reject


def settings_material(**changes):
    return material(**{
        "kind": "settings_apply",
        "target": {"mode": "changes", "paths": ["runner.trade.model", "risk.pct_per_trade"]},
        "changes": [], "models": [], "effects": ["restarts_afx"],
        "written": [{"label": "reason", "text": "理由の文"}], **changes})


def test_settings_apply_is_only_approved_in_harness():
    card = cards.request_card(-7, settings_material())
    assert not card.approve and card.reject
    for part in ("設定の反映", "runner.trade.model", "risk.pct", "理由の文", "期限", "ハーネス"):
        assert part in card.text
    assert "読め" not in card.text


def test_settings_apply_card_stays_within_the_limit():
    card = cards.request_card(-7, settings_material(
        written=[{"label": "reason", "text": "理由" * 2000}], choices=[]))
    assert len(card.text) <= render.BODY_CHARS and not card.reject


@pytest.mark.parametrize("outcome", [
    "applied_protected", "applied_unverified", "file_changed", "target_changed",
    "improve_wait_timeout", "trade_wait_timeout", "model_check_failed", "exchange_failed",
    "unit_not_restarting", "stopped_before_apply", "internal_error", "start_failed", "outcome_unknown"])
def test_settings_apply_terminal(outcome):
    text = cards.request_terminal(-7, settings_material(state="failed", outcome=outcome))
    assert "結果: " in text and "runner.trade.model" in text and "読め" not in text


def replace_material(**changes):
    data = material(kind="policy_replace", target={"policy_id": 3},
                    before={"chars": 120}, after={"chars": 118},
                    written=[{"label": "reason", "text": "理由"},
                             {"label": "policy_before", "text": "前の0.5 *文*"},
                             {"label": "policy_text", "text": "後の0。5 *文*"}])
    data.update(changes)
    return data


def test_policy_replace_card_shows_both_original_texts_and_counts():
    card = cards.request_card(-7, replace_material(warnings=["policies_not_delivered=2"]))
    assert card.approve and card.reject
    for part in ("取引方針の書き換え", "対象: 取引方針 #3 を書き換え", "変更: 120 字 → 118 字",
                 r"前の本文\: 前の0.5 \*文\*", r"後の本文\: 後の0。5 \*文\*",
                 "方針が長く、2 件が全部は渡りません"):
        assert part in card.text
    assert "方針が長く、2 件が全部は渡りません" in cards.request_card(
        -7, material(warnings=["policies_not_delivered=2"])).text


@pytest.mark.parametrize("label", ["reason", "policy_before", "policy_text"])
def test_policy_replace_requires_each_written_item(label):
    data = replace_material()
    data["written"] = [item for item in data["written"] if item["label"] != label]
    assert cards.blocks(-7, data) == (True, False)


@pytest.mark.parametrize("label", ["policy_before", "policy_text"])
def test_policy_replace_unreadable_text_blocks_approval(label):
    card = cards.request_card(-7, replace_material(unreadable=[label]))
    assert not card.approve and card.reject
    assert "その他" not in card.text and "読めない項目" in card.text


def test_policy_replace_long_text_blocks_approval():
    data = replace_material()
    data["written"][1]["text"] = "前" * 1800
    data["written"][2]["text"] = "後" * 1800
    card = cards.request_card(-7, data)
    assert not card.approve and card.reject and cards.LONG_NOTE in card.text
    assert len(card.text) <= render.BODY_CHARS


def test_all_request_kind_names_and_replace_notification():
    assert render.REQUEST_KIND_WORDS == {
        "strategy_stop": "戦略の停止", "policy_add": "取引方針の追加",
        "policy_remove": "取引方針の削除", "policy_replace": "取引方針の書き換え",
        "news_source_set": "ニュース源の切替", "news_source_add": "ニュース源の追加",
        "settings_apply": "設定の反映"}
    assert render._request_event({"state": "waiting", "kind": "policy_replace",
                                  "ref": "request:7"}).text() == "[依頼]\n#r7 取引方針の書き換え - 承認待ちです"
