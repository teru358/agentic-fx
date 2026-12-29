"""``src/`` が activity に書く event 名を AST で数え上げ、分類表の載せ忘れを落とす。

数え上げるもの: ``write`` の受け手が activity の呼び出し、第 1 引数が ``Category`` かその値の呼び出し、
および event 名を引数で受けて書く helper (自動で見つける) の呼び出し。名前は文字列定数・
条件式・module 定数から取る。それ以外の作り方は ``DYNAMIC`` に理由つきで列挙する。
"""
from __future__ import annotations

import ast
from pathlib import Path

from agentic_fx.activity import Category
from agentic_fx.ops import activity_events
from agentic_fx.ops.activity import REJECTION_CATEGORIES
from agentic_fx.ops.service import ENDPOINTS

SRC = Path(__file__).resolve().parents[2] / "src" / "agentic_fx"

_OPS_NAMES = tuple("ops_" + e.code for e in ENDPOINTS.values() if e.mutating)
_HOOKS = ("news", "econ", "cache_maintenance", "calendar_observe", "clock_observe", "daily_report",
          "signal_maintenance")
_REPORT = ("skipped_lock_timeout", "skipped_not_live")

# (file, 関数, 式) -> その式が取り得る名前。名前を式から読めない理由を各行に書く。
DYNAMIC = {
    # backlog の操作ごとの表から引く
    ("commands.py", "_ops_backlog", "event"):
        ("backlog_rejected", "backlog_noted", "backlog_reopened"),
    # 経済指標の窓かどうかで直前に選ぶ
    ("core/executor.py", "_evaluate_and_execute_open", "event"):
        ("open_rejected_econ_window", "gate_rejected"),
    # DD の到達と解除で直前に選ぶ
    ("core/scheduler.py", "_note_drawdown_fill_hold", "event"):
        ("drawdown_fill_hold", "drawdown_fill_resumed"),
    # hook の種類から作る
    ("core/scheduler.py", "_record_cycle_error", "f'{kind}_cycle_error'"):
        tuple(f"{kind}_cycle_error" for kind in _HOOKS),
    # 状態遷移が (名前, 文) の組で返す
    ("datafeed/outage.py", "observe", "event"): ("datafeed_stopped", "datafeed_recovered"),
    # display_time が組んだ (category, event, summary) を展開して書く。
    # 名前は display_time の ``_build`` の呼び出しから数え上がる
    ("core/time_cutover.py", "_log_activity_once", "*display_time.time_rule_cutover(capture)"):
        (),
    ("core/scheduler.py", "_load_fetch_anchors", "*builder(due)"): (),
    ("datafeed/news_collector.py", "_report_skip", "*news_source_skipped(prefix, until)"): (),
    # display_time の組み立て側。取得の種類から作る
    ("core/display_time.py", "_fetch_skipped", "f'{kind}_fetch_skipped'"):
        ("news_fetch_skipped", "econ_fetch_skipped"),
    # 抑制の要約は拒否の種類を名前にする
    ("ops/activity.py", "record", "category"): tuple(sorted(REJECTION_CATEGORIES)),
    # 上の要約を受ける callback。名前は record の分と、定数の要約
    ("ops/service.py", "_write_suppressed", "event"):
        (*sorted(REJECTION_CATEGORIES), "suppressed"),
    # 配備の op の通知に版を付け足す wrapper。名前は try_notify の分
    ("plugin/deploy_disable.py", "write", "event"):
        ("plugin_disabled", "plugin_retired", "plugin_deploy_op_done",
         "plugin_deploy_op_needs_retry", "plugin_deploy_op_foreign",
         "plugin_version_dir_mismatch"),
    # 変更系 route の code から作る
    ("ops/service.py", "_project", "f'ops_{endpoint.code}'"): _OPS_NAMES,
    # 配備の op の phase から関数が選ぶ
    ("plugin/deploy_ops.py", "try_notify", "event"):
        ("plugin_disabled", "plugin_retired", "plugin_deploy_op_done",
         "plugin_deploy_op_needs_retry", "plugin_deploy_op_foreign"),
    # 読めなかった理由で直前に選ぶ
    ("plugin/signal_producer.py", "_report_source_state", "event"):
        tuple("plugin_" + name for name in _REPORT) + ("plugin_skipped_generation",),
}


def _trees():
    return {p.relative_to(SRC).as_posix(): ast.parse(p.read_text(encoding="utf-8"))
            for p in sorted(SRC.rglob("*.py"))}


def _constants(tree: ast.Module) -> dict[str, str]:
    return {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
            for t in n.targets if isinstance(t, ast.Name)}


