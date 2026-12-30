"""実際に生成した依頼の材料で確認画面の数を固定する。"""
from types import SimpleNamespace

import pytest

from agentic_fx.cli_surface import _display_width
from agentic_fx.ops import change_requests, mcp_confirm, mcp_requests
from .test_change_requests import env  # noqa: F401
from .test_settings_requests import rig  # noqa: F401
from .test_mcp_confirm import strategy  # noqa: F401


def count(view):
    chosen = mcp_requests.build_question(view['id'], view, wide=False)
    # 欄の無い画面にしても、画面は増えず、材料も幅も変わらない
    one_step = mcp_requests.build_question(view['id'], view, wide=False, one_step=True)
    assert len(one_step.screens) == len(chosen.screens)
    assert one_step.empty_material
    assert all(_display_width(screen) <= mcp_confirm.NARROW_COLUMNS for screen in one_step.screens)
    if one_step.empty_final:
        ending = "Accept で承認" if len(one_step.screens) == 1 else f"Accept で r{view['id']} を承認"
        assert one_step.screens[-1].endswith(ending)
        assert one_step.screens[:-1] == chosen.screens[:-1]
    else:
        assert one_step.screens == chosen.screens
    return len(chosen.screens)


@pytest.mark.parametrize('changes,expected', [
    ({'alert.consecutive_gate_reject': 7}, 1),
    ({'runner.trade.model': 'other-model'}, 2),
])
def test_settings_counts(rig, changes, expected):
    view = rig.env.view(rig.make(changes))
    assert count(view) == expected


@pytest.mark.parametrize('kind,expected', [('news', 1), ('policy', 2), ('stop', 2), ('news_add', 2)])
def test_request_counts(env, kind, expected):
    if kind == 'news':
        env.add_source()
        number = env.news()['request']['id']
    elif kind == 'policy':
        number = env.policy()['request']['id']
    elif kind == 'stop':
        env.strategy()
        number = env.stop()['request']['id']
    else:
        request = change_requests.NewRequest(kind='news_source_add', name='example', fetcher='feed',
            url='https://news.example.com/feed', reason='利用者の依頼')
        found = SimpleNamespace(final_host='news.example.com', articles=3, with_body=2,
                                latest=None, headlines=('見出し',))
        number = change_requests.create_news_request(env.conn, request, found, env.wall())
        env.conn.commit()
    assert count(env.view(number)) == expected


def test_plugin_count(strategy):
    question = mcp_confirm.build_question(3, strategy, wide=False)
    assert len(question.screens) == 3
    assert mcp_confirm.APPROVE in question.choices


def test_financial_settings_count(rig):
    line = next(line for line in rig.path.read_text().splitlines() if 'max_positions:' in line)
    rig.path.write_text(rig.path.read_text().replace(line, line.split(':')[0] + ': 1', 1))
    result = rig.result(None)
    assert result['created'] is True
    view = rig.env.view(result['request_id'])
    assert any(row['financial'] for row in view['changes'])
    assert count(view) == 1


def test_a_stored_policy_with_a_hidden_letter_can_still_be_removed(env):
    env.conn.execute("INSERT INTO ops_policies(request_id,directive,created_at) VALUES (?,?,?)",
                     ('seed', '方針\u200b本文', '2026-10-01'))
    env.conn.commit()
    made = env.create({'kind': 'policy_remove', 'policy_id': 1, 'reason': '不要'})
    view = env.view(made['request']['id'])
    assert mcp_requests.APPROVE_REQUEST in mcp_requests.build_question(
        view['id'], view, wide=False).choices


@pytest.mark.parametrize('text,offered', [('方針\u200b本文', True), ('方針\u0336本文', False)])
def test_a_new_policy_is_approved_only_if_the_stored_text_is_shown_whole(env, text, offered):
    """見えない文字は保存の時に除かれる。重ねる記号は保存に残り、画面では消える。"""
    made = env.create({'kind': 'policy_add', 'text': text, 'reason': '依頼'})
    view = env.view(made['request']['id'])
    choices = mcp_requests.build_question(view['id'], view, wide=False).choices
    assert (mcp_requests.APPROVE_REQUEST in choices) is offered
