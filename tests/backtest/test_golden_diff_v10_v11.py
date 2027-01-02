"""注文の列が 1 つ増えただけで、ほかの再生の値は 1 byte も変わらない。"""
from pathlib import Path


def test_v10_to_v11_adds_only_the_fill_quote_rate_lines_to_orders():
    root = Path(__file__).parent / "golden"
    old = (root / "golden-v10.json").read_bytes()
    lines = (root / "golden-v11.json").read_bytes().splitlines(keepends=True)
    added = [line for line in lines if line.strip() == b'"fill_quote_rate": 1.0,']
    assert len(added) == old.count(b'"entry_quote_rate"') > 0
    assert b"fill_quote_rate" not in old
    # 期間と偏りは後から足した成績の key で、再生の結果は変えない
    frequency = [line for line in lines
                 if line.strip().startswith((b'"eval_days":', b'"month_blocks'))]
    assert len(frequency) == 4
    assert b"".join(line for line in lines if line not in added + frequency) == old
