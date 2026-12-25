"""CodexRunner の argv/env 組立と fake CLI 契約テスト (設計書 §1.3、§8.1-8)。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from agentic_fx.config import load_settings
from agentic_fx.runners import codex_runner
from agentic_fx.runners.base import Mission
from agentic_fx.runners.codex_runner import CodexRunner
from agentic_fx.tools.registry import ToolRegistry

FAKE_CODEX = Path(__file__).resolve().parent / "fixtures" / "fake_codex.py"
EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example"
SCHEMA = {"type": "object", "properties": {"answer": {"type": "integer"}},
          "required": ["answer"]}


def _mission(**over):
    d = dict(prompt="do the thing", tools=[], output_schema=SCHEMA,
             max_turns=200, timeout_sec=10)
    d.update(over)
    return Mission(**d)


def _runner(tmp_path, *, behavior="success", **over):
    workdir = tmp_path / "wd"
    workdir.mkdir()
    kw = dict(bin_path=Path(sys.executable), model="gpt-5.6-sol",
                  workdir=workdir, provider="chatgpt",
              cli_terminate_grace_sec=0.3, registry=ToolRegistry())
    kw.update(over)
    r = CodexRunner(**kw)
    r._bin_path = FAKE_CODEX
    r.mcp_spool_dir = workdir / "afx-spool" / "spool"
    return r, workdir, behavior


def _run_with_fake_env(runner, mission, behavior, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_BEHAVIOR", behavior)
    orig = runner._build_env
    monkeypatch.setattr(runner, "_build_env",
                        lambda m: {**orig(m), "FAKE_CODEX_BEHAVIOR": behavior})
    return runner.run(mission)


def test_codex_argv_shape_pins_disable_flags(tmp_path):
    """argv pin: `--disable plugins --disable remote_plugin
    --disable recommended_plugins` (probe §5-②: 落とすとカタログ取得で
    RLIMIT_FSIZE=8MB に当たり SIGXFSZ で即死する)。"""
    runner, workdir, _ = _runner(tmp_path)
    argv = runner._build_argv(_mission(), mcp_spool=workdir / "afx-spool" / "spool")
    disables = [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"]
    # code-mode host は tool 呼出しに要る (隔離は path_fd で実行ファイルの隣の host を見つける)
    assert disables == ["plugins", "remote_plugin", "recommended_plugins", "apps"]
    assert "code_mode_host" not in disables


def test_codex_argv_shape_pins_bypass_and_ignore_user_config(tmp_path):
    runner, workdir, _ = _runner(tmp_path)
    argv = runner._build_argv(_mission(), mcp_spool=workdir / "afx-spool" / "spool")
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    assert "--ignore-user-config" in argv
    assert "exec" in argv
    assert "--json" in argv
    assert "-o" in argv
    assert "--output-schema" in argv


def test_codex_argv_does_not_contain_prompt_and_uses_exec_dash(tmp_path):
    """[mission-prompt-in-argv-readable-via-proc] 是正 (設計書 §D):
    `mission.prompt` はもう argv に乗らない (`/proc/<pid>/cmdline` から
    読めなくするため stdin 経由に回す)。codex `exec [PROMPT]` は
    引数無しだと後続要素を PROMPT と誤読しかねないため、`exec` の直後は
    明示の `-` (stdin 読み指定) にする (指揮者の CLI 事前確認)。"""
    mission = _mission()
    runner, workdir, _ = _runner(tmp_path)
    argv = runner._build_argv(mission, mcp_spool=workdir / "afx-spool" / "spool")
    assert mission.prompt not in argv
    exec_idx = argv.index("exec")
    assert argv[exec_idx + 1] == "-"


def test_codex_argv_has_no_llama_swap_provider_config(tmp_path):
    """llama_swap 用 argv を復活させる変異は namespace tools 非互換を再導入
    するため、chatgpt 固定の argv から設定片が消えていることを pin する。"""
    runner, workdir, _ = _runner(tmp_path)
    argv = runner._build_argv(_mission(), mcp_spool=workdir / "afx-spool" / "spool")
    joined = " ".join(argv)
    assert "llamaswap" not in joined


def test_codex_completed_terminal_status(tmp_path, monkeypatch):
    runner, workdir, behavior = _runner(tmp_path)
    result = _run_with_fake_env(runner, _mission(), behavior, monkeypatch)
    assert result.status == "completed"
    assert result.output == {"answer": 4}


def test_codex_fenced_output_in_o_file_is_recovered(tmp_path, monkeypatch):
    """probe P1②: llama-swap 経由ではフェンス付きで返ることが多い。"""
    runner, workdir, behavior = _runner(tmp_path, behavior="fenced_output")
    result = _run_with_fake_env(runner, _mission(), behavior, monkeypatch)
    assert result.status == "completed"
    assert result.output == {"answer": 4}


def test_codex_schema_mismatch_is_failed(tmp_path, monkeypatch):
    runner, workdir, behavior = _runner(tmp_path, behavior="schema_mismatch")
    result = _run_with_fake_env(runner, _mission(), behavior, monkeypatch)
    assert result.status == "failed"


def test_codex_missing_output_file_is_failed(tmp_path, monkeypatch):
    runner, workdir, behavior = _runner(tmp_path, behavior="missing_output_file")
    result = _run_with_fake_env(runner, _mission(), behavior, monkeypatch)
    assert result.status == "failed"


def test_codex_stdin_prompt_hook_returns_mission_prompt(tmp_path):
    """設計書 §D: `_stdin_prompt` が `mission.prompt` を返す。"""
    mission = _mission()
    runner, workdir, _ = _runner(tmp_path)
    assert runner._stdin_prompt(mission) == mission.prompt


def test_codex_run_writes_prompt_file_0600_and_feeds_stdin(tmp_path, monkeypatch):
    """設計書 §D pin: `workdir/prompt.txt` が 0600 で書かれ、内容が
    `mission.prompt` と一致し、CLI の stdin fd がそのファイルを指す。"""
    import stat as _stat
    import subprocess

    runner, workdir, behavior = _runner(tmp_path)
    mission = _mission()

    captured: dict = {}
    real_popen = subprocess.Popen

    def spying_popen(*a, **kw):
        stdin_fd = kw.get("stdin")
        if isinstance(stdin_fd, int) and stdin_fd >= 0:
            captured["stdin_target"] = os.readlink(f"/proc/self/fd/{stdin_fd}")
        return real_popen(*a, **kw)

    runner._popen = spying_popen
    result = _run_with_fake_env(runner, mission, behavior, monkeypatch)
    assert result.status == "completed"

    prompt_path = workdir / "prompt.txt"
    assert prompt_path.is_file()
    assert prompt_path.read_text(encoding="utf-8") == mission.prompt
    mode = _stat.S_IMODE(prompt_path.stat().st_mode)
    assert mode == 0o600, f"prompt.txt のパーミッションが 0600 でない: {oct(mode)}"
    assert captured.get("stdin_target") == str(prompt_path)


def test_codex_argv_shape_has_no_extra_elements(tmp_path):
    """ローカル approval-quality 1 周目 #D3 (2026-09-12): codex 側の argv に
    要素数チェックが無く、未知フラグを 1 つ足す変異が SURVIVED だった
    (claude 側は `len(argv) == 20` で守られている)。要素数を pin する。"""
    runner, workdir, _ = _runner(tmp_path)
    argv = runner._build_argv(_mission(), mcp_spool=workdir / "afx-spool" / "spool")
    assert len(argv) == 24, argv


def test_codex_run_closes_stdin_fd_after_popen(tmp_path, monkeypatch):
    """ローカル approval-quality 1 周目 #D2 (2026-09-12): `prompt.txt` を開いた
    fd は `Popen` 後に close する (`try/finally`)。既存テストは Popen 時点の
    stdin しか見ておらず、`finally: os.close(stdin_r)` ごと落とす fd リーク
    変異が SURVIVED だった。`run()` 後にその fd が prompt.txt を指していない
    ことを確認する (閉じていれば readlink が失敗、再利用なら別を指す)。"""
    import subprocess

    runner, workdir, behavior = _runner(tmp_path)
    mission = _mission()

    captured: dict = {}
    real_popen = subprocess.Popen

    def spying_popen(*a, **kw):
        stdin_fd = kw.get("stdin")
        if isinstance(stdin_fd, int) and stdin_fd >= 0:
            captured["stdin_fd"] = stdin_fd
            captured["stdin_target"] = os.readlink(f"/proc/self/fd/{stdin_fd}")
        return real_popen(*a, **kw)

    runner._popen = spying_popen
    result = _run_with_fake_env(runner, mission, behavior, monkeypatch)
    assert result.status == "completed"

    prompt_path = workdir / "prompt.txt"
    assert captured.get("stdin_target") == str(prompt_path)
    fd = captured["stdin_fd"]
    try:
        still = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        still = None          # close 済み (期待どおり)
    assert still != str(prompt_path), (
        f"stdin fd {fd} が run() 後も prompt.txt を指している (fd リーク)")


def test_codex_max_turns_is_ignored_docstring_and_semantics(tmp_path):
    """§1.5: Codex は max_turns 到達不能。docstring に明記し、
    `_max_turns_semantics()` は `"ignored"`。"""
    runner, workdir, _ = _runner(tmp_path)
    assert runner._max_turns_semantics() == "ignored"
    assert "max_turns" in (CodexRunner.__doc__ or "")


def test_codex_argv_does_not_pass_max_turns_flag(tmp_path):
    """codex CLI に `--max-turns` 相当の引数を渡さない (無い、または渡しても
    無視されると docstring に書いてあるだけでは不十分 — argv に含めないこと
    を pin する)。"""
    runner, workdir, _ = _runner(tmp_path)
    argv = runner._build_argv(_mission(max_turns=1), mcp_spool=workdir / "afx-spool" / "spool")
    assert "--max-turns" not in argv


_CODEX_ENV_ALLOWLIST = {
    "PATH", "HOME", "TMPDIR", "CODEX_HOME", "PYTHONPATH", "PYTHONSAFEPATH",
    # launcher.py (`os.execv` 経由の 2 段目) の CPython 起動時ロケール強制
    # (PEP 538) がこの環境では `LC_CTYPE=C.UTF-8` を自動注入する。`_build_env`
    # が渡す 6 キーには含まれないが、launcher ホップ自体の副作用でありシークレ
    # ットではないため許容する (実測: `Popen(env={"PATH":...})` だけでも
    # 同じ注入が再現する — `_build_env` の変異ではない)。
    "LC_CTYPE",
}


def test_codex_child_env_excludes_parent_secrets_and_matches_allowlist(tmp_path, monkeypatch):
    """§7.1-2: 「全 spawn の env に `*_API_KEY` が無い」を、鍵が実在する
    親 env から fake CLI を実際に起動して観測する (`observed_env.json`)。
    `_build_env()` の戻り値だけを見る検査は、pytest プロセスの env に
    そもそも鍵が無いため「無いものが無い」を assert するだけで空振りする。
    behavior="success" (既定) を使うため `_run_with_fake_env` は使わない —
    それは `FAKE_CODEX_BEHAVIOR` キーを env に載せてしまい、この allowlist
    照合を汚染する (m3 参照)。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-sentinel")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-sentinel")
    monkeypatch.setenv("TWELVEDATA_API_KEY", "td-sentinel")
    runner, workdir, _ = _runner(tmp_path)
    runner.run(_mission())
    observed = json.loads((workdir / "observed_env.json").read_text())
    assert not any("API_KEY" in k for k in observed)
    assert set(observed) == _CODEX_ENV_ALLOWLIST
    # #36 (`verified-round1.md` 1-B): キー名集合の一致だけでは PATH/TMPDIR/
    # PYTHONPATH/PYTHONSAFEPATH の**値**が未 pin (CODEX_HOME/HOME は
    # 別テストが値まで見る)。
    assert observed["PATH"] == "/usr/bin:/bin"
    assert observed["TMPDIR"] == str(workdir / "tmp")
    assert observed["PYTHONPATH"] == ""
    assert observed["PYTHONSAFEPATH"] == "1"


