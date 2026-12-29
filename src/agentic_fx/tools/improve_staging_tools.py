"""improve registry の候補置き場ツール (設計書 §3.4/§2.3)。

根は `staging_dir` / `source_snapshot_dir` の 2 値だけから導く — Landlock の
rw/ro 境界と同じ根を prompt 側にも渡す (§2.2)。**ここでのパス正規化は
LocalRunner (worker 内 in-process) 用の防御** — claude/codex はネイティブ
ファイル操作でも Landlock により同じ場所しか書けない (§3.4 の注記)。
"""
from __future__ import annotations

import difflib
import logging
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from agentic_fx.plugin import gate_pytest
from agentic_fx.plugin import loader as plugin_loader
from agentic_fx.plugin import resolve as plugin_resolve
from agentic_fx.plugin.sandbox import (
    TEST_EXTRA_IMPORT_ROOTS, SourceViolation, check_source_preflight, source_violation_response,
)
from agentic_fx.tools.registry import (
    FAULT_ARGUMENTS, FAULT_BUDGET, FAULT_CANDIDATE, ToolDef, available_names,
    harness_fault,
)

if TYPE_CHECKING:
    from agentic_fx.config import ImproveToolBudgetSettings, Settings
    from agentic_fx.tools.mission_counters import MissionToolCounters

_log = logging.getLogger(__name__)

# [indicator-consumption-wiring] 段 0 r2 (裁定 6、2026-09-19): plugin 名の
# 正規形は `plugin/loader._PLUGIN_NAME_RE` 1 本が正本。ここに同じ文字列を
# 独立に `re.compile` すると、正本を締めても複製は追随しない。**呼び出し
# 時点で属性参照する** (別名束縛にしない — 束縛すると正本の差し替えに
# 追随せず、同一性 pin も `re` のキャッシュのせいで常に緑になる)。
_ALLOWED_REL = frozenset({"plugin.py", "config.yaml", "test_plugin.py"})
# self-test の時間の上限。gate の設定値がこれより短ければそちら
_SELF_TEST_TIMEOUT_SEC = 120.0

BUDGET_EXHAUSTED_DIRECTIVE = (
    "予算を使い切りました。現状の候補で提出するか、observation で理由を残して最終出力を出してください。")
RUN_BACKTEST_FIRST_DIRECTIVE = (
    "strategy 候補は self-test を繰り返す前に run_backtest(name, pair) で実データの挙動を確認してください。"
    "self-test の合否は run_backtest の前提ではありません。実データで trade が出れば plugin は正しく、"
    "失敗しているのはテスト側です。")
NO_TESTS_SIGNATURE = (("<no-tests>",), (), ())
TIMEOUT_SIGNATURE = (("<timeout>",), (), ())
NOT_RUNNABLE_DIRECTIVE = (
    "テストが {n} 回続けて実行できていません (収集エラー / import エラー / timeout)。"
    "assert の失敗ではありません。stdout_tail の traceback を読み、import・構文・"
    "無限ループなど実行できない原因を先に直してください。")
REPEATED_FAILURE_DIRECTIVE = (
    "同じテストが同じ assert で {n} 回続けて失敗しています。テストデータの前提を疑ってください "
    "(evaluate は渡された df の最終バーで判定します。クロス等のイベントは最終バーで起きるデータにすること)。"
    "直らなければこのテストを外し、observation に理由を残して提出してください。")


def _failure_signature(full_output: str) -> tuple:
    failed = tuple(sorted(set(re.findall(r"^FAILED\s+(\S+)", full_output, re.MULTILINE))))
    if not failed:
        return NO_TESTS_SIGNATURE
    lines = full_output.splitlines()
    starts = [i for i, line in enumerate(lines)
              if re.match(r"^_{3,}\s+.+?\s+_{3,}$", line)]
    blocks = [lines[start:(starts[pos + 1] if pos + 1 < len(starts) else len(lines))]
              for pos, start in enumerate(starts)] or [lines]
    exc_types = []
    for block in blocks:
        for line in block:
            match = re.match(r"^E\s+([A-Za-z_][A-Za-z0-9_.]*):", line)
            if match:
                exc_types.append(match.group(1).rsplit(".", 1)[-1])
                break
    assertions = tuple(line.strip() for line in full_output.splitlines()
                       if line.lstrip().startswith(">"))
    return (failed, tuple(exc_types), assertions)


