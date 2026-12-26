"""表示の更新・再投稿・View の世代の結線を、偽の channel で直接確かめる (discord の接続は開かない)。"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import replace
from types import SimpleNamespace

import discord
import pytest

from afx_ops.api_client import Reply
from afx_ops.bot import adapter as adapter_module
from afx_ops.bot.adapter import BotAdapter, BotFailure, BotSettings
from afx_ops.gate.render import footer
from afx_ops.gate.service import GateService
from afx_ops.gate.state import ApprovalRecord, BotState
from afx_ops.gate.types import DecisionPlan, GateResult, encode_custom_id
from _readable import READABLE

GUILD = 12345678901234567
CHANNEL = 12345678901234568
SETTINGS = BotSettings(guild_id=GUILD, channel_id=CHANNEL, mention_role_id=None,
                       mention_user_ids=())
DIGEST = "a" * 64


class _NoMentions:
    """edit に渡った allowed_mentions が mention を一切許さないことを == で表す。"""

    def __eq__(self, other):
        return isinstance(other, discord.AllowedMentions) and other.to_dict() == {"parse": []}

    __hash__ = None


_NO_MENTIONS = _NoMentions()



def _record(**changes):
    values = dict(approval_id=7, message_id=101, guild_id=GUILD, channel_id=CHANNEL,
                  payload_sha256=DIGEST, display_generation=1, state="fresh")
    values.update(changes)
    return ApprovalRecord(**values)


def _not_found() -> discord.NotFound:
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"),
                            {"code": 10008, "message": "Unknown Message"})


class _Partial:
    def __init__(self, channel, message_id) -> None:
        self._channel, self._id = channel, message_id

    async def edit(self, **kwargs) -> None:
        self._channel.edits.append((self._id, kwargs))
        outcomes = self._channel.edit_outcomes.get(self._id)
        outcome = outcomes.pop(0) if outcomes else "ok"
        if outcome == "gone":
            raise _not_found()
        if outcome == "fail":
            raise OSError("down")


class _Channel:
    def __init__(self) -> None:
        self.edits: list[tuple[int, dict]] = []
        self.edit_outcomes: dict[int, list[str]] = {}
        self.sent: list[dict] = []
        self.fetched: dict[int, object] = {}
        self.send_fails = False
        self.history_items: list = []
        self._next = 900

    def get_partial_message(self, message_id):
        return _Partial(self, message_id)

    async def send(self, content=None, **kwargs):
        if self.send_fails:
            raise OSError("down")
        self._next += 1
        self.sent.append({"content": content, **kwargs})
        return SimpleNamespace(id=self._next)

    async def history(self, limit=None):
        for item in self.history_items[:limit]:
            yield item

    async def fetch_message(self, message_id):
        found = self.fetched.get(message_id)
        if found is None:
            raise _not_found()
        return found


class _Discord:
    user = SimpleNamespace(id=5)

    def __init__(self, channel) -> None:
        self.channel = channel
        self.views: list[tuple[object, int | None]] = []

    def get_partial_messageable(self, channel_id, guild_id=None):
        return self.channel

    def add_view(self, view, message_id=None) -> None:
        self.views.append((view, message_id))


class _Client:
    def __init__(self, listed=(7,)) -> None:
        self.listed = listed

    def approval(self, approval_id: int, *, timeout=None) -> Reply:
        return Reply(200, {"status": "pending", **READABLE, "payload_sha256": DIGEST}, None)

    def approvals(self, *, limit: int) -> Reply:
        return Reply(200, {"approvals": [{"id": i} for i in self.listed]}, None)


def _posted(approval_id=7):
    return SimpleNamespace(
        id=101, embeds=[SimpleNamespace(footer=SimpleNamespace(text=footer(approval_id, DIGEST, 1)))],
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=_Discord.user.id))


@pytest.fixture
def harness(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    clock = [1000.0]
    made = []

    def build(record, channel=None, *, others=()):
        channel = _Channel() if channel is None else channel
        state = BotState.empty().with_record(record)
        for other in others:
            state = state.with_record(other)
        gate = GateService(state, guild_id=GUILD, channel_id=CHANNEL,
                           allowlist_user_ids=(), client=_Client(), state_dir_fd=fd)
        adapter = BotAdapter(gate=gate, client=gate.client, dir_fd=fd, settings=SETTINGS,
                             discord_client=_Discord(channel), now=lambda: clock[0])
        made.append(adapter)
        return adapter, channel, clock

    yield build
    for adapter in made:
        adapter.close()
    os.close(fd)


def test_a_deleted_pending_post_is_reposted_and_the_record_follows_the_new_message(harness):
    adapter, channel, _ = harness(_record(display_generation=2, edit_pending=True))
    channel.edit_outcomes[101] = ["gone"]

    async def go():
        await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.sent) == 1
    record = adapter.gate.state.record(7)
    assert (record.message_id, record.display_generation, record.edit_pending) == (901, 3, False)
    assert 101 not in adapter._routes and 901 in adapter._routes
    assert adapter.gate._read_state().record(7) == record


def _crash_after_send(adapter, channel):
    """send の後、置換の保存で止まる (process の死を、保存の失敗で再現する)。"""
    real = adapter._save
    sent_before = len(channel.sent)

    def save() -> None:
        if len(channel.sent) > sent_before:
            raise BotFailure("bot_state_invalid")
        real()
    adapter._save = save


def test_a_repost_that_stopped_after_sending_is_adopted_after_a_restart_not_posted_twice(harness):
    adapter, channel, _ = harness(_record())
    channel.edit_outcomes[101] = ["gone"]
    _crash_after_send(adapter, channel)
    with pytest.raises(BotFailure):
        asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert len(channel.sent) == 1
    # 意図は送信の前に保存されている。再起動後はその snapshot から始まる
    persisted = adapter.gate._read_state().record(7)
    assert (persisted.message_id, persisted.repost_generation) == (101, 2)
    channel.history_items = [SimpleNamespace(
        id=901, embeds=[SimpleNamespace(footer=SimpleNamespace(text=footer(7, DIGEST, 2)))],
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=_Discord.user.id))]
    restarted, _, _ = harness(persisted, channel)
    asyncio.run(restarted.reconcile_startup())
    assert len(channel.sent) == 1
    record = restarted.gate.state.record(7)
    assert (record.message_id, record.display_generation, record.repost_generation) == (901, 2, None)
    assert 901 in restarted._routes


def test_a_repost_whose_send_never_arrived_is_posted_once_after_a_restart(harness):
    adapter, channel, _ = harness(_record())
    channel.edit_outcomes[101] = ["gone"]
    channel.send_fails = True
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    persisted = adapter.gate._read_state().record(7)
    assert persisted.repost_generation == 2 and channel.sent == []
    channel.send_fails = False
    restarted, _, _ = harness(persisted, channel)
    asyncio.run(restarted.reconcile_startup())
    assert len(channel.sent) == 1
    record = restarted.gate.state.record(7)
    assert (record.message_id, record.display_generation, record.repost_generation) == (901, 2, None)


def test_a_post_that_became_terminal_while_the_repost_was_sending_is_shown_as_terminal(harness):
    adapter, channel, clock = harness(_record())
    channel.edit_outcomes[101] = ["gone"]
    channel.edit_outcomes[901] = ["fail"]
    real_send = channel.send

    async def send(content=None, **kwargs):
        message = await real_send(content, **kwargs)
        adapter.gate.settle(7)
        return message
    channel.send = send

    async def go():
        await adapter._update_display(adapter.gate.state.record(7))
        record = adapter.gate.state.record(7)
        # 終端のまま新しい投稿を指し、View を外す表示は未反映として残る
        assert (record.state, record.message_id, record.edit_pending) == ("done", 901, True)
        assert 901 not in adapter._routes and 101 not in adapter._routes
        clock[0] += 1000
        await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    shown = {"content": "Approval is no longer active.", "view": None,
             "allowed_mentions": _NO_MENTIONS}
    assert [edit for edit in channel.edits if edit[0] == 901] == [(901, shown), (901, shown)]
    assert adapter.gate.state.record(7) is None


def test_two_concurrent_reposts_of_one_record_leave_one_post_whose_footer_matches_the_generation(harness):
    adapter, channel, _ = harness(_record())
    record = adapter.gate.state.record(7)

    async def go():
        return await asyncio.gather(adapter._repost(record), adapter._repost(record))

    outcomes = asyncio.run(go())
    committed = adapter.gate.state.record(7)
    assert sorted(outcomes) == [False, True] and len(channel.sent) == 1
    assert channel.sent[0]["embed"].footer.text == footer(7, DIGEST, committed.display_generation)
    assert (committed.message_id, committed.display_generation, committed.repost_generation) == (901, 2, None)
    assert [route.generation for route in adapter._routes.values()] == [2]


def test_a_display_update_and_a_repost_of_one_record_do_not_interleave(harness):
    adapter, channel, _ = harness(_record())
    channel.edit_outcomes[101] = ["gone"]
    record = adapter.gate.state.record(7)

    async def go():
        await asyncio.gather(adapter._update_display(record), adapter._repost(record))

    asyncio.run(go())
    committed = adapter.gate.state.record(7)
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].footer.text == footer(7, DIGEST, committed.display_generation)
    assert [route.generation for route in adapter._routes.values()] == [committed.display_generation]


def test_a_repost_whose_intent_changed_while_sending_is_not_committed_and_its_post_is_closed(harness):
    adapter, channel, _ = harness(_record())
    real_send = channel.send

    async def send(content=None, **kwargs):
        message = await real_send(content, **kwargs)
        record = adapter.gate.state.record(7)
        adapter.gate.state = adapter.gate.state.replace_record(
            replace(record, repost_generation=record.display_generation + 5))
        return message
    channel.send = send

    assert asyncio.run(adapter._repost(adapter.gate.state.record(7))) is False
    record = adapter.gate.state.record(7)
    assert (record.message_id, record.display_generation) == (101, 1)
    assert 901 not in adapter._routes
    assert channel.edits == [(901, {"content": "Approval is no longer active.", "view": None,
             "allowed_mentions": _NO_MENTIONS})]


def test_a_failed_repost_of_a_deleted_post_is_retried_with_backoff(harness):
    adapter, channel, clock = harness(_record(edit_pending=True))
    channel.edit_outcomes[101] = ["gone", "gone"]
    channel.send_fails = True

    async def go():
        await adapter._update_display(adapter.gate.state.record(7))
        await adapter._update_display(adapter.gate.state.record(7))
        clock[0] += 1000
        channel.send_fails = False
        await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.edits) == 2 and len(channel.sent) == 1
    assert adapter.gate.state.record(7).message_id == 901


def test_a_deleted_post_of_a_terminal_record_drops_the_record_without_reposting(harness):
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    channel.edit_outcomes[101] = ["gone"]
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert channel.sent == []
    assert adapter.gate.state.record(7) is None
    assert adapter.gate._read_state().record(7) is None


def test_a_startup_adopt_edit_failure_is_counted_and_backed_off(harness):
    adapter, channel, clock = harness(_record())
    channel.fetched[101] = _posted()
    channel.edit_outcomes[101] = ["fail"]

    async def go():
        await adapter.reconcile_startup()
        assert len(channel.edits) == 1
        # backoff の間は同じ表示の edit を繰り返さない
        await adapter._update_display(adapter.gate.state.record(7))
        assert len(channel.edits) == 1
        clock[0] += adapter_module.EDIT_BACKOFF_SECONDS + 1
        await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.edits) == 2
    assert adapter._edit_retry == {}


def test_a_startup_adopt_gives_up_after_the_retry_limit(harness):
    adapter, channel, clock = harness(_record())
    channel.fetched[101] = _posted()
    channel.edit_outcomes[101] = ["fail"] * 100

    async def go():
        await adapter.reconcile_startup()
        for _ in range(adapter_module.EDIT_RETRY_LIMIT + 3):
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.edits) == adapter_module.EDIT_RETRY_LIMIT


def test_a_post_missing_at_startup_is_reposted_instead_of_adopted(harness):
    adapter, channel, _ = harness(_record())
    asyncio.run(adapter.reconcile_startup())
    assert len(channel.sent) == 1
    record = adapter.gate.state.record(7)
    assert (record.message_id, record.display_generation) == (901, 2)


def test_an_adopted_post_deleted_before_its_edit_is_reposted(harness):
    adapter, channel, _ = harness(_record())
    channel.fetched[101] = _posted()
    channel.edit_outcomes[101] = ["gone"]
    asyncio.run(adapter.reconcile_startup())
    assert len(channel.sent) == 1
    assert adapter.gate.state.record(7).message_id == 901


def test_a_view_keeps_the_generation_it_was_made_for(harness):
    adapter, _, _ = harness(_record(display_generation=1))
    seen: list[int | None] = []

    async def on_component(interaction, *, message_id, generation) -> None:
        seen.append(generation)

    adapter.on_component = on_component

    async def go():
        old = adapter._register(adapter.gate.state.record(7))
        adapter._register(_record(display_generation=2))
        click = SimpleNamespace(message=_posted())
        await old.children[0].callback(click)
        new = adapter._routes[101].view
        await new.children[0].callback(click)

    asyncio.run(go())
    assert seen == [1, 2]


def test_a_post_from_a_past_generation_is_never_adopted_by_a_repost_recovery(harness):
    adapter, channel, _ = harness(_record(repost_generation=2))
    stale = SimpleNamespace(
        id=800, embeds=[SimpleNamespace(footer=SimpleNamespace(text=footer(7, DIGEST, 1)))],
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=_Discord.user.id))
    channel.history_items = [stale]
    assert asyncio.run(adapter._repost(adapter.gate.state.record(7))) is True
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].footer.text == footer(7, DIGEST, 2)
    assert adapter.gate.state.record(7).message_id == 901


def test_only_the_post_of_the_new_generation_is_adopted_by_a_repost_recovery(harness):
    adapter, channel, _ = harness(_record(repost_generation=2))
    stale = SimpleNamespace(
        id=800, embeds=[SimpleNamespace(footer=SimpleNamespace(text=footer(7, DIGEST, 1)))],
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=_Discord.user.id))
    fresh = SimpleNamespace(
        id=850, embeds=[SimpleNamespace(footer=SimpleNamespace(text=footer(7, DIGEST, 2)))],
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=_Discord.user.id))
    channel.history_items = [stale, fresh]
    asyncio.run(adapter._repost(adapter.gate.state.record(7)))
    assert channel.sent == [] and adapter.gate.state.record(7).message_id == 850


def test_a_429_seen_by_the_decision_precheck_defers_the_next_poll(harness):
    adapter, _, clock = harness(_record(state="in_flight", actor="discord:12345678901234569",
                                        action="approve", nonce="n", expiry=5000))
    adapter.gate.allowlist_user_ids = (12345678901234569,)

    class Throttled(_Client):
        def approval(self, approval_id, *, timeout=None):
            return Reply(429, None, "rate", 30)

    adapter.gate.client = Throttled()
    plan = DecisionPlan(7, "approve", "discord:12345678901234569", DIGEST)
    adapter.gate.handle = lambda request, now: GateResult("x", decision=plan)
    adapter._decide(SimpleNamespace(custom_id=None))
    assert not adapter._poll_due(7)
    clock[0] += 31
    assert adapter._poll_due(7)


def test_a_repost_does_not_send_before_the_retry_after_deadline(harness):
    adapter, channel, clock = harness(_record())
    adapter._next_poll_at[7] = clock[0] + 10
    assert asyncio.run(adapter._repost(adapter.gate.state.record(7))) is False
    assert channel.sent == []
    assert adapter.gate.state.record(7).repost_generation is None
    clock[0] += 11
    assert asyncio.run(adapter._repost(adapter.gate.state.record(7))) is True
    assert len(channel.sent) == 1


def test_a_terminal_record_whose_edit_keeps_failing_is_dropped_at_the_retry_limit(harness):
    adapter, channel, clock = harness(_record(state="done", edit_pending=True))
    channel.edit_outcomes[101] = ["fail"] * 100

    async def go():
        for _ in range(adapter_module.EDIT_RETRY_LIMIT):
            assert adapter.gate.state.record(7) is not None
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.edits) == adapter_module.EDIT_RETRY_LIMIT
    assert adapter.gate.state.record(7) is None
    assert adapter.gate._read_state().record(7) is None
    assert adapter._edit_retry == {}


ROLE = 12345678901234569
USER = 12345678901234570


def test_an_approval_post_never_pings_the_configured_role_or_users_even_with_their_notation(harness):
    adapter, channel, _ = harness(_record())
    adapter.settings = BotSettings(guild_id=GUILD, channel_id=CHANNEL, mention_role_id=ROLE,
                                   mention_user_ids=(USER,))
    hostile = {"status": "pending", **READABLE, "payload_sha256": DIGEST, "change": {
        "name": "sma_cross", "kind": "strategy", "classification": "new",
        "params": {"items": []}, "performance": {"in_sample": []},
        "summary": f"<@&{ROLE}> <@{USER}> @everyone"}}

    class Client(_Client):
        def approval(self, approval_id, *, timeout=None):
            return Reply(200, hostile, None)
    adapter.client = Client()
    channel.edit_outcomes[101] = ["gone"]

    asyncio.run(adapter._repost(adapter.gate.state.record(7)))
    sent = channel.sent[0]
    assert sent["allowed_mentions"].to_dict() == {"parse": []}
    assert f"<@&{ROLE}>" not in sent["content"] and f"<@{USER}>" not in sent["content"]
    assert "@everyone" not in sent["content"]


class _DecidedClient(_Client):
    def __init__(self, reply=None, error=None) -> None:
        super().__init__()
        self.reply, self.error, self.calls = reply, error, []

    def approval(self, approval_id: int, *, timeout=None) -> Reply:
        self.calls.append(approval_id)
        if self.error is not None:
            raise self.error
        return self.reply


def _decided(status="approved", **fields):
    detail = {"status": status, "payload_sha256": DIGEST, "decided_by": "api:ops-bot",
              "decided_at": "2026-10-19T14:16:00+00:00",
              "change": {"name": "sma_cross", "kind": "strategy", "classification": "updated",
                         "params": {"items": [{"key": "params.period", "old": "14", "new": "10"}]},
                         "performance": {"in_sample": [{"pair": "USDJPY", "trades": 120, "pf": 1.25,
                                                        "avg_r": 0.05}]},
                         "summary": "短い申告です"}}
    detail.update(fields)
    return detail


@pytest.mark.parametrize("status,label", [("approved", "承認済み"), ("rejected", "却下"),
                                           ("expired", "失効")])
def test_ac30_the_terminal_edit_keeps_the_summary_adds_the_state_and_removes_the_view(
        harness, status, label):
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    adapter.client = _DecidedClient(Reply(200, _decided(status), None))
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert len(channel.edits) == 1
    message_id, kwargs = channel.edits[0]
    assert message_id == 101 and kwargs["view"] is None
    content = kwargs["content"]
    assert f"状態: {label} (2026-10-19 14:16 +00:00)" in content
    assert "承認 #7 / 戦略 sma\\_cross (更新)" in content and "params.period: 14 → 10" in content
    assert "USDJPY" in content and "短い申告です" in content
    assert "ops-bot" not in content and "api:" not in content
    assert adapter.gate.state.record(7) is None


@pytest.mark.parametrize("client", [
    _DecidedClient(Reply(404, None, "not_found")),
    _DecidedClient(Reply(200, _decided("pending"), None)),
    _DecidedClient(Reply(200, _decided("bogus"), None)),
    _DecidedClient(Reply(200, _decided(["x"]), None)),
])
def test_ac30_without_a_readable_result_the_view_is_still_removed_with_the_fixed_sentence(
        harness, client):
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    adapter.client = client
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert channel.edits == [(101, {"content": "Approval is no longer active.", "view": None,
             "allowed_mentions": _NO_MENTIONS})]
    assert adapter.gate.state.record(7) is None


@pytest.mark.parametrize("reason,fixed", [("base_changed", True), (None, False)])
def test_an_invalidated_request_gets_a_terminal_card_and_only_base_changed_adds_the_sentence(
        harness, reason, fixed):
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    adapter.client = _DecidedClient(Reply(200, _decided("invalidated", reason=reason), None))
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    message_id, kwargs = channel.edits[0]
    assert message_id == 101 and kwargs["view"] is None
    content = kwargs["content"]
    assert content != "Approval is no longer active."
    assert "状態: 無効 (2026-10-19 14:16 +00:00)" in content
    assert ("土台の版が配備中の版と違うため配備しませんでした" in content) is fixed
    assert adapter.gate.state.record(7) is None


CANARIES = ("HOLDOUT_CANARY_PAIR", "31337.5", "RATIONALE_CANARY_ZX81", "canary-host.example.test",
            "/srv/canary/abs/path", "https://canary-url.example.test/x")


def _canary_detail(status="pending"):
    detail = _decided(status)
    detail["change"]["performance"]["holdout"] = [
        {"pair": "HOLDOUT_CANARY_PAIR", "trades": 99, "pf": 31337.5, "avg_r": 1.0}]
    detail["change"]["selection_rationale"] = "RATIONALE_CANARY_ZX81"
    detail["change"]["agent_claims"] = {"selection_rationale": "RATIONALE_CANARY_ZX81"}
    detail["host"] = "canary-host.example.test"
    detail["path"] = "/srv/canary/abs/path"
    detail["url"] = "https://canary-url.example.test/x"
    return detail


class _CanaryClient(_Client):
    def __init__(self, detail) -> None:
        super().__init__()
        self.detail = detail

    def approval(self, approval_id: int, *, timeout=None) -> Reply:
        return Reply(200, self.detail, None)


def _snapshot_text(tmp_path) -> str:
    names = sorted(os.listdir(tmp_path))
    assert "bot.snapshot" in names
    return "\n".join((tmp_path / name).read_text(errors="replace") for name in names
                     if (tmp_path / name).is_file())


def _assert_clean(bodies, tmp_path):
    for body in bodies:
        assert body
        for canary in CANARIES:
            assert canary not in body
    state = _snapshot_text(tmp_path)
    for canary in CANARIES + ("短い申告です", "params.period", '"change"', "claims"):
        assert canary not in state


def _path_first_post(adapter, channel):
    channel.history_items = []
    adapter.client = _CanaryClient(_canary_detail("pending"))
    asyncio.run(adapter._post_pending(7))
    return [s["content"] for s in channel.sent], [s["allowed_mentions"] for s in channel.sent]


def _path_repost(adapter, channel):
    adapter.client = _CanaryClient(_canary_detail("pending"))
    channel.edit_outcomes[101] = ["gone"]
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    return ([s["content"] for s in channel.sent], [s["allowed_mentions"] for s in channel.sent])


def _path_terminal_edit(adapter, channel):
    adapter.client = _CanaryClient(_canary_detail("approved"))
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    return ([k["content"] for _, k in channel.edits],
            [k["allowed_mentions"] for _, k in channel.edits if "allowed_mentions" in k])


_PATHS = {
    "first_post": (_path_first_post, None),
    "repost": (_path_repost, _record(display_generation=2, edit_pending=True)),
    "terminal_edit": (_path_terminal_edit, _record(state="done", edit_pending=True)),
}


@pytest.mark.parametrize("path", sorted(_PATHS))
def test_every_post_and_edit_route_sends_no_mentions_and_no_unlisted_values(harness, tmp_path, path):
    run, record = _PATHS[path]
    adapter, channel, _ = harness(_record() if record is None else record)
    if record is None:
        adapter.gate.state = BotState.empty()
    adapter.settings = BotSettings(guild_id=GUILD, channel_id=CHANNEL, mention_role_id=ROLE,
                                   mention_user_ids=(USER,))
    # 入力側に canary があること (画面に出ないのは入力が無いからではない)
    source = repr(_canary_detail())
    for canary in CANARIES:
        assert canary in source
    bodies, mentions = run(adapter, channel)
    assert len(bodies) == 1 and len(mentions) == 1
    assert all(m.to_dict() == {"parse": []} for m in mentions)
    _assert_clean(bodies, tmp_path)


def test_a_non_200_reply_never_contributes_its_data_to_a_post_or_a_terminal_edit(harness):
    adapter_post = adapter_module._post_effect(
        _record(), Reply(503, _decided("pending"), "unavailable"))
    assert adapter_post.content == "承認 #7\n詳細を取得できません"
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    adapter.client = _DecidedClient(Reply(404, _decided("approved"), "not_found"))
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert channel.edits == [(101, {"content": "Approval is no longer active.", "view": None,
             "allowed_mentions": _NO_MENTIONS})]
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    adapter.client = _DecidedClient(Reply(503, _decided("approved"), "unavailable"))
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert channel.edits == []


class _SequenceClient(_DecidedClient):
    """approval の応答を順に返す (最後の値を繰り返す)。"""

    def __init__(self, replies) -> None:
        super().__init__()
        self.replies = list(replies)

    def approval(self, approval_id: int, *, timeout=None) -> Reply:
        self.calls.append(approval_id)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.parametrize("first", [Reply(429, None, "rate_limited"), Reply(503, None, "unavailable"),
                                   OSError("daemon down")])
def test_a_transient_failure_reading_the_result_retries_instead_of_settling_on_the_fixed_sentence(
        harness, first):
    adapter, channel, clock = harness(_record(state="done", edit_pending=True))
    adapter.client = _SequenceClient([first, Reply(200, _decided("approved"), None)])

    async def go():
        await adapter._update_display(adapter.gate.state.record(7))
        assert channel.edits == []
        assert adapter.gate.state.record(7) is not None
        clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
        await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.edits) == 1
    content = channel.edits[0][1]["content"]
    assert "状態: 承認済み" in content and "params.period: 14 → 10" in content
    assert adapter.gate.state.record(7) is None


def test_ac30_a_persistent_503_still_removes_the_view_with_the_fixed_sentence_after_the_limit(
        harness):
    adapter, channel, clock = harness(_record(state="done", edit_pending=True))
    adapter.client = _SequenceClient([Reply(503, None, "unavailable")])

    async def go():
        for _ in range(adapter_module.EDIT_RETRY_LIMIT):
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            await adapter._update_display(adapter.gate.state.record(7))
            if channel.edits:
                break

    asyncio.run(go())
    assert len(channel.edits) == 1
    assert channel.edits[0][1]["content"] == "Approval is no longer active."
    assert channel.edits[0][1]["view"] is None
    assert adapter.gate.state.record(7) is None
    assert adapter._edit_retry == {}


def test_ac30_an_exception_from_the_result_read_still_removes_the_view_after_the_limit(harness):
    adapter, channel, clock = harness(_record(state="done", edit_pending=True))
    adapter.client = _SequenceClient([OSError("daemon down")])

    async def go():
        for _ in range(adapter_module.EDIT_RETRY_LIMIT + 2):
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            record = adapter.gate.state.record(7)
            if record is not None:
                await adapter._update_display(record)

    asyncio.run(go())
    assert [kw["view"] for _, kw in channel.edits] == [None]
    assert adapter.gate.state.record(7) is None


def test_the_fixed_sentence_edit_is_retried_until_it_succeeds_and_only_then_the_record_goes(harness):
    adapter, channel, clock = harness(_record(state="done", edit_pending=True))
    adapter.client = _SequenceClient([Reply(503, None, "unavailable")])
    channel.edit_outcomes[101] = ["fail", "fail"]

    async def go():
        for _ in range(adapter_module.EDIT_RETRY_LIMIT + 2):
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            record = adapter.gate.state.record(7)
            if record is None:
                break
            await adapter._update_display(record)
            if len(channel.edits) < 3:
                assert adapter.gate.state.record(7) is not None

    asyncio.run(go())
    assert len(channel.edits) == 3
    assert {kw["content"] for _, kw in channel.edits} == {"Approval is no longer active."}
    assert all(kw["view"] is None for _, kw in channel.edits)
    assert adapter.gate.state.record(7) is None


def test_a_fixed_sentence_edit_that_keeps_failing_is_abandoned_at_the_retry_limit(harness):
    adapter, channel, clock = harness(_record(state="done", edit_pending=True))
    adapter.client = _SequenceClient([Reply(503, None, "unavailable")])
    channel.edit_outcomes[101] = ["fail"] * 100

    async def go():
        for _ in range(adapter_module.EDIT_RETRY_LIMIT * 2 + 3):
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            record = adapter.gate.state.record(7)
            if record is None:
                break
            await adapter._update_display(record)

    asyncio.run(go())
    assert len(channel.edits) == adapter_module.EDIT_RETRY_LIMIT
    assert adapter.gate.state.record(7) is None
    assert adapter._edit_retry == {}


def test_a_non_str_state_in_the_result_still_removes_the_view_with_the_fixed_sentence(harness):
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    adapter.client = _DecidedClient(Reply(200, _decided(["x"]), None))
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert channel.edits == [(101, {"content": "Approval is no longer active.", "view": None,
             "allowed_mentions": _NO_MENTIONS})]


def test_a_renderer_failure_does_not_stop_the_view_from_being_removed(harness, monkeypatch):
    adapter, channel, _ = harness(_record(state="done", edit_pending=True))
    adapter.client = _DecidedClient(Reply(200, _decided("approved"), None))

    def boom(*args):
        raise TypeError("unhashable")
    monkeypatch.setattr(adapter_module, "render_terminal", boom)
    asyncio.run(adapter._update_display(adapter.gate.state.record(7)))
    assert channel.edits[0][1]["view"] is None
    assert channel.edits[0][1]["content"] == "Approval is no longer active."


def test_failing_terminal_edits_reuse_the_text_read_once(harness):
    adapter, channel, clock = harness(_record(state="done", edit_pending=True))
    client = _DecidedClient(Reply(200, _decided("approved"), None))
    adapter.client = client
    channel.edit_outcomes[101] = ["fail", "fail"]

    async def go():
        for _ in range(3):
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.edits) == 3 and client.calls == [7]
    assert len({kwargs["content"] for _, kwargs in channel.edits}) == 1
    assert adapter.gate.state.record(7) is None


def test_a_pending_post_deleted_before_a_restart_is_reposted_with_summary_performance_and_deadline(
        harness):
    adapter, channel, _ = harness(_record())
    detail = _decided("pending", expires_at="2026-10-26T00:00:00+00:00")
    adapter.client = _DecidedClient(Reply(200, detail, None))
    asyncio.run(adapter.reconcile_startup())
    content = channel.sent[0]["content"]
    assert "params.period: 14 → 10" in content and "USDJPY" in content
    assert "短い申告です" in content and "期限: 2026-10-26 00:00 +00:00" in content


def test_the_repost_summary_comes_from_the_fetched_detail_not_from_the_record(harness, monkeypatch):
    adapter, channel, _ = harness(_record())
    adapter.client = _DecidedClient(Reply(200, _decided("pending",
                                    expires_at="2026-10-26T00:00:00+00:00"), None))
    original = adapter_module._post_effect
    monkeypatch.setattr(adapter_module, "_post_effect",
                        lambda record, detail=None: original(record, None))
    asyncio.run(adapter.reconcile_startup())
    content = channel.sent[0]["content"]
    assert "params.period: 14 → 10" not in content and "期限: 2026-10-26" not in content


class _Changed(_Client):
    """出した後に内容が変わった daemon。"""

    def __init__(self, *, fail_reads: int = 0, findings=()) -> None:
        super().__init__()
        self.fail_reads = fail_reads
        self.findings = list(findings)

    def approval(self, approval_id: int, *, timeout=None) -> Reply:
        if self.fail_reads:
            self.fail_reads -= 1
            return Reply(503, None, None)
        return Reply(200, {
            "status": "pending", **READABLE, "payload_sha256": "b" * 64,
            **READABLE,
            "rejudge_findings": [{"name": n, "kind": "duplicate"} for n in self.findings],
            "warnings": [{"code": "rejudge_finding", "text": f"警告: {n} " + "x" * 450}
                         for n in self.findings]}, None)

    def approvals(self, *, limit: int) -> Reply:
        return Reply(200, {"approvals": [{"id": 7, "payload_sha256": "b" * 64}]}, None)


def _labels(view):
    return [item.label for item in view.children]


@pytest.mark.parametrize("findings,labels", [((), ["Approve", "Reject", "Retry"]),
                                             (("twin",), ["Reject"])])
def test_a_changed_approval_is_rewritten_with_its_body_hash_and_buttons_at_once(
        harness, findings, labels):
    adapter, channel, _ = harness(_record())
    adapter.client = adapter.gate.client = _Changed(findings=findings)
    asyncio.run(adapter.sync_pending())
    ((message_id, kwargs),) = channel.edits
    assert message_id == 101 and "cand" in kwargs["content"]
    assert kwargs["embed"].footer.text == footer(7, "b" * 64, 2)
    assert _labels(kwargs["view"]) == labels
    record = adapter.gate.state.record(7)
    assert (record.payload_sha256, record.display_generation) == ("b" * 64, 2)
    assert not record.content_pending and not record.edit_pending
    assert record.approve_blocked is bool(findings)
    asyncio.run(adapter.sync_pending())
    assert len(channel.edits) == 1 and channel.sent == []


def test_a_rewrite_that_failed_is_retried_with_the_body(harness):
    adapter, channel, clock = harness(_record())
    adapter.client = adapter.gate.client = _Changed()
    channel.edit_outcomes[101] = ["fail"]
    asyncio.run(adapter.sync_pending())
    record = adapter.gate.state.record(7)
    assert record.content_pending and record.edit_pending
    clock[0] += 3600
    asyncio.run(adapter._sync_views())
    assert len(channel.edits) == 2 and "content" in channel.edits[1][1]
    assert not adapter.gate.state.record(7).content_pending


def test_a_deleted_post_of_a_changed_approval_is_reposted_with_the_new_content(harness):
    adapter, channel, _ = harness(_record())
    adapter.client = adapter.gate.client = _Changed()
    channel.edit_outcomes[101] = ["gone"]
    asyncio.run(adapter.sync_pending())
    (sent,) = channel.sent
    record = adapter.gate.state.record(7)
    assert sent["embed"].footer.text == footer(7, "b" * 64, record.display_generation)
    assert "cand" in sent["content"]
    assert record.message_id == 901 and not record.content_pending


def test_a_new_card_of_an_approval_with_hidden_findings_has_no_approve_button(harness):
    adapter, channel, _ = harness(_record(approval_id=8, message_id=102))
    adapter.client = adapter.gate.client = _Changed(findings=("twin",))
    asyncio.run(adapter._post_pending(7))
    (sent,) = channel.sent
    assert _labels(sent["view"]) == ["Reject"]
    assert adapter.gate.state.record(7).approve_blocked


def test_a_confirmation_is_withdrawn_when_the_findings_do_not_fit(harness):
    adapter, _, _ = harness(_record(payload_sha256="b" * 64))
    adapter.client = adapter.gate.client = _Changed(findings=("twin",))
    released = []
    adapter.gate.release_claim = released.append
    result = adapter._with_base_warning(
        SimpleNamespace(custom_id=encode_custom_id("approve", 7)),
        GateResult("Confirm this decision.", confirm_view=object()))
    assert result.confirm_view is None and released == [7]
    assert "afx ctl" in result.text
    kept = adapter._with_base_warning(
        SimpleNamespace(custom_id=encode_custom_id("reject", 7)),
        GateResult("Confirm this decision.", confirm_view=object()))
    assert kept.confirm_view is not None


def test_a_body_that_cannot_be_rewritten_is_retried_until_it_succeeds(harness):
    adapter, channel, clock = harness(_record())
    adapter.client = adapter.gate.client = _Changed()
    channel.edit_outcomes[101] = ["fail"] * (adapter_module.EDIT_RETRY_LIMIT + 4)

    async def go():
        await adapter.sync_pending()
        for _ in range(adapter_module.EDIT_RETRY_LIMIT + 4):
            clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS + 1
            await adapter._sync_views()

    asyncio.run(go())
    assert len(channel.edits) == adapter_module.EDIT_RETRY_LIMIT + 5
    record = adapter.gate.state.record(7)
    assert not record.content_pending and not record.edit_pending
    assert "content" in channel.edits[-1][1]


def test_the_wait_between_body_retries_stays_bounded_after_many_failures(harness):
    adapter, channel, clock = harness(_record(content_pending=True, edit_pending=True))
    adapter.client = adapter.gate.client = _Changed()
    adapter.gate.state = adapter.gate.state.replace_record(
        replace(adapter.gate.state.record(7), payload_sha256="b" * 64))
    channel.edit_outcomes[101] = ["fail", "fail"]
    adapter._edit_retry[7] = ((1, "fresh"), 5000, 0.0)

    async def go():
        await adapter._update_display(adapter.gate.state.record(7))
        clock[0] += adapter_module.EDIT_BACKOFF_MAX_SECONDS - 1
        await adapter._update_display(adapter.gate.state.record(7))
        assert len(channel.edits) == 1
        clock[0] += 2
        await adapter._update_display(adapter.gate.state.record(7))

    asyncio.run(go())
    assert len(channel.edits) == 2


def _delivered(message_id, digest, generation):
    return SimpleNamespace(
        id=message_id,
        embeds=[SimpleNamespace(footer=SimpleNamespace(text=footer(7, digest, generation)))],
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=_Discord.user.id))


def test_a_repost_whose_reply_was_lost_is_reused_when_the_approval_changes(harness):
    adapter, channel, clock = harness(_record())
    channel.edit_outcomes[101] = ["gone"]
    channel.send_fails = True
    asyncio.run(adapter._update_display(replace(adapter.gate.state.record(7), edit_pending=True)))
    assert adapter.gate.state.record(7).repost_generation == 2
    channel.send_fails = False
    channel.history_items = [_delivered(901, DIGEST, 2)]
    adapter.client = adapter.gate.client = _Changed()
    clock[0] += 3600
    asyncio.run(adapter.sync_pending())
    assert channel.sent == []
    record = adapter.gate.state.record(7)
    assert (record.message_id, record.payload_sha256, record.repost_generation) == (
        901, "b" * 64, None)
    assert not record.content_pending
    message_id, kwargs = channel.edits[-1]
    assert message_id == 901
    assert kwargs["embed"].footer.text == footer(7, "b" * 64, record.display_generation)
    assert adapter.gate._read_state().record(7) == record


def test_a_repost_that_never_arrived_is_sent_once_with_the_new_content(harness):
    adapter, channel, clock = harness(_record(repost_generation=2))
    channel.edit_outcomes[101] = ["gone"]
    adapter.client = adapter.gate.client = _Changed()
    asyncio.run(adapter.sync_pending())
    clock[0] += 3600
    asyncio.run(adapter._sync_views())
    (sent,) = channel.sent
    record = adapter.gate.state.record(7)
    assert record.message_id == 901 and record.repost_generation is None
    assert sent["embed"].footer.text == footer(7, "b" * 64, record.display_generation)


def test_a_reused_post_takes_clicks_even_if_the_listed_change_is_gone(harness):
    class Listed(_Client):
        def approvals(self, *, limit):
            return Reply(200, {"approvals": [{"id": 7, "payload_sha256": "b" * 64}]}, None)

    adapter, channel, _ = harness(_record(repost_generation=2))
    adapter.client = adapter.gate.client = Listed()
    channel.history_items = [_delivered(901, DIGEST, 2)]

    async def go():
        await adapter.sync_pending()
        await adapter._sync_views()

    asyncio.run(go())
    assert 901 in adapter._routes and channel.sent == []


# ------------------------------------------------------------------ 1 枚のカードが周回を占有しない

NEW_DIGEST = "b" * 64


class _Many(_Changed):
    """内容が変わった承認が何件か並ぶ daemon。"""

    def __init__(self, ids=(7,)) -> None:
        super().__init__()
        self.ids = ids
        self.calls: list[tuple[int, float | None]] = []

    def approval(self, approval_id, *, timeout=None):
        self.calls.append((approval_id, timeout))
        return super().approval(approval_id)

    def approvals(self, *, limit):
        return Reply(200, {"approvals": [{"id": i, "payload_sha256": NEW_DIGEST}
                                         for i in self.ids]}, None)


def _within(coroutine):
    """周回が止まる実装で test が固まらないようにする。"""
    async def go():
        return await asyncio.wait_for(coroutine, 3)
    return asyncio.run(go())


def _pending_body(harness, *extra):
    adapter, channel, clock = harness(
        _record(payload_sha256=NEW_DIGEST, content_pending=True, edit_pending=True), others=extra)
    adapter._response_deadline = 0.05
    return adapter, channel, clock


def test_a_body_rewrite_waits_until_the_time_the_daemon_asked_for(harness):
    adapter, channel, clock = _pending_body(harness)

    class Throttled(_Many):
        def approval(self, approval_id, *, timeout=None):
            self.calls.append((approval_id, timeout))
            return Reply(429, None, "rate", 300)

    adapter.client = adapter.gate.client = Throttled()
    adapter._edit_retry[7] = ((1, "fresh"), 8, 0.0)

    async def go():
        await adapter._sync_views()
        for _ in range(4):
            clock[0] += 61
            await adapter._sync_views()

    _within(go())
    assert len(adapter.client.calls) == 1 and adapter._edit_retry[7][1] == 9
    clock[0] += 61
    _within(adapter._sync_views())
    assert len(adapter.client.calls) == 2


def test_an_edit_that_never_returns_leaves_the_card_for_later_and_moves_on(harness, monkeypatch):
    other = _record(approval_id=8, message_id=102, payload_sha256=NEW_DIGEST,
                    content_pending=True, edit_pending=True)
    adapter, channel, clock = _pending_body(harness, other)
    adapter.client = adapter.gate.client = _Many(ids=(7, 8))
    original = _Partial.edit

    async def edit(partial, **kwargs):
        if partial._id == 101:
            await asyncio.Event().wait()
        await original(partial, **kwargs)

    monkeypatch.setattr(_Partial, "edit", edit)
    _within(adapter._sync_views())
    assert adapter.gate.state.record(7).content_pending
    assert not adapter.gate.state.record(8).content_pending
    assert adapter.client.calls[0] == (7, 0.05)
    monkeypatch.setattr(_Partial, "edit", original)
    clock[0] += 3600
    _within(adapter._sync_views())
    assert not adapter.gate.state.record(7).content_pending


def test_the_time_limit_of_a_rewrite_covers_the_read_of_the_detail(harness):
    adapter, channel, _ = _pending_body(harness)

    class Slow(_Many):
        def approval(self, approval_id, *, timeout=None):
            time.sleep(0.1)
            return super().approval(approval_id, timeout=timeout)

    adapter.client = adapter.gate.client = Slow()
    _within(adapter._sync_views())
    assert channel.edits == [] and adapter.gate.state.record(7).content_pending
    assert adapter._edit_retry[7][1] == 1


def test_a_send_that_never_returns_does_not_hold_a_repost(harness):
    adapter, channel, _ = harness(_record())
    adapter._response_deadline = 0.05

    async def send(content=None, **kwargs):
        await asyncio.Event().wait()

    channel.send = send
    assert _within(adapter._repost(adapter.gate.state.record(7))) is False
    record = adapter.gate.state.record(7)
    assert record.message_id == 101 and record.repost_generation == 2 and record.edit_pending


# ------------------------------------------------------------------ 出し直しの回収

def _scripted_history(channel, mode):
    calls = []

    async def history(limit=None):
        calls.append(limit)
        if mode[0] == "fail":
            raise OSError("down")
        if mode[0] == "hang":
            await asyncio.Event().wait()
        for item in channel.history_items[:limit]:
            yield item

    channel.history = history
    return calls


@pytest.mark.parametrize("state", ["fail", "hang"])
def test_an_unreadable_history_does_not_stop_the_other_cards(harness, state):
    lost = _record(repost_generation=2, edit_pending=True)
    other = _record(approval_id=8, message_id=102)
    adapter, channel, clock = harness(lost, others=(other,))
    adapter._response_deadline = 0.05
    adapter.client = adapter.gate.client = _Many(ids=(7, 8, 9))
    channel.edit_outcomes[101] = ["gone"] * 100
    mode = [state]
    calls = _scripted_history(channel, mode)

    async def cycle():
        await adapter.sync_pending()
        await adapter._sync_views()

    _within(cycle())
    record = adapter.gate.state.record(7)
    assert (record.payload_sha256, record.display_generation, record.repost_generation,
            record.message_id) == (DIGEST, 1, 2, 101)
    assert adapter.gate.state.record(8).payload_sha256 == NEW_DIGEST
    # 新しいカードは、同じ投稿が無いと分かるまで出さない (出し直しの回収と別に読む)
    assert adapter.gate.state.record(9) is None and channel.sent == []
    assert len(calls) == 2
    # 間隔を空けずには読み直さず、間隔は広げる
    _within(cycle())
    assert len(calls) == 2
    clock[0] += 3
    _within(cycle())
    assert len(calls) == 4
    clock[0] += 3
    _within(cycle())
    assert len(calls) == 4
    mode[0] = "ok"
    channel.history_items = [_delivered(950, DIGEST, 2)]
    clock[0] += 3600
    _within(cycle())
    record = adapter.gate.state.record(7)
    assert (record.message_id, record.payload_sha256, record.repost_generation) == (
        950, NEW_DIGEST, None)
    assert adapter.gate.state.record(9) is not None and len(channel.sent) == 1


def test_a_history_refusal_during_a_recovery_is_permanent(harness):
    adapter, channel, _ = harness(_record(repost_generation=2))

    async def history(limit=None):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"),
                                {"code": 50013, "message": "Missing Permissions"})
        yield

    channel.history = history
    with pytest.raises(BotFailure) as info:
        _within(adapter._repost(adapter.gate.state.record(7)))
    assert info.value.reason == "discord_rejected" and channel.sent == []


def test_an_unresolved_repost_keeps_being_retried_past_the_edit_limit(harness):
    adapter, channel, clock = harness(_record(repost_generation=2))
    adapter.client = adapter.gate.client = _Client()
    channel.edit_outcomes[101] = ["gone"] * 100
    mode = ["fail"]
    calls = _scripted_history(channel, mode)

    async def go():
        # 起動時の出し直しが回収できなくても、表示の更新で続ける
        assert await adapter._repost(adapter.gate.state.record(7)) is False
        for _ in range(adapter_module.EDIT_RETRY_LIMIT + 3):
            clock[0] += 61
            await adapter._sync_views()

    _within(go())
    assert len(calls) == adapter_module.EDIT_RETRY_LIMIT + 4 and channel.sent == []
    mode[0] = "ok"
    channel.history_items = [_delivered(901, DIGEST, 2)]
    clock[0] += 61
    _within(adapter._sync_views())
    assert adapter.gate.state.record(7).message_id == 901 and channel.sent == []


def test_the_search_and_the_hash_change_share_one_hold_of_the_display_lock(harness):
    adapter, channel, _ = harness(_record(repost_generation=2))
    adapter.client = adapter.gate.client = _Many()
    channel.history_items = [_delivered(901, DIGEST, 2)]
    takes = []

    class Counting(asyncio.Lock):
        async def acquire(self):
            takes.append(1)
            return await super().acquire()

    lock = adapter._display_locks[7] = Counting()
    held = []
    original = adapter._renew_record

    def renew_record(approval_id, detail):
        held.append((lock.locked(), len(takes)))
        return original(approval_id, detail)

    adapter._renew_record = renew_record
    _within(adapter.sync_pending())
    assert held == [(True, 1)]
    # 表示の更新は lock を放してから取り直す
    assert len(takes) == 2
    assert adapter.gate.state.record(7).payload_sha256 == NEW_DIGEST


def test_a_recovered_post_of_a_card_with_an_old_body_stays_unwritten(harness):
    adapter, channel, _ = harness(_record(payload_sha256=NEW_DIGEST, repost_generation=2,
                                          content_pending=True, edit_pending=True))
    adapter.client = adapter.gate.client = _Many()
    channel.history_items = [_delivered(901, NEW_DIGEST, 2)]
    assert _within(adapter._repost(adapter.gate.state.record(7))) is True
    record = adapter.gate.state.record(7)
    assert record.message_id == 901 and record.repost_generation is None
    assert record.content_pending and record.edit_pending
    _within(adapter._sync_views())
    assert not adapter.gate.state.record(7).content_pending
    message_id, kwargs = channel.edits[-1]
    assert message_id == 901 and "content" in kwargs


OTHER_DIGEST = "b" * 64


def _shown(digest, generation=1, embeds=None):
    text = footer(7, digest, generation)
    return SimpleNamespace(id=101, embeds=[SimpleNamespace(footer=SimpleNamespace(text=text))]
                           if embeds is None else embeds)


@pytest.mark.parametrize("message", [_shown(OTHER_DIGEST), _shown(DIGEST, embeds=[])],
                         ids=["another content", "no footer"])
def test_a_card_that_does_not_show_the_current_content_takes_no_decision_and_is_rewritten(
        harness, message):
    adapter, channel, _ = harness(_record())
    generations: list[int | None] = []

    async def on_component(interaction, *, message_id, generation) -> None:
        generations.append(generation)
    adapter.on_component = on_component

    async def go():
        view = adapter._register(adapter.gate.state.record(7))
        await view.children[0].callback(SimpleNamespace(message=message))

    asyncio.run(go())
    assert generations == [None]
    [(message_id, edit)] = channel.edits
    assert message_id == 101 and edit["embed"].footer.text == footer(7, DIGEST, 1)
    record = adapter.gate.state.record(7)
    assert (record.content_pending, record.edit_pending) == (False, False)


def test_a_card_of_the_same_content_from_an_older_generation_can_be_used(harness):
    adapter, channel, _ = harness(_record(display_generation=3))
    generations: list[int | None] = []

    async def on_component(interaction, *, message_id, generation) -> None:
        generations.append(generation)
    adapter.on_component = on_component

    async def go():
        view = adapter._register(adapter.gate.state.record(7))
        await view.children[0].callback(SimpleNamespace(message=_shown(DIGEST, 1)))

    asyncio.run(go())
    assert generations == [3] and channel.edits == []


@pytest.mark.parametrize("state", ["claimed", "in_flight", "done"])
def test_an_outdated_card_does_not_disturb_a_decision_under_way(harness, state):
    changes = {} if state == "done" else dict(actor="discord:12345678901234569",
                                              action="approve", nonce="n", expiry=5000)
    adapter, _, _ = harness(_record(state=state, **changes))
    before = adapter.gate.state.record(7)
    assert adapter.gate.require_rewrite(7) is False
    assert adapter.gate.state.record(7) == before


def test_a_late_arrival_of_an_abandoned_repost_cannot_decide(harness):
    """期限で打ち切った 1 回目が送り直しの後に届いても、record が指さないカードは操作できない。"""
    adapter, channel, _ = harness(_record(repost_generation=2))
    adapter.gate.allowlist_user_ids = (12345678901234569,)
    late_views: list[object] = []
    real_send = channel.send

    async def send(content=None, **kwargs):
        if not late_views:
            late_views.append(kwargs["view"])
            await asyncio.sleep(3600)
        return await real_send(content, **kwargs)
    channel.send = send
    adapter._response_deadline = 0.01
    replies: list[str] = []

    async def respond(interaction, result) -> None:
        replies.append(result.text)
    adapter._respond = respond

    async def defer(**_kwargs) -> None:
        return None

    async def go():
        assert await adapter._repost(adapter.gate.state.record(7)) is False
        adapter._response_deadline = 5.0
        assert await adapter._repost(adapter.gate.state.record(7)) is True
        button = late_views[0].children[0]
        late = _shown(DIGEST, 2)
        late.id = 777
        click = SimpleNamespace(message=late, data={"custom_id": button.custom_id},
                                user=SimpleNamespace(id=12345678901234569), guild_id=GUILD,
                                channel_id=CHANNEL, response=SimpleNamespace(defer=defer))
        await button.callback(click)
        current = _shown(DIGEST, 2)
        current.id = 901
        click.message = current
        await adapter._routes[901].view.children[0].callback(click)

    asyncio.run(go())
    assert replies == ["This confirmation is no longer valid.", "Confirm this decision."]
    record = adapter.gate.state.record(7)
    assert (record.message_id, record.state) == (901, "claimed")