def test_codex_env_has_no_openai_api_key(tmp_path, monkeypatch):
    """親 (pytest) 側に鍵を置いてから検査する — 置かないと「無いものが無い」
    を assert するだけで `_build_env` が親を継承する変異を捕まえられず
    空振りする (検収 B1)。"""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-sentinel")
    runner, workdir, _ = _runner(tmp_path)
    env = runner._build_env(_mission())
    assert "OPENAI_API_KEY" not in env


def test_codex_env_uses_codex_home_scratch(tmp_path):
    runner, workdir, _ = _runner(tmp_path)
    env = runner._build_env(_mission())
    assert env["CODEX_HOME"] == str(workdir / "cfg")
    assert env["HOME"] == str(workdir / "home")


def test_codex_output_comes_from_o_file_not_stdout(tmp_path, monkeypatch):
    """M7 追加テスト: -o ファイルからのみ出力を読む。stdout は別の値を含む
    (fake がここを検証するため、behavior を追加)。"""
    runner, workdir, _ = _runner(tmp_path)
    # fake がこの behavior をサポートするように拡張
    # ここでは behavior="success" のままだが、fake は常に answer:4 を -o に書く
    # (stdout にはイベント行のみ、answer キーなし)
    result = _run_with_fake_env(runner, _mission(), "success", monkeypatch)
    assert result.output == {"answer": 4}