# pytest の終了コードのうち候補が原因のもの (1=テスト失敗 / 2=収集の中断 (test の
# import の失敗で普通に出る) / 5=テストが無い)。内部エラー・signal 死などは原因が分からない。
_CANDIDATE_PYTEST_EXIT_CODES = frozenset({1, 2, 5})


def loader_rejection_fault(reason: str | None) -> dict:
    """loader の拒否理由は候補の中身の検査。読めなかっただけ (I/O) の場合は
    原因が候補か環境か分からない。"""
    if reason is None or reason.startswith(plugin_loader.IO_ERROR_REASON):
        return {}
    return {"fault": FAULT_CANDIDATE}


def _safe_join(root: Path, name: str, rel: str | None = None) -> Path | None:
    # round2 M1 是正 (2026-08-29、verified-round2.md M1): fullmatch に揃える
    # (`.match()` + `$` は末尾改行を受理する — probe 実測)。
    # 3 周目レビュー指摘 1 (review-r3.md、2026-09-19): `name` が str で
    # ないと `fullmatch(name)` が `TypeError` を送出する。RPC 越しの直呼び
    # (`improve_rpc_tools.build_rpc_handlers` が wire の生 JSON に対して
    # handler を呼ぶ経路) は jsonschema を経由しないため、先に isinstance
    # で弾き、既存の「不正名は None」契約に揃える。
    if not isinstance(name, str):
        return None
    if not plugin_loader._PLUGIN_NAME_RE.fullmatch(name):
        return None
    if rel is not None and rel not in _ALLOWED_REL:
        return None
    candidate = (root / name / rel) if rel is not None else (root / name)
    try:
        resolved_root = root.resolve()
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    if resolved_root not in (resolved, *resolved.parents):
        return None
    return candidate


