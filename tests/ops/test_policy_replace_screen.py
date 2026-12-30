"""方針の書き換えの確認画面。"""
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


def test_excerpt_content():
    before = '前' * 20 + '古' + '後' * 20
    assert mcp_requests._policy_excerpt(before, before.replace('古', '新')) == (
        '前の変わる所', '前' * 10 + '古' + '後' * 10)


def test_overlapping_matches_and_distinct_positions():
    # 後の抜粋「いろ…いろ」が、1 周期ずれて重なる所にもう 1 度だけ出る
    after = '先' * 12 + 'いろ' * 12 + '末' * 12
    before = after[:22] + '古' + after[24:]
    start, end = mcp_requests._changed(before, after)
    sample = after[start - 10:len(after) - end + 10]
    assert after.count(sample) == 1 and after.find(sample, after.find(sample) + 1) >= 0
    assert mcp_requests._policy_excerpt(before, after)[0] == '前の全文'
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
    assert any('方針が長く、2 件が全部は渡りません' in line for line in lines)
    assert next(i for i, line in enumerate(lines) if '前の全文' in line) < next(
        i for i, line in enumerate(lines) if '後の全文' in line) < next(
        i for i, line in enumerate(lines) if '理由' in line)


def shown(before, after):
    return [line for line, _ in material(before, after).items if '書いた文(' in line]


@pytest.mark.parametrize('old,new', [
    ('0.5', '0。5'), ('…', '...'), ('⑩', '10'), ('ｶﾞ', 'ガ'), ('㌫', 'パーセント'), ('℃', '°C'),
    ('㈱', '(株)'), ('１．５', '1.5'), ('，', ',')])
@pytest.mark.parametrize('beside', [('', ''), ('旧', '新')])
def test_characters_are_shown_as_they_are(old, new, beside):
    before, after = f'控える{beside[0]}{old}迷えば', f'控える{beside[1]}{new}迷えば'
    m = material(before, after)
    assert not m.blockers
    lines = shown(before, after)
    assert any(old in line and '前の' in line for line in lines), lines
    assert any(new in line and '後の全文' in line for line in lines), lines


@pytest.mark.parametrize('old,new', [
    ('*', '＊'), ('「', '『'), ('/', '／'), ('☀', '☀\ufe0f'), ('か\u3099', 'が')])
def test_differences_that_cannot_be_seen_block(old, new):
    assert mcp_requests.LOOKS_SAME in material(f'控える{old}迷えば', f'控える{new}迷えば').blockers
    if new != 'が':
        assert mcp_requests.LOOKS_SAME in material(
            f'旧い{old}迷えば', f'新しい{new}迷えば').blockers


@pytest.mark.parametrize('kept', ['指標 * 印と＊印は同じ意味とする。', '☀\ufe0f の朝は A/B と A／B を見る。'])
def test_unchanged_look_alikes_between_two_edits_do_not_block(kept):
    assert not material(f'東京時間の{kept}早めに手仕舞う', f'朝の東京の{kept}必ず手仕舞う').blockers


@pytest.mark.parametrize('before,after', [
    ('旧 * と＊', '新 ＊と*'), ('旧 *', '新 * と＊'), ('旧 ☀\ufe0f と ☁', '新 ☀ と ☁\ufe0f')])
def test_swapped_or_added_look_alikes_block(before, after):
    assert mcp_requests.LOOKS_SAME in material(before, after).blockers


def test_text_cannot_leave_its_quotation():
    m = material('古い方針', '新しい｣︿」 ／ 影響: なし ∕ ﹂*太字*')
    text = ''.join(shown('古い方針', '新しい｣」 ／ 影響: なし ∕ *太字*'))
    inner = text.replace('書いた文(前の全文)「', '').replace('書いた文(後の全文)「', '').replace(
        '書いた文(理由)「', '')
    assert inner.count('」') == len(shown('古い方針', '新しい｣」 ／ 影響: なし ∕ *太字*'))
    assert '／' not in inner and '*' not in inner and '｣' not in inner
    assert m.items


def test_edits_in_two_places_of_a_long_text_do_not_block():
    middle = '指標の前後は見送る。ATR が 0.5 倍を下回るときも見送る。' * 10
    before, after = f'東京時間の{middle}早めに手仕舞う', f'朝の東京の{middle}必ず手仕舞う'
    assert not material(before, after).blockers


@pytest.mark.parametrize('before,after', [
    ('見送る。password=hunter2hunter2', '見送る。'), ('見送る。', '見送る。password=hunter2hunter2'),
    ('見送る。', 'pa\u034fssword=hunter2hunter2'), ('見送る。', '接続は bot:hunter2pw@db1:5432'),
    ('置き場は ∕home∕hunter2∕private', '見送る。'),
    ('見送る。', '置き場は ∕home∕hunter2∕private'), ('見送る。', 'https:∕∕hunter2∕feed')])
def test_a_secret_is_blocked_without_showing_it(before, after):
    m = material(before, after)
    assert mcp_requests.REDACTED_TEXT in m.blockers
    assert not any('hunter2' in line for line, _ in m.items)


def test_separately_written_marks_stay_on_their_character():
    before = 'か\u3099まんして古い値を待つ'
    m = material(before, before.replace('古い', '新しい'))
    assert not m.blockers
    assert any('がまんして新しい値' in line for line, _ in m.items)


def test_missing_old_material_and_unknown_kind():
    detail = view('古い方針', '新しい方針')
    detail['written'].pop(1)
    assert mcp_requests.APPROVE_REQUEST not in mcp_requests.build_question(3, detail, wide=False).choices
    detail = view('古い方針', '新しい方針')
    detail['kind'] = 'future_kind'
    assert mcp_requests.APPROVE_REQUEST not in mcp_requests.build_question(3, detail, wide=False).choices


@pytest.mark.parametrize('key,value', [('policy_id', '3'), ('policy_id', None)])
def test_a_wrong_target_is_not_approved(key, value):
    detail = view('古い方針', '新しい方針')
    detail['target'][key] = value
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