def test_trade_backend_codex_rejected_by_settings_validator():
    """§1.3: `runner.trade.backend=codex` は Settings の validator で拒否
    (`ValueError`) — codex は shell を外せない。"""
    from pydantic import ValidationError
    settings = load_settings(EXAMPLE)
    raw = settings.model_dump()
    raw["runner"]["trade"]["backend"] = "codex"
    from agentic_fx.config import Settings
    with pytest.raises(ValidationError, match="codex"):
        Settings(**raw)


def test_codex_refuses_to_start_without_mcp_spool(tmp_path):
    """MCP の spool directory が渡されていなければ CLI を起動しない。"""
    runner, workdir, _ = _runner(tmp_path)
    runner.mcp_spool_dir = None
    with pytest.raises(RuntimeError, match="MCP spool"):
        runner.run(_mission())
    assert not (workdir / "output.txt").exists()


def test_codex_nonzero_exit_reason_carries_the_stdout_error(tmp_path, monkeypatch):
    runner, workdir, _ = _runner(tmp_path)
    result = _run_with_fake_env(runner, _mission(), "turn_failed_exit", monkeypatch)
    assert result.status == "failed"
    assert result.reason == ("cli error (rc=1): workspace routing discovery failed"
                             " | codex: stderr line")
    assert result.failure_class is None


