import unicodedata

from agentic_fx.core.kanji import KANJI_MAP, to_japanese_kanji

PAIRS = '过過 带帯 势勢 负負 趋趨 见見 败敗 损損 现現 间間 仅僅 为為 预預 变変 连連 软軟 续続 训訓 动動 顶頂 优優 标標 维維 录録 场場 时時 则則 实実 伦倫 记記 轻軽 陈陳 对対 执執 类類 设設 值値 线線 转転 张張 强強 认認 闭閉 还還 纪紀 进進 继継 单単 缓緩 风風 险険 驱駆 样様 组組 结結 细細 规規 该該 觑覷 杂雑 头頭 罗羅 卖売 鲜鮮 倾傾 围囲 压圧 买買 难難 飞飛 绝絶 银銀 较較 伪偽 环環 选選 择択 错錯 闻聞 议議 题題 证証 虑慮 终終 顾顧 测測 试試 远遠 轴軸 长長 约約'.split()


def encodable(char, encoding):
    try:
        char.encode(encoding)
        return True
    except UnicodeEncodeError:
        return False


def test_mapping_conditions_and_completeness():
    assert KANJI_MAP == dict(PAIRS)
    assert not set(KANJI_MAP) & set(KANJI_MAP.values())
    for left, right in KANJI_MAP.items():
        assert len(left) == len(right) == 1
        assert not any(encodable(left, enc) for enc in ('cp932', 'euc_jis_2004'))
        assert any(encodable(right, enc) for enc in ('cp932', 'euc_jis_2004'))
    assert to_japanese_kanji('复发获后这') == '复发获后这'
    assert to_japanese_kanji(to_japanese_kanji('变动预期')) == '変動預期'


def test_encoded_cjk_characters_unchanged():
    chars = ''.join(chr(i) for i in range(0x110000)
                    if 'CJK UNIFIED IDEOGRAPH' in unicodedata.name(chr(i), '')
                    and any(encodable(chr(i), enc) for enc in ('cp932', 'euc_jis_2004')))
    assert to_japanese_kanji(chars) == chars


def test_other_text_and_length():
    text = 'ABC 123 https://example.com/a?q=1 [REDACTED]\n😀 变动'
    converted = to_japanese_kanji(text)
    assert converted == 'ABC 123 https://example.com/a?q=1 [REDACTED]\n😀 変動'
    assert len(converted) == len(text)
