import re

import pytest

from agentic_fx.cli_surface import _display_width
from agentic_fx.ops import mcp_confirm, mcp_requests, mcp_server
from ._mcp_fake import FakeDaemon, Harness, enroll, reply
from .test_mcp_requests import _policy, _stop
from .test_mcp_confirm import strategy  # noqa: F401


@pytest.mark.parametrize('name,version,expected', [
    ('claude-code', '2.1.358', True), ('claude-code', '2.1.359', False),
    ('claude-code', '2.1.357', False), ('claude-code', None, False),
    ('claude-code', '2.1.358-extra', False), ('claude-code-x', '2.1.358', False),
    ('codex-mcp-client', '2.1.358', False), ('opencode', '2.1.358', False),
    (None, '2.1.358', False), ('claude-code', 358, False),
])
def test_client_version(name, version, expected):
    client = mcp_server._Client()
    client.read({'clientInfo': {'name': name, 'version': version}})
    assert client.one_step is expected


class Channel:
    def __init__(self, answers, one_step=True):
        self.answers = iter(answers)
        self.one_step = one_step
        self.schemas = []

    def ask(self, message, schema, deadline):
        self.schemas.append(schema)
        return next(self.answers)


@pytest.mark.parametrize('bad', [
    ('answer', {'action': 'decline'}), ('answer', {'action': 'cancel'}),
    ('timeout', None), ('cancelled', None), ('eof', None),
    ('answer', {'action': 'accept', 'content': {'x': 1}}),
    ('answer', {'action': 'accept', 'content': []}), ('answer', None),
])
@pytest.mark.parametrize('index', [0, 1])
def test_empty_screen_rejects_bad_answers(bad, index):
    q = mcp_confirm.Question(('first', 'last'), (mcp_requests.APPROVE_REQUEST,), '', True, True)
    answers = [('answer', {'action': 'accept'}), ('answer', {'action': 'accept', 'content': {}})]
    answers[index] = bad
    channel = Channel(answers)
    decision, why = mcp_confirm.ask_screens(q, channel)
    assert decision is None and why
    assert channel.schemas[0] == {'type': 'object', 'properties': {}}


def test_empty_screens_accept():
    q = mcp_confirm.Question(('first', 'last'), (mcp_requests.APPROVE_REQUEST,), '', True, True)
    decision, why = mcp_confirm.ask_screens(q, Channel([('answer', {'action': 'accept'}),
                                                        ('answer', {'action': 'accept', 'content': {}})]))
    assert decision == mcp_requests.APPROVE_REQUEST and why is None


def test_kind_classification_is_exhaustive():
    assert set(mcp_requests.KIND_WORDS) == (mcp_requests.ONE_STEP_KINDS | mcp_requests.CHOICE_KINDS)
    assert not (mcp_requests.ONE_STEP_KINDS & mcp_requests.CHOICE_KINDS)


@pytest.mark.parametrize('detail,empty', [(_policy(), True), (_stop(), False),
    (_policy(origin='weekly'), False), (_policy(origin=None), False),
    (_policy(choices=['reject']), False), (_policy(choices=['approve']), False)])
def test_final_shape(detail, empty):
    q = mcp_requests.build_question(12, detail, wide=False, one_step=True)
    assert q.empty_final is empty
    if empty:
        assert q.screens[-1].endswith('Accept で r12 を承認')


def test_recheck_compares_shape_and_hash():
    class ConfirmChannel(Channel):
        elicits = True
        wide = False
        def interrupted(self):
            return False
    for changed in ({'origin': 'weekly'}, {'digest': 'b' * 64}):
        initial = _policy()
        reads = iter([initial, {**initial, **changed}])
        sent = []
        channel = ConfirmChannel([('answer', {'action': 'accept'})] * 20)
        result = mcp_requests.confirm(12, read=lambda: next(reads),
            decide=lambda *args: sent.append(args), channel=channel)
        assert not result['sent'] and not sent
        assert '変わりました' in result['message']


def test_plugin_final_keeps_choices(strategy):
    q = mcp_confirm.build_question(3, strategy, wide=False, one_step=True)
    assert len(q.screens) > 1 and q.empty_material and not q.empty_final
    answers = [('answer', {'action': 'accept'})] * (len(q.screens) - 1)
    answers.append(('answer', {'action': 'accept', 'content': {'decision': mcp_confirm.APPROVE}}))
    channel = Channel(answers)
    assert mcp_confirm.ask_screens(q, channel)[0] == mcp_confirm.APPROVE
    assert channel.schemas[-1]['properties']['decision']


def test_one_step_width_and_quoted_text():
    q = mcp_requests.build_question(12, _policy(text='Accept で r12 を承認' + 'あ' * 100),
                                    wide=False, one_step=True)
    assert all(_display_width(screen) <= 220 for screen in q.screens)
    assert q.screens[-1].endswith('Accept で r12 を承認')
    # 書いた文の引用を除いて残る案内は、最後の 1 つだけ
    outside = ' '.join(re.sub(r'書いた文\([^)]*\)「[^」]*」', '', screen) for screen in q.screens)
    assert outside.count('Accept') == 1


def test_server_one_step_end_to_end(tmp_path, monkeypatch):
    root = tmp_path / 'root'
    enroll(root)
    daemon = FakeDaemon(_policy()).install(monkeypatch)
    session = Harness(root)
    try:
        session.send({'jsonrpc': '2.0', 'id': 'init', 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'clientInfo': {'name': 'claude-code', 'version': '2.1.358'},
            'capabilities': {'elicitation': {}}}})
        assert session.recv()['id'] == 'init'
        session.call('r12')
        while True:
            question = session.recv()
            if question.get('method') != 'elicitation/create':
                break
            assert question['params']['requestedSchema'] == {'type': 'object', 'properties': {}}
            session.send(reply(question))
        assert question['id'] == 7
        assert len(daemon.posts) == 1
    finally:
        session.close()


@pytest.mark.parametrize('origin', [[], {}, 7])
def test_unreadable_origin_keeps_choices(origin):
    q = mcp_requests.build_question(12, _policy(origin=origin), wide=False, one_step=True)
    assert not q.empty_final
