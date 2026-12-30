"""方針の書き換えの確認画面。"""
import time

import pytest

from agentic_fx.ops import mcp_requests, mcp_server
from agentic_fx.store import supervise_requests
from .test_change_requests import env  # noqa: F401


def view(before, after):
    return {'id': 3, 'kind': 'policy_replace', 'origin': 'supervisor',
            'target': {'policy_id': 3}, 'before': {'chars': len(before)},
            'after': {'chars': len(after)}, 'effects': ['changes_policy_of_every_mission'],
            'warnings': [], 'unreadable': [], 'choices': ['approve', 'reject'],
            'written': [{'label': 'reason', 'text': '利用者が依頼したため方針を直します'},
                        {'label': 'policy_before', 'text': before},
                        {'label': 'policy_text', 'text': after}]}


def material(before, after):
    return mcp_requests._materials(3, view(before, after))[0]


@pytest.mark.parametrize('before,after', [
    ('前' * 20 + '後' * 20, '前' * 20 + '追加' + '後' * 20),
    ('前' * 20 + '削除' + '後' * 20, '前' * 20 + '後' * 20),
    ('古' + '後' * 30, '新' + '後' * 30),
    ('前' * 30 + '古', '前' * 30 + '新'),
    ('前' * 20 + '古' + '中' * 20 + '古' + '後' * 20,
     '前' * 20 + '新' + '中' * 20 + '新' + '後' * 20),
])
def test_excerpt(before, after):
    m = material(before, after)
    assert not m.blockers
    assert any('前の変わる所' in line for line, _ in m.items)
    assert any('後の全文' in line for line, _ in m.items)


def test_full_and_repeated_context():
    assert any('前の全文' in line for line, _ in material('古い', '新しい').items)
    before = '前' * 20 + '古' + '後' * 20 + '前' * 20 + '新' + '後' * 20
    after = before.replace('古', '新')
    assert any('前の全文' in line for line, _ in material(before, after).items)


def test_excerpt_content_and_combining_boundary():
    before = '前' * 20 + '古' + '後' * 20
    assert mcp_requests._policy_excerpt(before, before.replace('古', '新')) == (
        '前の変わる所', '前' * 10 + '古' + '後' * 10)
    before = '前' * 10 + 'か\u3099' + '後' * 9 + '古' + '末' * 20
    _, excerpt = mcp_requests._policy_excerpt(before, before.replace('古', '新'))
    assert not excerpt.startswith('\u3099')


def test_overlapping_matches_and_distinct_positions():
    assert mcp_requests._policy_excerpt('あ' * 30 + '古' + 'あ' * 30,
                                        'あ' * 61)[0] == '前の全文'
    before = '前' * 20 + '古' + '後' * 20 + '前' * 20 + '古' + '後' * 20
    first = before.replace('古', '新', 1)
    last = before[:41] + before[41:].replace('古', '新', 1)
    assert mcp_requests.build_question(3, view(before, first), wide=False).screens != (
        mcp_requests.build_question(3, view(before, last), wide=False).screens)


@pytest.mark.parametrize('before,after', [('前\u0336文', '後文'), ('前文', '後\u0336文')])
def test_hidden_characters_in_both_full_texts(before, after):
    assert mcp_requests.UNSHOWABLE_TEXT in material(before, after).blockers


def test_redaction_outside_excerpt_blocks():
    before = 'https://example.com/path ' + '前' * 40 + '古' + '後' * 40
    assert mcp_requests.REDACTED_TEXT in material(before, before.replace('古', '新')).blockers


def test_real_material_and_warning(env):
    env.conn.execute("INSERT INTO ops_policies(request_id,directive,created_at) VALUES (?,?,?)",
                     ('seed', '元の取引方針を守る', '2026-10-01'))
    env.conn.commit()
    made = env.create({'kind': 'policy_replace', 'policy_id': 1,
                       'text': '新しい取引方針を守る', 'reason': '利用者の依頼'})
    detail = env.view(made['request']['id'])
    detail['warnings'].append('policies_not_delivered=2')
    m, _ = mcp_requests._materials(detail['id'], detail)
    assert not m.blockers
    lines = [line for line, _ in m.items]
    assert any('方針が長く、2 件が全部は渡らなくなります' in line for line in lines)
    assert next(i for i, line in enumerate(lines) if '前の全文' in line) < next(
        i for i, line in enumerate(lines) if '後の全文' in line) < next(
        i for i, line in enumerate(lines) if '理由' in line)


