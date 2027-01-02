"""追加した表示 (時間足・頻度・偏り) のせいで、承認・却下を選べなくなったり、
ほかの材料が省かれたりしないこと。入りきらないときは追加分を先に落とす。"""
from __future__ import annotations

import itertools
import re
import sys
from pathlib import Path

import pytest

from agentic_fx import metric_words, overlap_view
from agentic_fx.ops import mcp_confirm

from .test_mcp_confirm import _detail, _offers, _question, _strategy
from .test_reevaluation_decision_lane import fx  # noqa: F401 - fixture
from .test_reevaluation_display import _with_comparison
from .test_trade_frequency_surfaces import BIAS, HEAD, RATE, _result

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "afx-ops"))

from afx_ops import reevaluation_text  # noqa: E402
from afx_ops.gate import render  # noqa: E402

PAIRS = ("USDJPY", "EURUSD")
ADDED_KEYS = ("eval_days", "month_blocks", "month_blocks_active", "month_blocks_peak",
              "eval_bars", "eval_timeframe", "base_interval")
OMITTED = "取引の頻度は画面の上限のため省略"
OMITTED_CARD = "取引の頻度は字数の上限のため省略"


def _plain(value):
    """追加した key を除いた同じ入力。"""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items() if key not in ADDED_KEYS}
    return [_plain(item) for item in value] if isinstance(value, list) else value


def _joined(question) -> str:
    """画面の番号・続きの頭・項目の区切りと空白を除いた、全画面の文。"""
    text = "".join(screen.split(" ", 1)[1] for screen in question.screens)
    return re.sub(r"\(続き\) |／|\s", "", text)


def _without_added(text: str) -> str:
    """追加した表示を取り除く (空白を除いた文に対して)。"""
    # 画面が 1 つだけのときの問いは短い
    text = re.sub(r"承認依頼#\d+\w+をどうしますか", "どうしますか", text)
    added = [HEAD, f"({HEAD})", RATE, BIAS, OMITTED, "(足の数から概算)", "成績" + HEAD]
    for part in sorted((re.sub(r"\s", "", item) for item in added), key=len, reverse=True):
        text = text.replace(part, "")
    return text


def _params(count: int, length: int) -> tuple[str, str]:
    def config(mark):
        return ("kind: strategy\nparams:\n"
                + "".join(f"  value_{n}: {mark * length}\n" for n in range(count)))
    return config("a"), config("b")


def _overlaps(count: int) -> list[str]:
    return ([overlap_view.HEADER] + [f"  相手 {n:02d} " + "あ" * 150 for n in range(count)]
            if count else [])


def _confirm_detail(env, *, findings=0, params=0, length=78, overlaps=0):
    old, new = _params(params, length)
    detail = _strategy(
        env, old=old, new=new, base_interval="5m",
        in_sample={pair: _result() for pair in PAIRS},
        rejudge_findings=[{"name": f"partner_{n:02d}", "kind": "duplicate"}
                          for n in range(findings)])
    detail["facts_lines"] = []
    detail["overlap_lines"] = _overlaps(overlaps)
    return detail


def test_the_confirm_screen_reproduction_keeps_the_approval(ops_env):
    """2 銘柄・設定差 6 件 (各 78 字)・再判定の警告 5 件・申告なし。"""
    detail = _confirm_detail(ops_env, findings=5, params=6)
    assert _offers(_question(_plain(detail)))
    question = _question(detail)
    assert _offers(question), _joined(question)
    assert _without_added(_joined(question)) == _without_added(_joined(_question(_plain(detail))))


@pytest.mark.parametrize("findings, params, length, overlaps, wide", list(itertools.product(
    (0, 3, 5, 9, 14), (0, 3, 6, 10), (20, 78), (0, 20), (False, True))))
def test_additions_never_cost_the_confirm_screen_anything(
        ops_env, findings, params, length, overlaps, wide):
    detail = _confirm_detail(ops_env, findings=findings, params=params, length=length,
                             overlaps=overlaps)
    base = _question(_plain(detail), wide=wide)
    question = _question(detail, wide=wide)
    assert question.choices == base.choices
    if not _offers(base):
        return
    assert len(question.screens) <= mcp_confirm.MAX_MATERIAL_SCREENS + 1
    text, expected = _without_added(_joined(question)), _without_added(_joined(base))
    assert text == expected


def _reevaluation_detail(fx, env, *, findings=0, claims=0):
    both = {pair: _result() for pair in PAIRS}
    old = {"trades": 36, "pf": 1.1, "avg_r": 0.01, "max_drawdown": 0.2, "eval_bars": 6257,
           "spread_fallback_bars": 5234}
    before = {pair: {"metrics": old, "source": "run", "run_id": 123456} for pair in PAIRS}
    _with_comparison(
        fx, env, eval_timeframe="1h", base_interval="5m", in_sample=both, holdout=both,
        previous={"approval_id": fx.basis, "in_sample": before, "holdout": before},
        rejudge_findings=[{"name": f"partner_{n:02d}", "kind": "duplicate"}
                          for n in range(findings)])
    detail = _detail(env, fx.approval_id)
    detail["facts_lines"] = ["  自己申告: summary: " + "あ" * claims] if claims else []
    return detail


