import unicodedata

import pytest

from agentic_fx.core.kanji import JIS_X_0213_EXCEPTIONS, KANJI_MAP, to_japanese_kanji

# 反省と判断の理由に実際に出た語。左は書かれたまま、右は日本語としての正しい形
WORDS = [
    ('变动', '変動'), ('预期', '予期'), ('预测', '予測'), ('极度', '極度'), ('距离', '距離'), ('相关', '相関'),
    ('阳線', '陽線'), ('新規开出', '新規開出'), ('减衰', '減衰'), ('干预', '干予'),
    ('上昇趋势', '上昇趨勢'), ('优势', '優勢'), ('损失', '損失'), ('执行', '執行'),
    ('记录', '記録'), ('持续', '持続'), ('连续', '連続'), ('确认', '確認'),
    ('风险过大', '風険過大'), ('入场', '入場'), ('设置', '設置'), ('规则', '規則'),
    ('驱动', '駆動'), ('选择', '選択'), ('压力', '圧力'), ('範围', '範囲'),
    ('終值', '終値'), ('长期', '長期'), ('银行', '銀行'), ('失败', '失敗'),
]



def encodable(char, encoding):
    try:
        char.encode(encoding)
        return True
    except UnicodeEncodeError:
        return False


def test_mapping_conditions():
    assert not set(KANJI_MAP) & set(KANJI_MAP.values())
    for left, right in KANJI_MAP.items():
        assert len(left) == len(right) == 1
        assert not encodable(left, 'cp932')
        assert encodable(left, 'euc_jis_2004') == (left in JIS_X_0213_EXCEPTIONS)
        assert any(encodable(right, enc) for enc in ('cp932', 'euc_jis_2004'))
    assert to_japanese_kanji('复发获后这') == '复发获后这'
    assert to_japanese_kanji(to_japanese_kanji('变动预期')) == '変動予期'


@pytest.mark.parametrize('written, expected', WORDS)
def test_words_seen_in_records(written, expected):
    assert to_japanese_kanji(written) == expected


def test_encoded_cjk_characters_unchanged():
    chars = ''.join(chr(i) for i in range(0x110000)
                    if 'CJK UNIFIED IDEOGRAPH' in unicodedata.name(chr(i), '')
                    and any(encodable(chr(i), enc) for enc in ('cp932', 'euc_jis_2004'))
                    and chr(i) not in JIS_X_0213_EXCEPTIONS)
    assert to_japanese_kanji(chars) == chars


def test_other_text_and_length():
    text = 'ABC 123 https://example.com/a?q=1 [REDACTED]\n😀 变动'
    converted = to_japanese_kanji(text)
    assert converted == 'ABC 123 https://example.com/a?q=1 [REDACTED]\n😀 変動'
    assert len(converted) == len(text)
