"""注文の列が 1 つ増えただけで、ほかの再生の値は変わらない。"""
import json
from pathlib import Path


def test_v6_to_v7_adds_only_the_entry_quote_rate_to_orders():
    root = Path(__file__).parent / "golden"
    old = json.loads((root / "golden-v6.json").read_text())
    new = json.loads((root / "golden-v7.json").read_text())
    assert new["orders"] and all("entry_quote_rate" not in row for row in old["orders"])
    assert [row.pop("entry_quote_rate") for row in new["orders"]] == [1.0] * len(old["orders"])
    assert new == old