def test_the_reevaluation_screen_drops_the_additions_in_steps(fx, ops_env, monkeypatch):
    detail = _reevaluation_detail(fx, ops_env, findings=3)

    def shown(limit):
        monkeypatch.setattr(mcp_confirm, "MAX_MATERIAL_SCREENS", limit)
        question = _question(detail)
        assert _offers(question), _joined(question)
        text = _joined(question)
        return (text.count(re.sub(r"\s", "", RATE)), text.count(re.sub(r"\s", "", HEAD)),
                OMITTED in text)

    base = _question(_plain(detail))
    needed = len(base.screens) - (" ／ " not in base.screens[-1])
    seen = [shown(limit) for limit in range(needed + 8, needed - 1, -1)]
    steps = [step for step, _ in itertools.groupby(seen)]
    # 全部 (比較の行の 8 と成績の行の 2) → 成績の行だけ → 省略の 1 行
    assert steps == [(10, 1, False), (2, 1, False), (0, 0, True)], seen

    # 省略の 1 行も入らないときは、追加前と同じ材料
    monkeypatch.setattr(mcp_confirm, "FREQUENCY_OMITTED", OMITTED * 400)
    assert shown(needed) == (0, 0, False)
    assert _joined(_question(detail)) == _joined(base)


@pytest.mark.parametrize("findings, claims", list(itertools.product((0, 3, 5, 8, 9), (0, 600, 2000))))
def test_additions_never_cost_the_reevaluation_screen_anything(fx, ops_env, findings, claims):
    detail = _reevaluation_detail(fx, ops_env, findings=findings, claims=claims)
    base, question = _question(_plain(detail)), _question(detail)
    assert question.choices == base.choices
    if _offers(base):
        assert _without_added(_joined(question)) == _without_added(_joined(base))


def _silence(monkeypatch):
    """入力はそのままで、追加した表示だけを出さなくする (追加前の面の代わり)。"""
    for module in (metric_words, render, reevaluation_text):
        monkeypatch.setattr(module, "frequency_items", lambda *args, **kwargs: [])
    for module in (metric_words, render):
        monkeypatch.setattr(module, "timeframe_text", lambda *args, **kwargs: None)


@pytest.mark.parametrize("findings, params, claims", list(itertools.product(
    (0, 3, 9), (0, 6), (0, 600))))
def test_the_input_without_the_keys_renders_like_before_the_additions(
        fx, ops_env, monkeypatch, findings, params, claims):
    """追加した key を除いた入力は、追加した表示だけを止めた面と同じになる。"""
    reevaluation = _reevaluation_detail(fx, ops_env, findings=findings, claims=claims)
    card = _card_detail(findings=findings, params=params, reevaluation=bool(claims))
    expected = (_question(_plain(reevaluation)), render._approval_card(7, _plain(card)))
    _silence(monkeypatch)
    assert (_question(reevaluation), render._approval_card(7, card)) == expected


# ------------------------------------------------------------ 承認のカード

def _row(pair):
    return {"pair": pair, **_result()}


def _card_detail(*, findings=0, params=0, length=53, reevaluation=False, warning=0,
                 overlaps=0, **extra):
    rows = [_row(pair) for pair in PAIRS]
    warnings = [{"code": "rejudge_finding",
                 "text": f"警告: 承認前の再判定 相手 partner_{n:02d}: 完全な重複"}
                for n in range(findings)]
    if warning:
        parts = [min(400, warning - at) for at in range(0, warning, 400)]
        warnings += [{"code": "floor_failed", "text": "x" * size} for size in parts]
    items = [{"key": f"params.value_{n}", "old": "a" * length, "new": "b" * length}
             for n in range(params)]
    detail = {"kind": "plugin", "status": "pending", "eval_timeframe": "1h",
              "base_interval": "5m", "warnings": warnings,
              "overlap_lines": _overlaps(overlaps),
              "change": {"name": "sma_cross", "kind": "strategy", "classification": "updated",
                         "reason": None, "summary": "短い申告",
                         "params": {"items": items, "omitted": 0, "invalid_keys": 0,
                                    "flatten_omitted": 0, "reason": None},
                         "performance": {"in_sample": rows, "holdout": rows}}, **extra}
    if reevaluation:
        previous = {key: value for key, value in _result().items() if key != "eval_days"}
        detail["candidate_origin"] = "reevaluation"
        detail["reevaluation"] = {
            "name": "sma_cross", "reevaluates_approval_id": 3, "eval_timeframe": "1h",
            "previous_at": None, "eval_now": None, "rules_differ": True, "period": "differs",
            "rows": [{"pair": pair, "scope": scope, "current": _result(),
                      "previous": {"metrics": previous, "source": "run", "run_id": 123456}}
                     for pair in PAIRS for scope in ("in_sample", "holdout")]}
    return detail