def build_improve_staging_tooldefs(
        *, staging_dir: Path, source_snapshot_dir: Path,
        settings: "Settings", work_dir: Path | None = None,
        counters: "MissionToolCounters | None" = None,
        budget: "ImproveToolBudgetSettings | None" = None,
        inventory_view: dict | None = None) -> list[ToolDef]:
    # codex 2 周目 (2026-09-07): counters と budget は対で渡す。片方だけは
    # 配線ミス (予算が静かに無効化される) なので fail closed。
    if (counters is None) != (budget is None):
        raise ValueError("counters と budget は両方渡すか両方省く")
    # [indicator-consumption-wiring] T5a Step 5-2c
    view = inventory_view or {"plugins": [], "pin_broken_strategies": []}

    def list_deployed_plugins() -> dict:
        """[indicator-consumption-wiring] §2.9(b): **親が handshake に
        載せた `inventory_view` だけ**を読む (snapshot ディレクトリを
        列挙しない — phase 2 で落ちた strategy が混ざらないようにするため)。
        `outputs` が `null` の indicator は依存先にできない (U4)。"""
        return {"plugins": list(view["plugins"]),
                "pin_broken_strategies": list(view["pin_broken_strategies"]),
                "watch_symbols": list(view.get("watch_symbols", [])),
                "reference_symbols": list(view.get("reference_symbols", [])),
                "history_available": dict(view.get("history_available", {}))}

    def staging_names() -> list[str]:
        try:
            return available_names(c["name"] for c in list_staging()["candidates"])
        except OSError:
            return []

    def deployed_names() -> list[str]:
        try:
            return available_names(
                d.name for d in source_snapshot_dir.iterdir()
                if d.is_dir() and plugin_loader._PLUGIN_NAME_RE.fullmatch(d.name))
        except OSError:
            return []

    def staging_not_found() -> dict:
        return {"error": "not found", "fault": FAULT_ARGUMENTS,
                "hint": "staging に無い名前です。list_staging で確認してください",
                "available": staging_names()}

    def lock_staging_deps(name: str) -> dict:
        """候補 `config.yaml` の `indicators.<alias>.pin` を、`inventory_view`
        の `content_hash` で書き換える (ハーネスが書く — agent が 64 hex を
        写さない)。staging / examples は参照しない。書き換え後に
        `discover` を通ることを同じ tool 内で確認する。

        `outputs` 宣言なしの indicator は依存先にできないので
        `reason="outputs_undeclared"` で拒否する (U4)。"""
        candidate_dir = _safe_join(staging_dir, name)
        if candidate_dir is None or not candidate_dir.is_dir():
            return staging_not_found()
        meta, reason = plugin_loader.discover_one_with_reason(candidate_dir, name)
        if meta is None:
            return {"error": f"loader_rejected: {reason}",
                    **loader_rejection_fault(reason)}
        if meta.kind != "strategy":
            return {"error": "lock_staging_deps is only for kind=strategy "
                             "candidates", "candidate_kind": meta.kind,
                    "fault": FAULT_ARGUMENTS}
        by_name = {p["name"]: p for p in view["plugins"]}
        pins: dict[str, str] = {}
        for ref in meta.indicators:
            dep = by_name.get(ref.plugin)
            if dep is None:
                return {"error": "indicator_unresolved", "alias": ref.alias,
                        "fault": FAULT_CANDIDATE, "reason": "not_found",
                        "available": [p["name"] for p in view["plugins"]
                                      if p["kind"] == "indicator"]}
            if dep["kind"] != "indicator":
                return {"error": "indicator_unresolved", "alias": ref.alias,
                        "fault": FAULT_CANDIDATE, "reason": "not_indicator",
                        "available": [p["name"] for p in view["plugins"]
                                      if p["kind"] == "indicator"]}
            if dep["outputs"] is None:
                return {"error": "indicator_unresolved", "alias": ref.alias,
                        "fault": FAULT_CANDIDATE, "reason": "outputs_undeclared",
                        "available": [p["name"] for p in view["plugins"]
                                      if p["kind"] == "indicator"
                                      and p["outputs"] is not None]}
            pins[ref.alias] = dep["content_hash"]

        # YAML の書き換えは `plugin/resolve.lock_config` 1 箇所に閉じる
        # (人間 CLI の `afx plugin lock` と同じ関数 — 設計書 §2.3)。
        # snapshot 再取得 (ユーザー裁定 2026-09-14 ⑥): `check_candidate_snapshot`
        # はファイル 3 本の存在・属性しか見ないため、lock 後に無条件で
        # submit が通ると決め打ちしない。`lock_config` が書き込み後に
        # 再計算して返す `new_hash` を正とし、`discover_one_with_reason`
        # の再取得結果 (`relocked.content_hash`) と一致することを確かめる
        # (どちらも書き込み後の disk を独立に読む)。
        #
        # 1 周目 ローカル LLM (c15 ornith Important、指揮者裁定 2026-09-18):
        # ここは以前 `assert` だったが、`assert` は `python -O` で**消える**
        # ので防御として数えられない。明示チェックにし、失敗時は
        # `relocked is None` と同じ形 — `config.yaml` を書き戻して error
        # 辞書を返す (段 0 束 3 M8 の rollback pin と同じ規律) — に写像する。
        # 両者が食い違う = 書き込みと再読取のあいだに何かが起きた (TOCTOU)
        # なので、pin を書いたまま先へ進めてはいけない。
        before, after, new_hash = plugin_resolve.lock_config(candidate_dir, pins)

        def _rollback() -> None:
            """codex 2 周目 X1 [Important] 是正 (2026-09-18): **自分が書いた
            内容がまだそこにある場合だけ** `before` へ戻す。

            この 2 分岐はどちらも「`lock_config` の書き込みと
            `discover_one_with_reason` の再読取のあいだに何かが起きた
            (TOCTOU)」を理由に失敗扱いにしている。にもかかわらず従来の
            rollback は現在の内容を一切見ずに `before` を write しており、
            まさにその「何か」= 第三者の更新を lock 前の内容へ巻き戻して
            破壊していた (失敗経路自身が競合相手の変更を消す)。
            不一致なら書き戻さず、同じ error を返して競合側の変更を残す。
            読めない場合も書かない — 状態が分からないまま上書きするのが
            一番危険。

            段 0 r2 (裁定 1・2、2026-09-19) の 2 点:

            1. 読みは `read_bytes()` で、捕捉は `(OSError, UnicodeError)`。
               旧稿は `read_text(encoding="utf-8")` を `except OSError` だけで
               守っていたが、`UnicodeDecodeError` は `ValueError` の
               サブクラスで `OSError` ではない — 第三者が非 UTF-8 バイト列を
               書くと tool が例外を投げ、「error 辞書を返す」という応答契約が
               この 1 経路だけ破れていた (隣の CR3 是正は
               `(OSError, UnicodeError, ...)` を採っており不揃いでもあった)。
               `read_bytes` は decode しないので実際には `UnicodeError` は
               出ないが、比較の前段に decode が戻っても契約が破れないよう
               語彙を CR3 と揃えておく。
            2. 一致判定はバイト列で行う。`read_text` は universal newline
               変換をするので、第三者が `after` と同内容を **CRLF で**書くと
               `current == after` が真になり、守ろうとした「第三者の更新を
               巻き戻さない」が破れる。`lock_config` は
               `write_text(..., encoding="utf-8")` で書き、Linux では
               `os.linesep == "\\n"`・BOM 無しなのでディスク上のバイト列は
               `after.encode("utf-8")` と厳密に一致する (probe 実測)。

            なお `after == before` のときは `lock_config` が書き込みを
            **省く**。その場合ディスクの改行が CRLF なら
            `read_bytes() != after.encode(...)` となり書き戻さないが、
            これは正しい — 何も書いていないのだから戻すものも無く、
            `before` を書けば黙って CRLF を LF に変えてしまう。"""
            path = candidate_dir / "config.yaml"
            try:
                current = path.read_bytes()
            except (OSError, UnicodeError):
                return
            if current == after.encode("utf-8"):
                path.write_text(before, encoding="utf-8")

        relocked, relock_reason = plugin_loader.discover_one_with_reason(
            candidate_dir, name)
        if relocked is None:
            _rollback()
            return {"error": f"loader_rejected_after_lock: {relock_reason}"}
        if relocked.content_hash != new_hash:
            _rollback()
            return {"error": f"lock_hash_mismatch: {new_hash} != "
                             f"{relocked.content_hash}"}
        return {"ok": True, "pins": pins, "changed": after != before,
                "content_hash": new_hash,
                "diff": "".join(difflib.unified_diff(
                    before.splitlines(keepends=True),
                    after.splitlines(keepends=True),
                    fromfile="config.yaml (before)",
                    tofile="config.yaml (after)")),
                "directive": "ロック後に run_plugin_tests と run_backtest を "
                             "再実行してから提出してください "
                             "(テストした artifact == 提出する artifact)"}

    def list_staging() -> dict:
        # opencode E2E m11 実測 (2026-08-30): `_snapshot_src/` (staging_dir
        # 直下に実体化される snapshot) を候補として返すと、モデルは
        # read_staging_file で読もうとして正規形 (先頭 `_` 不可) に必ず
        # 弾かれる。ツールで読めない名前は列挙しない。
        candidates = []
        for d in sorted(p for p in staging_dir.iterdir()
                        if p.is_dir() and not p.is_symlink()
                        and plugin_loader._PLUGIN_NAME_RE.fullmatch(p.name)):
            files = sorted(f.name for f in d.iterdir()
                           if f.is_file() and not f.is_symlink())
            candidates.append({"name": d.name, "files": files})
        return {"candidates": candidates}

    def read_staging_file(name: str, rel: str) -> dict:
        path = _safe_join(staging_dir, name, rel)
        if path is None or not path.is_file():
            return {
                "error": "not found", "fault": FAULT_ARGUMENTS,
                "hint": "staging に無い名前/rel です。list_staging で確認し、"
                        "write_staging_file で先に作成してください",
                "available": staging_names(),
            }
        return {"content": path.read_text(encoding="utf-8")}

    def write_staging_file(name: str, rel: str, content: str) -> dict:
        path = _safe_join(staging_dir, name, rel)
        if path is None:
            return {"error": "invalid name or rel", "fault": FAULT_ARGUMENTS}
        if counters is not None and not counters.reserve_write(budget.max_writes):
            counters.record_terminal_refusal()
            return {"error": "budget exhausted", "budget": "max_writes",
                    "fault": FAULT_BUDGET,
                    "directive": BUDGET_EXHAUSTED_DIRECTIVE}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {"ok": True}

    def deployed_not_found() -> dict:
        return {
            "error": "not found", "fault": FAULT_ARGUMENTS,
            "hint": "deployed plugin が無い名前です。サンプルは "
                    "list_examples / read_example_plugin、作業中の候補は "
                    "list_staging / read_staging_file",
            "available": deployed_names(),
        }

    def read_plugin_source(name: str) -> dict:
        base = _safe_join(source_snapshot_dir, name)
        if base is None or not base.is_dir():
            return deployed_not_found()
        out = {}
        for rel in sorted(_ALLOWED_REL):
            p = base / rel
            if p.is_file():
                out[rel] = p.read_text(encoding="utf-8")
        if not out:
            return deployed_not_found()
        return out

    def list_examples() -> dict:
        examples_dir = source_snapshot_dir / "_examples"
        if not examples_dir.is_dir():
            return {"examples": []}
        examples = sorted(
            d.name for d in examples_dir.iterdir()
            if d.is_dir()
            and plugin_loader._PLUGIN_NAME_RE.fullmatch(d.name))
        return {"examples": examples}

    def read_example_plugin(name: str) -> dict:
        examples_dir = source_snapshot_dir / "_examples"
        base = _safe_join(examples_dir, name)
        if base is not None and base.is_dir():
            out = {}
            for rel in sorted(_ALLOWED_REL):
                p = base / rel
                if p.is_file():
                    out[rel] = p.read_text(encoding="utf-8")
            if out:
                return out
        return {"error": "not found", "fault": FAULT_ARGUMENTS,
                "available": available_names(list_examples()["examples"])}

    def run_plugin_tests(name: str) -> dict:
        base = _safe_join(staging_dir, name)
        if base is None or not base.is_dir():
            return staging_not_found()
        test_file = base / "test_plugin.py"
        if not test_file.is_file() and not test_file.is_symlink():
            return {"error": "not found", "fault": FAULT_ARGUMENTS,
                    "hint": "test_plugin.py がありません。"
                            "write_staging_file で書いてください"}
        try:
            gate_pytest.check_candidate_snapshot(base)
        except (gate_pytest.CandidateSnapshotError, OSError) as exc:
            return {"error": "invalid candidate files", "fault": FAULT_ARGUMENTS,
                    "hint": "候補 dir は plugin.py・config.yaml・test_plugin.py の "
                            f"3 つの通常ファイルにしてください: {exc}"}
        try:
            check_source_preflight(base / "plugin.py")
            check_source_preflight(test_file, extra_allowed=TEST_EXTRA_IMPORT_ROOTS)
        except SourceViolation as exc:
            return source_violation_response(exc)
        if counters is not None:
            meta, _ = plugin_loader.discover_one_with_reason(base, name)
            is_strategy = meta is not None and meta.kind == "strategy"
            rejection = counters.reserve_self_test(
                name, max_runs=budget.max_self_test_runs,
                max_before_backtest=budget.max_self_tests_before_backtest,
                is_strategy=is_strategy)
            if rejection == "max_self_test_runs":
                counters.record_terminal_refusal()
                return {"error": "budget exhausted", "budget": "max_self_test_runs",
                        "fault": FAULT_BUDGET,
                        "directive": BUDGET_EXHAUSTED_DIRECTIVE}
            if rejection == "run_backtest_required_first":
                counters.record_recoverable_refusal(
                    name, "run_backtest_required_first")
                return {"error": "run_backtest_required_first",
                        "fault": FAULT_BUDGET,
                        "directive": RUN_BACKTEST_FIRST_DIRECTIVE}
        # 予約の後に例外で抜けると予約だけ消費して結果が届かないので、どの失敗も
        # 通常の失敗応答にする。時間切れと実行不能は assert 失敗と別の署名にして、
        # directive も実行不能向けにする。例外の文は agent に渡さない。
        ran = False   # pytest が実際に走ったか (時間切れ・起動失敗は False)
        explanation: dict = {}   # passed=False の原因が分かるときの欄
        limit = min(_SELF_TEST_TIMEOUT_SEC, settings.plugin.pytest_timeout_sec)
        gate_settings = settings.model_copy(update={"plugin": settings.plugin.model_copy(
            update={"pytest_timeout_sec": limit})})
        try:
            result = gate_pytest.run_gate_pytest(
                base, settings=gate_settings, worker_dir=work_dir)
        except gate_pytest.CandidateSnapshotError:
            passed, signature = False, NO_TESTS_SIGNATURE
            combined = ("[gate_pytest] candidate files changed after the call "
                        "started — rejecting")
        except (gate_pytest.GateEnvironmentError, OSError,
                subprocess.TimeoutExpired):   # 止めた子を回収できない
            _log.warning("self-test could not be run for %s", name, exc_info=True)
            passed, combined = False, "pytest could not start"
            signature = NO_TESTS_SIGNATURE
            explanation = harness_fault(
                retryable=True,
                next_action="もう一度だけ run_plugin_tests を試し、続くなら "
                            "self-test に頼らず提出か observation にしてください")
        else:
            if result.stop_reason == "timeout":
                # 時間切れは機械の負荷でも起きるので、原因 (fault) は付けない
                passed, signature = False, TIMEOUT_SIGNATURE
                combined = f"pytest timeout ({limit:g}s)"
                if result.hash_changed:
                    combined += "\n[gate_pytest] candidate files changed during the run"
            else:
                ran = result.worker_ready
                combined = result.stdout_tail
                passed = result.passed
                signature = _failure_signature(combined) if not passed else None
                if (not passed and not result.hash_changed
                        and result.stop_reason is None
                        and result.pytest_exit in _CANDIDATE_PYTEST_EXIT_CODES):
                    explanation = {"fault": FAULT_CANDIDATE}
        out = {"passed": passed, "stdout_tail": combined[-2000:], **explanation}
        if counters is None:
            return out
        if ran:
            counters.record_progress(name, "self_test_ran")
        out["remaining_budget"] = {
            "self_tests": max(budget.max_self_test_runs - counters.self_test_runs, 0)}
        consecutive = counters.record_self_test_result(
            name, signature if signature is not None else ("<passed>",))
        if passed or consecutive < budget.self_test_warn_after:
            return out
        failed_nodes = signature[0]
        if signature in (NO_TESTS_SIGNATURE, TIMEOUT_SIGNATURE):
            out["repeated_failure"] = {
                "consecutive": consecutive, "failed_tests": list(failed_nodes),
                "last_values": [],
                "directive": NOT_RUNNABLE_DIRECTIVE.format(n=consecutive)}
            return out
        values = []
        for line in combined.splitlines():
            match = re.match(r"^E\s+(?:AssertionError:\s*)?(assert\s.+)$", line)
            if match:
                values.append(match.group(1))
            if len(values) == 5:
                break
        out["repeated_failure"] = {
            "consecutive": consecutive,
            "failed_tests": [node.rsplit("::", 1)[-1] for node in failed_nodes],
            "last_values": values,
            "directive": REPEATED_FAILURE_DIRECTIVE.format(n=consecutive)}
        return out

    return [
        ToolDef(name="list_staging", description="候補置き場の一覧。",
                parameters={"type": "object", "properties": {}},
                func=list_staging),
        ToolDef(name="read_staging_file", description="候補ファイルを読む。",
                parameters={"type": "object",
                            "properties": {"name": {"type": "string"},
                                          "rel": {"type": "string",
                                                  "enum": sorted(_ALLOWED_REL)}},
                            "required": ["name", "rel"]},
                func=read_staging_file),
        ToolDef(name="write_staging_file", description="候補ファイルを書く。",
                parameters={"type": "object",
                            "properties": {"name": {"type": "string"},
                                          "rel": {"type": "string",
                                                  "enum": sorted(_ALLOWED_REL)},
                                          "content": {"type": "string"}},
                            "required": ["name", "rel", "content"]},
                func=write_staging_file),
        ToolDef(name="read_plugin_source",
                description="承認済み (deployed) plugin の読取専用スナップショットを読む。サンプルは read_example_plugin。",
                parameters={"type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
                func=read_plugin_source),
        ToolDef(name="list_examples", description="サンプル plugin (docs/examples) の一覧。",
                parameters={"type": "object", "properties": {}},
                func=list_examples),
        ToolDef(name="read_example_plugin",
                description="サンプル plugin (docs/examples) を読む。config.yaml の許可キーはここで確認する。",
                parameters={"type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
                func=read_example_plugin),
        ToolDef(name="run_plugin_tests", description="候補の test_plugin.py を回す (参考結果)。実行前に sandbox 検査の違反を返す。",
                parameters={"type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
                func=run_plugin_tests),
        ToolDef(name="list_deployed_plugins",
                description="配備済 (承認済) plugin の一覧。strategy の "
                            "indicators: で依存に書けるのは kind=indicator かつ "
                            "outputs が null でないものだけ。",
                parameters={"type": "object", "properties": {}},
                func=list_deployed_plugins),
        ToolDef(name="lock_staging_deps",
                description="候補の indicators 依存を現在の配備版でロックする "
                            "(config.yaml の pin をハーネスが書く)。提出前に "
                            "必ず実行し、その後 self-test / backtest を再実行する。",
                parameters={"type": "object",
                            "properties": {"name": {"type": "string"}},
                            "required": ["name"]},
                func=lock_staging_deps),
    ]