def test_codex_missing_output_reason_carries_the_stdout_error(tmp_path, monkeypatch):
    """先頭の句は読む側が前方一致で分類するので残す。"""
    runner, workdir, _ = _runner(tmp_path)
    result = _run_with_fake_env(
        runner, _mission(), "turn_failed_no_output", monkeypatch)
    assert result.status == "failed"
    assert result.reason == ("no output recovered from cli; cli error (rc=0): "
                             "workspace routing discovery failed | codex: stderr line")


def test_codex_turn_failed_with_recovered_output_is_completed(tmp_path, monkeypatch):
    runner, workdir, _ = _runner(tmp_path)
    result = _run_with_fake_env(
        runner, _mission(), "turn_failed_then_output", monkeypatch)
    assert result.status == "completed"
    assert result.output == {"answer": 4}
    assert result.reason is None


def test_codex_reason_without_stdout_error_is_unchanged(tmp_path, monkeypatch):
    runner, workdir, _ = _runner(tmp_path)
    result = _run_with_fake_env(runner, _mission(), "nonzero_exit", monkeypatch)
    assert result.reason == "HTTP-like CLI exit rc=1: codex: fatal error"


def _turn_failed(message):
    return json.dumps({"type": "turn.failed", "error": {"message": message}})


def _error(message):
    return json.dumps({"type": "error", "message": message})


@pytest.mark.parametrize("lines, expected", [
    ([], None),
    ([_turn_failed("old"), _turn_failed("new")], "new"),
    ([_turn_failed("turn"), _error("later error")], "turn"),
    ([_error("old"), _error("new")], "new"),
    ([_error("only")], "only"),
    ([json.dumps({"type": "item.completed", "message": "not an error"})], None),
])
def test_codex_failure_message_prefers_the_last_turn_failed(tmp_path, lines, expected):
    runner, _, _ = _runner(tmp_path)
    assert runner._extract_failure_message(lines) == expected


@pytest.mark.parametrize("position", ["after", "before"])
def test_codex_failure_message_skips_a_huge_line_without_parsing_it(
        tmp_path, monkeypatch, position):
    runner, _, _ = _runner(tmp_path)
    huge = json.dumps({"type": "item.completed",
                       "item": {"text": "x" * (64 * 1024)}})
    lines = [_turn_failed("real"), huge]
    if position == "before":
        lines.reverse()
    parsed: list[int] = []
    real = json.loads

    def spy(text, *args, **kwargs):
        parsed.append(len(text))
        return real(text, *args, **kwargs)

    monkeypatch.setattr(codex_runner.json, "loads", spy)

    assert runner._extract_failure_message(lines) == "real"
    assert all(n <= 64 * 1024 for n in parsed)


def test_codex_failure_message_reads_a_line_just_under_the_limit(tmp_path):
    runner, _, _ = _runner(tmp_path)
    line = _turn_failed("y" * (64 * 1024 - 200))
    assert len(line) <= 64 * 1024
    assert runner._extract_failure_message([line]) == "y" * (64 * 1024 - 200)


@pytest.mark.parametrize("broken", [
    "not json",
    "",
    '{"type":"turn.failed","error":{"message":"cut of',
    "[1, 2]",
    '"turn.failed"',
    "null",
    "7",
    "[" * 100_000,
    '{"type":"turn.failed"}',
    '{"type":"turn.failed","error":"text"}',
    '{"type":"turn.failed","error":null}',
    '{"type":"turn.failed","error":["x"]}',
    '{"type":"turn.failed","error":{"message":null}}',
    '{"type":"turn.failed","error":{"message":{"a":1}}}',
    '{"type":"turn.failed","error":{"message":"  "}}',
    '{"type":"error","message":7}',
    '{"type":"error","message":""}',
])
def test_codex_failure_message_skips_unusable_lines(tmp_path, broken):
    runner, _, _ = _runner(tmp_path)
    assert runner._extract_failure_message([broken]) is None
    assert runner._extract_failure_message([_turn_failed("real"), broken]) == "real"
    assert runner._extract_failure_message([_error("real"), broken]) == "real"