def _card_lines(body: str) -> str:
    text = re.sub(r"\\(.)", r"\1", body)
    text = re.sub(r"\s", "", text)
    text = _without_added(text).replace(OMITTED_CARD, "")
    # 追加した項目の区切りと見出しの括弧が残るので、両方の本文から除く
    return text.replace("()", "").replace("/", "")


def _assert_card_keeps(detail):
    base_body, base_blocked = render._approval_card(7, _plain(detail))
    body, blocked = render._approval_card(7, detail)
    assert blocked == base_blocked
    assert render.approval_blocks(7, detail) == render.approval_blocks(7, _plain(detail))
    assert len(body) <= render.BODY_CHARS
    return base_body, body


def test_the_card_reproduction_keeps_the_approve_button():
    """2 銘柄・設定差 10 件 (各 53 字)・再判定の警告 5 件。"""
    detail = _card_detail(findings=5, params=10)
    assert render.approval_blocks(7, _plain(detail)) == (False, False)
    base_body, body = _assert_card_keeps(detail)
    assert "成績 (in-sample)" in body and "params.value\\_9" in body
    assert render.OMITTED_NOTE not in body


@pytest.mark.parametrize("findings, params, length, reevaluation, warning",
                         list(itertools.product((0, 3, 5), (0, 5, 10), (20, 53, 80),
                                                (False, True), (0, 500, 900, 1200))))
def test_additions_never_cost_the_card_anything(findings, params, length, reevaluation, warning):
    detail = _card_detail(findings=findings, params=params, length=length,
                          reevaluation=reevaluation, warning=warning)
    base_body, body = _assert_card_keeps(detail)
    # 追加なしで残る段落は、追加した表示を除けば同じ本文になる
    assert _card_lines(body) == _card_lines(base_body)


@pytest.mark.parametrize("findings, params, reevaluation", list(itertools.product(
    (0, 5), (0, 2, 4, 6, 8, 10), (False, True))))
def test_additions_never_cost_the_card_its_overlap_lines(findings, params, reevaluation):
    for warning in range(0, 900, 25):
        detail = _card_detail(findings=findings, params=params, warning=warning,
                              reevaluation=reevaluation, overlaps=12)
        base_body, body = _assert_card_keeps(detail)
        assert body.count("相手 ") >= base_body.count("相手 "), warning


@pytest.mark.parametrize("status", ["approved", "rejected"])
@pytest.mark.parametrize("params", [0, 5, 10])
def test_additions_never_cost_the_terminal_card_anything(status, params):
    from afx_ops.gate.state import ApprovalRecord

    record = ApprovalRecord(approval_id=7, message_id=101, guild_id=12345678901234567,
                            channel_id=12345678901234568, payload_sha256="a" * 64,
                            display_generation=1, state="fresh")
    for length, reevaluation in itertools.product((20, 53, 80), (False, True)):
        detail = _card_detail(params=params, length=length, reevaluation=reevaluation,
                              status=status, decided_at="2027-01-01T00:00:00+00:00")
        base = render.render_terminal(record, _plain(detail))
        body = render.render_terminal(record, detail)
        assert len(body) <= render.BODY_CHARS
        assert _card_lines(body) == _card_lines(base), (length, reevaluation)


def test_the_card_drops_the_additions_in_steps():
    seen = []
    for size in range(0, 1300, 10):
        body = render.render_approval(_record(), _card_detail(params=8, warning=size))
        seen.append((body.count(RATE), OMITTED_CARD in body))
    steps = [step for step, _ in itertools.groupby(seen)]
    assert steps[:3] == [(2, False), (0, True), (0, False)], steps


def _record():
    from .test_approval_post_e2e import RECORD

    return RECORD


@pytest.mark.parametrize("reevaluation, limit", [(True, 950), (False, 1275)])
def test_the_warning_room_is_the_same_as_without_the_additions(reevaluation, limit):
    detail = _card_detail(params=1, length=2, reevaluation=reevaluation, warning=limit)
    if reevaluation:
        for row in detail["reevaluation"]["rows"]:
            row["previous"]["metrics"] = {
                "trades": 36, "pf": 1.1, "avg_r": 0.01, "max_drawdown": 0.2,
                "eval_bars": 6257, "spread_fallback_bars": 5234}
    assert render.approval_blocks(7, _plain(detail))[0] is False
    assert render.approval_blocks(7, detail)[0] is False


def test_additions_never_cut_more_of_a_reevaluation_row():
    """比較の 1 行の字数の上限の端。頻度を足して行の後ろが切れるなら、頻度を付けない。"""
    for size in range(0, 420, 5):
        detail = _card_detail(reevaluation=True)
        for row in detail["reevaluation"]["rows"]:
            row["pair"] = "P" * size
        base_body, body = _assert_card_keeps(detail)
        assert _card_lines(body) == _card_lines(base_body), size


@pytest.mark.parametrize("worse", [{"incomplete": True}, {"overlaps": 0}, {"kept": (False,)},
                                   {"cut_rows": ("切れた行…",)}])
def test_the_card_rejects_a_form_that_loses_something(worse):
    base = render._Card("", False, (True,), 1, ())
    assert render._keeps(base, base)
    assert not render._keeps(base._replace(**worse), base)