def _strings(node: ast.expr, constants: dict[str, str]) -> list[str] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id in constants:
        return [constants[node.id]]
    if isinstance(node, ast.IfExp):
        body, other = _strings(node.body, constants), _strings(node.orelse, constants)
        return body + other if body and other else None
    return None


def _calls(tree):
    """(呼び出し, 囲む関数) を全部返す。"""
    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, ast.Call):
                yield child, function
            yield from walk(child, inner)
    yield from walk(tree, None)


def _name_of(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _is_category(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return node.value in set(Category)
    text = ast.unparse(node)
    return text.startswith(("Category.", "Category("))


def _direct_event(call: ast.Call) -> ast.expr | None:
    """activity へ直接書く呼び出しなら、event の引数。"""
    func = call.func
    activity = (isinstance(func, ast.Attribute) and func.attr == "write"
                and "activity" in ast.unparse(func.value).lower())
    if activity and any(isinstance(a, ast.Starred) for a in call.args):
        return next(a for a in call.args if isinstance(a, ast.Starred))
    if len(call.args) < 2 or not (activity or _is_category(call.args[0])):
        return None
    return call.args[1]


def _argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    return call.args[position] if len(call.args) > position else None


def enumerate_events(trees) -> tuple[set[str], set[tuple[str, str, str]]]:
    """(読み取れた名前, 読み取れなかった (file, 関数, 式))。"""
    constants = {name: _constants(tree) for name, tree in trees.items()}
    every = {k: v for table in constants.values() for k, v in table.items()}
    names: set[str] = set()
    dynamic: set[tuple[str, str, str]] = set()
    # helper は (file, 名前) で区別する。同名の別物 (_write_activity) があるため
    helpers: dict[tuple[str, str], tuple[int, str]] = {}
    used: set[tuple[str, str]] = set()
    changed = True
    while changed:
        changed = False
        for file, tree in trees.items():
            for call, function in _calls(tree):
                events = []
                direct = _direct_event(call)
                if direct is not None:
                    events.append(direct)
                helper = helpers.get((file, _name_of(call)))
                if helper is not None:
                    used.add((file, _name_of(call)))
                    argument = _argument(call, *helper)
                    if argument is not None:
                        events.append(argument)
                for event in events:
                    found = _strings(event, {**every, **constants[file]})
                    if found is not None:
                        names.update(found)
                        continue
                    params = [] if function is None else [
                        a.arg for a in (*function.args.posonlyargs, *function.args.args)]
                    keyword_only = [] if function is None else [
                        a.arg for a in function.args.kwonlyargs]
                    where = (file, "" if function is None else function.name,
                             ast.unparse(event))
                    if isinstance(event, ast.Name) and event.id in params + keyword_only:
                        if params[:1] == ["self"]:
                            params = params[1:]
                        position = (params.index(event.id) if event.id in params
                                    else len(call.args) + 99)
                        key = (file, function.name)
                        if key not in helpers:
                            helpers[key] = (position, event.id)
                            changed = True
                    else:
                        dynamic.add(where)
    # 呼び出し元を同じ file で追えない helper (公開の名前、callback で渡すもの) は名前が漏れる
    dynamic.update((file, name, param) for (file, name), (_, param) in helpers.items()
                   if not name.startswith("_") or (file, name) not in used)
    return names, dynamic


def test_every_dynamic_event_name_is_listed():
    _, dynamic = enumerate_events(_trees())
    assert dynamic == set(DYNAMIC)


def test_every_activity_event_is_classified():
    names, _ = enumerate_events(_trees())
    for listed in DYNAMIC.values():
        names.update(listed)
    known = activity_events.ANOMALY | activity_events.NORMAL
    assert sorted(names - known) == []
    # 使われなくなった名前を表に残さない
    assert sorted(known - names) == []


def test_classes_do_not_overlap():
    assert activity_events.ANOMALY & activity_events.NORMAL == frozenset()


def test_the_enumeration_sees_constants_helpers_and_unlisted_shapes():
    trees = {"a.py": ast.parse(
        'NAME = "from_constant"\n'
        'def _helper(activity, event):\n'
        '    activity.write(Category.SYSTEM, event, "")\n'
        'def caller(activity, x):\n'
        '    _helper(activity, "from_helper")\n'
        '    _helper(activity, event="by_keyword")\n'
        '    activity.write(Category.SYSTEM, NAME, "")\n'
        '    required(Category.APPROVAL, "from_alias", "")\n'
        '    activity.write(Category.SYSTEM, f"{x}_made", "")\n'
        'def exported(activity, event):\n'
        '    activity.write(Category.SYSTEM, event, "")\n')}
    names, dynamic = enumerate_events(trees)
    assert names == {"from_constant", "from_helper", "by_keyword", "from_alias"}
    assert dynamic == {("a.py", "caller", "f'{x}_made'"), ("a.py", "exported", "event")}