@pytest.mark.parametrize('before,after', [('0.5', '0。5'), ('旧 0.5', '新 0。5')])
def test_similar_characters_block(before, after):
    assert '画面では同じに見える字の違いがあります' in material(before, after).blockers


def test_long_similar_characters_fast():
    start = time.monotonic()
    m = material('あ' * 1999 + '.' + 'あ' * 2000, 'あ' * 1999 + '。' + 'あ' * 2000)
    assert '画面では同じに見える字の違いがあります' in m.blockers
    assert time.monotonic() - start < 1


def test_unchanged_similar_characters_do_not_block():
    before = '。' * 200 + '古' + '.' * 200
    assert '画面では同じに見える字の違いがあります' not in material(
        before, before.replace('古', '新')).blockers


def test_missing_old_material_and_unknown_kind():
    detail = view('古い方針', '新しい方針')
    detail['written'].pop(1)
    assert mcp_requests.APPROVE_REQUEST not in mcp_requests.build_question(3, detail, wide=False).choices
    detail = view('古い方針', '新しい方針')
    detail['kind'] = 'future_kind'
    assert mcp_requests.APPROVE_REQUEST not in mcp_requests.build_question(3, detail, wide=False).choices


@pytest.mark.parametrize('damage', ['old_shape', 'bad_count', 'bad_text', 'unreadable'])
def test_incomplete_material_is_not_approved(damage):
    detail = view('古い方針', '新しい方針')
    if damage == 'old_shape':
        detail['before'], detail['after'] = {'policies': 1}, {'policies': 0}
    elif damage == 'bad_count':
        detail['before']['chars'] += 1
    elif damage == 'bad_text':
        detail['written'][1]['text'] = None
    else:
        detail['unreadable'] = ['policy_before']
    assert mcp_requests.APPROVE_REQUEST not in mcp_requests.build_question(3, detail, wide=False).choices


def test_kinds_match():
    kinds = {value for name, value in vars(supervise_requests).items()
             if name.startswith('KIND_')}
    assert set(mcp_requests.KIND_WORDS) == kinds
    assert set(mcp_requests.KIND_WORDS) == set(mcp_server._REQUEST_KINDS)
    assert set(mcp_requests.KIND_WORDS) == mcp_requests.ONE_STEP_KINDS | mcp_requests.CHOICE_KINDS
    assert mcp_server._REQUEST_KINDS['policy_replace'] == ('policy_id', 'text')
    assert '短く' in mcp_server._REQUEST_NOT_APPLIED['not_delivered'][1]
    assert '別の方針を消して' in mcp_server._REQUEST_NOT_APPLIED['not_delivered'][1]
    assert 'duplicate_text' in mcp_server._REQUEST_NOT_APPLIED


@pytest.mark.parametrize('length,maximum', [(40, 3), (80, 3), (120, 4), (188, 4)])
def test_screen_counts(env, length, maximum):
    before = '取引は 1 日に 2 回まで、risk は low とする。' * 20
    before = before[:length]
    after = before[:length // 2] + '変更' + before[length // 2 + 2:]
    env.conn.execute("INSERT INTO ops_policies(request_id,directive,created_at) VALUES (?,?,?)",
                     ('seed', before, '2026-10-01'))
    env.conn.commit()
    made = env.create({'kind': 'policy_replace', 'policy_id': 1, 'text': after,
                       'reason': '利用者が依頼したため方針を直します'})
    detail = env.view(made['request']['id'])
    question = mcp_requests.build_question(detail['id'], detail, wide=False, one_step=True)
    assert mcp_requests.APPROVE_REQUEST in question.choices
    assert len(question.screens) <= maximum
