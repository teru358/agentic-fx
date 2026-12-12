from datetime import datetime, timezone
import os
import subprocess
import sys
from unittest.mock import patch

import httpx
import pytest
import yaml

from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.entry import main as entry_main
from agentic_fx.service import ensure_initialized, run_init
from agentic_fx.setup.checks import CheckReason, CheckResult
from agentic_fx.setup.settings_edit import atomic_write_settings
from agentic_fx.setup.settings_migrate import CURRENT_SCHEMA_VERSION
from agentic_fx.store import news_sources
from agentic_fx.store.db import connect
from agentic_fx.store.setup_marker import setup_marker_present
from agentic_fx.store.setup_record import read_setup_record
from agentic_fx.store.state import StateStore


def _example(root):
    (root / "config").mkdir(parents=True)
    src = open("config/settings.yaml.example", encoding="utf-8").read()
    (root / "config" / "settings.yaml.example").write_text(src)


def _tree_bytes(root):
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }


def _settings(root, **datafeed):
    """example を元に settings.yaml を先に置く (init は既存を上書きしない)。

    価格ソースの構成をテスト毎に変えるために使う。
    """
    raw = yaml.safe_load(
        (root / "config" / "settings.yaml.example").read_text(encoding="utf-8"))
    for key, value in datafeed.items():
        raw["datafeed"][key] = value
    if "primary" in datafeed:
        raw["plugin"].pop("producer_source", None)
    (root / "config" / "settings.yaml").write_text(
        yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")


@pytest.fixture(autouse=True)
def mock_price_check():
    """既定で価格ソース確認をモックする — テストは外部アクセスしない (§9)。

    init は実ネットワークを叩く healthcheck を含むため、モックしないと
    既存テスト (init_creates_everything 等) が本物の yfinance を呼ぶ。
    本物の PriceProvider を通したいテストは `real_price_provider` を要求する。
    """
    with patch("agentic_fx.service.PriceProvider") as mock:
        mock.return_value.healthcheck.return_value = "yfinance"
        yield mock


@pytest.fixture(autouse=True)
def mock_llama_swap_check():
    """既定で llama-swap 接続確認をモックする (上書き 2)。

    `_check_llama_swap` 自体を patch する — mock 漏れで timeout=120 の
    実待ちが混入するのを防ぐ。挙動そのものを検証するテストは
    tests/test_service_app.py 側に置く。
    """
    result = CheckResult("llama_swap", "unverified", CheckReason.CONNECT_ERROR,
                         datetime.now(timezone.utc))
    with patch("agentic_fx.service._check_llama_swap") as mock, \
         patch("agentic_fx.service.check_llama_swap", return_value=result):
        yield mock


@pytest.fixture
def real_price_provider(mock_price_check):
    """autouse のモックの上に本物のクラスを被せる (opt-in)。"""
    from agentic_fx.datafeed.price_provider import PriceProvider
    with patch("agentic_fx.service.PriceProvider", PriceProvider) as real:
        yield real


def test_guard_blocks_before_init(tmp_path):
    _example(tmp_path)
    with pytest.raises(SystemExit) as e:
        ensure_initialized(tmp_path)
    assert e.value.code == 2


def test_init_creates_everything(tmp_path, mock_llama_swap_check):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    assert (tmp_path / "config" / "settings.yaml").exists()
    assert (tmp_path / "data" / "agentic.db").exists()
    conn = connect(tmp_path / "data" / "agentic.db")
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "orders" in tables
    state = StateStore(tmp_path / "data" / "state" / "app_state.json").load()
    assert state.initialized is True
    act = (tmp_path / "logs" / "activity.log").read_text(encoding="utf-8")
    assert "init_completed" in act
    ensure_initialized(tmp_path)  # ガード通過 (例外なし)
    # W4: run_init が _check_llama_swap を実際に呼んでいることの配線 assert
    # (呼び出し行を削除しても全テスト緑という実測ギャップを閉じる。
    # ensure_initialized は _check_llama_swap を経由しないので call_count は
    # run_init の 1 回分のみ)
    mock_llama_swap_check.assert_called_once()


def test_init_is_idempotent(tmp_path):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    marker = tmp_path / "config" / "settings.yaml"
    marker.write_text(marker.read_text() + "\n# user edit\n")
    assert run_init(tmp_path) == 0
    assert "# user edit" in marker.read_text()  # 既存 settings.yaml を上書きしない


def test_reinit_keeps_the_kill_switch_latched(tmp_path):
    _example(tmp_path)
    run_init(tmp_path)
    store = StateStore(tmp_path / "data" / "state" / "app_state.json")
    store.update(kill_switch_latched=True)
    run_init(tmp_path)
    s = store.load()
    assert s.kill_switch_latched is True
    assert s.initialized is True


def test_entry_init_subcommand(tmp_path, monkeypatch):
    _example(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert entry_main(["init", "--non-interactive"]) == 0


def test_entry_init_without_the_flag_refuses_when_stdin_is_not_a_terminal(
        tmp_path, monkeypatch, capsys):
    _example(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert entry_main(["init"]) == 2
    err = capsys.readouterr().err
    assert "--non-interactive" in err
    assert not (tmp_path / "data").exists()


def test_init_writes_a_valid_non_interactive_confirmation_record(tmp_path):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    saved = read_setup_record(tmp_path)
    assert saved.state == "ok"
    assert saved.record.data["mode"] == "non-interactive"
    assert saved.record.data["price"]["result"] == "ok"
    assert saved.record.data["llm_trade"]["result"] == "unverified"
    assert saved.record.data["llm_improve"]["result"] == "unverified"


def _record_with_daemon(root, value):
    saved = read_setup_record(root)
    data = dict(saved.record.data)
    data["daemon"] = value
    from agentic_fx.store.setup_record import SetupRecord, write_setup_record
    write_setup_record(root, SetupRecord(data))


@pytest.mark.parametrize("value", [True, False])
def test_a_second_non_interactive_init_keeps_the_recorded_start_choice(tmp_path, value):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    _record_with_daemon(tmp_path, value)
    assert run_init(tmp_path) == 0
    assert read_setup_record(tmp_path).record.data["daemon"] is value


def test_a_non_interactive_init_without_a_record_leaves_the_start_choice_out(tmp_path):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    assert "daemon" not in read_setup_record(tmp_path).record.data


@pytest.mark.parametrize("content", ["{not json", '{"version": 1, "daemon": true}'])
def test_a_non_interactive_init_over_an_unreadable_record_leaves_the_start_choice_out(
        tmp_path, content):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    path = tmp_path / "data" / "state" / "setup.json"
    path.write_text(content, encoding="utf-8")
    assert run_init(tmp_path) == 0
    assert "daemon" not in read_setup_record(tmp_path).record.data


def test_init_removes_its_marker_after_a_successful_commit(tmp_path):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    assert not setup_marker_present(tmp_path)


def test_init_leaves_marker_when_a_commit_step_fails(tmp_path, monkeypatch):
    _example(tmp_path)
    monkeypatch.setattr("agentic_fx.service.init_db",
                        lambda _conn, *, root: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        run_init(tmp_path)
    assert setup_marker_present(tmp_path)


def test_init_config_file_is_validated_and_installed_when_settings_are_absent(tmp_path):
    _example(tmp_path)
    source = tmp_path / "provided.yaml"
    source.write_text((tmp_path / "config" / "settings.yaml.example").read_text(),
                      encoding="utf-8")
    assert run_init(tmp_path, config_file=source) == 0
    assert (tmp_path / "config" / "settings.yaml").read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_init_installs_the_validated_config_snapshot_when_source_changes(tmp_path, monkeypatch):
    _example(tmp_path)
    source = tmp_path / "provided.yaml"
    expected = (tmp_path / "config" / "settings.yaml.example").read_bytes()
    source.write_bytes(expected)
    real_write = atomic_write_settings

    def write_after_source_changes(path, text):
        source.write_text("schema_version: 0\n", encoding="utf-8")
        real_write(path, text)

    monkeypatch.setattr("agentic_fx.service.atomic_write_settings", write_after_source_changes)
    assert run_init(tmp_path, config_file=source) == 0
    assert (tmp_path / "config" / "settings.yaml").read_bytes() == expected


def test_init_config_file_does_not_overwrite_existing_settings(tmp_path):
    _example(tmp_path)
    existing = tmp_path / "config" / "settings.yaml"
    existing.write_text("keep\n", encoding="utf-8")
    source = tmp_path / "provided.yaml"
    source.write_text((tmp_path / "config" / "settings.yaml.example").read_text(),
                      encoding="utf-8")
    assert run_init(tmp_path, config_file=source) == 1
    assert existing.read_text(encoding="utf-8") == "keep\n"


def test_init_config_file_must_pass_settings_validation(tmp_path):
    _example(tmp_path)
    source = tmp_path / "provided.yaml"
    source.write_text(f"schema_version: {CURRENT_SCHEMA_VERSION}\npairs: []\n", encoding="utf-8")
    assert run_init(tmp_path, config_file=source) == 1
    assert not (tmp_path / "config" / "settings.yaml").exists()


def test_init_does_not_migrate_an_older_settings_schema(tmp_path, capsys):
    _example(tmp_path)
    target = tmp_path / "config" / "settings.yaml"
    target.write_text((tmp_path / "config" / "settings.yaml.example").read_text().replace(
        f"schema_version: {CURRENT_SCHEMA_VERSION}",
        f"schema_version: {CURRENT_SCHEMA_VERSION - 1}"), encoding="utf-8")
    before = target.read_text(encoding="utf-8")
    assert run_init(tmp_path) == 1
    assert target.read_text(encoding="utf-8") == before
    assert "`afx init` (対話) で移行します" in capsys.readouterr().err


@pytest.mark.parametrize("use_config", [False, True])
def test_init_rejects_newer_schema_without_writing_files(tmp_path, capsys, use_config):
    _example(tmp_path)
    newer = (tmp_path / "config" / "settings.yaml.example").read_text(
        encoding="utf-8").replace(f"schema_version: {CURRENT_SCHEMA_VERSION}",
                                 f"schema_version: {CURRENT_SCHEMA_VERSION + 1}")
    if use_config:
        source = tmp_path / "provided.yaml"
        source.write_text(newer, encoding="utf-8")
        args = {"config_file": source}
    else:
        (tmp_path / "config" / "settings.yaml").write_text(newer, encoding="utf-8")
        args = {}
    before = _tree_bytes(tmp_path)
    assert run_init(tmp_path, **args) == 1
    assert _tree_bytes(tmp_path) == before
    assert "afx を更新してください" in capsys.readouterr().err


def test_init_rejects_a_running_instance_without_committing_any_setup_files(tmp_path):
    _example(tmp_path)
    code = (
        "from agentic_fx.store.instance_lock import acquire_instance_lock\n"
        "from pathlib import Path\n"
        "import sys\n"
        "lock = acquire_instance_lock(Path(sys.argv[1]) / 'data')\n"
        "print('ready', flush=True)\n"
        "sys.stdin.read()\n"
        "lock.close()\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True)
    try:
        assert child.stdout.readline() == "ready\n"
        assert run_init(tmp_path) == 2
        assert not (tmp_path / "config" / "settings.yaml").exists()
        assert not (tmp_path / "data" / "agentic.db").exists()
        assert not setup_marker_present(tmp_path)
    finally:
        child.stdin.close()
        assert child.wait(timeout=30) == 0


def test_entry_default_requires_init(tmp_path, monkeypatch):
    _example(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AFX_ROOT", str(tmp_path))
    with pytest.raises(SystemExit) as e:
        entry_main([])
    assert e.value.code == 2


def test_init_without_example_returns_2_without_creating_files(tmp_path, capsys):
    """example が無いときの失敗経路 (戻り値 2) を固定する。

    変異テストで、この `return 1` を `return 0` にしても全テストが通って
    しまう (未ピン) ことが判明したため追加。
    """
    before = _tree_bytes(tmp_path)
    assert run_init(tmp_path) == 2
    assert _tree_bytes(tmp_path) == before
    assert "settings.yaml.example" in capsys.readouterr().err
    with pytest.raises(SystemExit):     # 初期化済みにはならない
        ensure_initialized(tmp_path)


def test_init_in_an_empty_directory_creates_nothing(tmp_path):
    before = _tree_bytes(tmp_path)
    assert run_init(tmp_path) == 2
    assert _tree_bytes(tmp_path) == before


def test_init_records_independent_trade_and_improve_backend_checks(tmp_path):
    _example(tmp_path)
    source = tmp_path / "config" / "settings.yaml.example"
    source.write_text(source.read_text(encoding="utf-8").replace(
        "improve: {backend: local, model: qwen3-coder-30b-a3b-instruct}",
        "improve: {backend: claude, model: improve-model}"), encoding="utf-8")
    local_models = []
    cli_backends = []

    def check_local(_base_url, model, **_kwargs):
        local_models.append(model)
        return CheckResult("llama_swap", "ok", None, datetime.now(timezone.utc))

    def check_cli(backend, *_args, **_kwargs):
        cli_backends.append(backend)
        return CheckResult("cli_backend", "unverified", CheckReason.BIN_NOT_FOUND,
                           datetime.now(timezone.utc), {"backend": backend})

    with patch("agentic_fx.service.check_llama_swap", check_local), \
         patch("agentic_fx.service.check_cli_backend", check_cli):
        assert run_init(tmp_path) == 0
    saved = read_setup_record(tmp_path).record.data
    assert local_models == ["qwen3.6-35b-a3b_Q4"]
    assert cli_backends == ["claude"]
    assert saved["llm_trade"]["result"] == "ok"
    assert saved["llm_improve"] == {
        "result": "unverified", "at": saved["llm_improve"]["at"],
        "reason_code": "bin_not_found",
    }


# ---- 価格ソース接続確認 (ニュース源は登録しない) ----------------------------


def test_init_registers_no_news_sources_and_checks_price(tmp_path, capsys,
                                                         mock_price_check):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    conn = connect(tmp_path / "data" / "agentic.db")
    assert news_sources.list_all(conn) == []
    out = capsys.readouterr().out
    assert "価格ソース OK (USDJPY, source=yfinance)" in out
    assert "ニュースソース" not in out
    # 確認するのは設定の先頭ペア (プラン 5 の fail closed と同じ対象)
    mock_price_check.return_value.healthcheck.assert_called_once_with("USDJPY")


def test_init_price_check_constructor_args(tmp_path, mock_price_check):
    """`run_init` が PriceProvider を**正しい接続・設定・時計で構築している**
    ことを固定する。

    裏取り実測 (codex 指摘 1): 直上の
    `healthcheck.assert_called_once_with("USDJPY")` は「呼んでいるか」しか
    見ないため、構築引数の誤配線は全 1892 テスト緑のまま生存する
    (実測: `conn` を `sqlite3.connect(":memory:")` に差し替える変異、
    `clock` を `FixedClock(1970)` に差し替える変異が共に生存)。
    E2E (`tests/datafeed/test_cache_fallback_e2e.py`) は `run_init` の
    PriceProvider を MagicMock で置換するため、構造的にここを観測できない。
    既存の `_check_llama_swap` 配線ピン (91-94 行) の欠けた兄弟にあたる。
    """
    from agentic_fx.core.contracts import SystemClock
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    conn_arg, settings_arg, clock_arg = mock_price_check.call_args.args
    files = [row[2] for row in conn_arg.execute("PRAGMA database_list")]
    assert str(tmp_path / "data" / "agentic.db") in files
    assert settings_arg.pairs == ["USDJPY"]
    assert isinstance(clock_arg, SystemClock)


def test_init_leaves_registered_sources_untouched_including_disabled_ones(tmp_path, capsys):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    conn = connect(tmp_path / "data" / "agentic.db")
    news_sources.add(conn, name="kept-on", fetcher="feed", url="https://example.invalid/on",
                     added_by="user", now=datetime(2026, 10, 1, tzinfo=timezone.utc), enabled=True)
    news_sources.add(conn, name="kept-off", fetcher="feed", url="https://example.invalid/off",
                     added_by="user", now=datetime(2026, 10, 1, tzinfo=timezone.utc), enabled=False)
    before = news_sources.list_all(conn)
    conn.close()
    capsys.readouterr()
    assert run_init(tmp_path) == 0
    conn = connect(tmp_path / "data" / "agentic.db")
    assert news_sources.list_all(conn) == before
    assert [row["enabled"] for row in before] == [1, 0]
    assert "ニュースソース" not in capsys.readouterr().out


def test_init_survives_price_check_failure(tmp_path, capsys, mock_price_check):
    """オフライン等で価格ソースが全滅しても init は完了する (警告のみ)。"""
    _example(tmp_path)
    mock_price_check.return_value.healthcheck.side_effect = \
        DataUnhealthy("all down")
    assert run_init(tmp_path) == 0
    out = capsys.readouterr().out
    assert "警告" in out and "all down" in out
    # 警告で終わっても初期化自体は完了していること (次回起動でガードに落ちない)
    state = StateStore(tmp_path / "data" / "state" / "app_state.json").load()
    assert state.initialized is True
    ensure_initialized(tmp_path)


def test_init_completes_offline_with_unreachable_bridge(tmp_path, capsys,
                                                        real_price_provider):
    """**本物の** PriceProvider で、実際に到達不能なソースを叩いて完了すること。

    モックではなく閉じたローカルポートへ実接続する (外部ホストには触れない)。
    httpx.ConnectError がソース層から上がる経路を実際に通し、
    「オフラインでも init が完了する」を経路ごと確かめる。
    """
    _example(tmp_path)
    _settings(tmp_path, yfinance={"enabled": False},
              twelvedata={"enabled": False},
              mt5={"enabled": True, "bridge_url": "http://127.0.0.1:1"},
              primary="mt5")
    assert run_init(tmp_path) == 0
    out = capsys.readouterr().out
    assert "警告" in out
    # ネットワーク層の例外が実際に通った証跡 (モックした風ではないこと)
    assert "mt5: ConnectError" in out
    ensure_initialized(tmp_path)


def test_init_completes_when_every_source_refuses(tmp_path, capsys,
                                                  monkeypatch,
                                                  real_price_provider):
    """3 ソースすべてが接続エラーでも完了する (yfinance 分岐も含めて網羅)。"""
    monkeypatch.setenv("TWELVEDATA_API_KEY", "k")
    _example(tmp_path)
    _settings(tmp_path, primary="yfinance", yfinance={"enabled": True},
              twelvedata={"enabled": True},
              mt5={"enabled": True, "bridge_url": "http://127.0.0.1:1"})
    err = httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=err), \
         patch("agentic_fx.datafeed.price_provider.sources.td_quote",
               side_effect=err), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=OSError("network is unreachable")):
        assert run_init(tmp_path) == 0
    out = capsys.readouterr().out
    assert "警告" in out
    # 通常 reader は primary だけを読む。非 primary の失敗を警告に混ぜない。
    assert "yfinance" in out
    assert "mt5" not in out and "twelvedata" not in out


def test_init_price_warning_does_not_leak_api_key(tmp_path, capsys, monkeypatch,
                                                  real_price_provider):
    """**標準出力**に API キーが出ないこと。

    init の出力は人が見てコピペする場所であり、技術ログより漏洩の帰結が重い。
    price_provider 側の抑止 (_safe_error) が init の print 経路まで届いて
    いることを、TD の 401 を実際に起こして確かめる。
    """
    monkeypatch.setenv("TWELVEDATA_API_KEY", "SECRET_KEY_123")
    _example(tmp_path)
    _settings(tmp_path, yfinance={"enabled": False},
              twelvedata={"enabled": True}, mt5={"enabled": False},
              primary="twelvedata")
    url = ("https://api.twelvedata.com/quote"
           "?symbol=USD%2FJPY&apikey=SECRET_KEY_123")
    req = httpx.Request("GET", url)
    err = httpx.HTTPStatusError(
        f"Client error '401 Unauthorized' for url '{url}'",
        request=req, response=httpx.Response(401, request=req))
    with patch("agentic_fx.datafeed.price_provider.sources.td_quote",
               side_effect=err):
        assert run_init(tmp_path) == 0
    cap = capsys.readouterr()
    assert "SECRET_KEY_123" not in cap.out and "SECRET_KEY_123" not in cap.err
    assert "api.twelvedata.com" not in cap.out   # URL ごと出さない
    assert "401" in cap.out                      # 診断情報は残す
    # 技術ログ側も同じ (logging_setup は propagate=False なのでファイルを見る)
    log = (tmp_path / "logs" / "agentic.log").read_text(encoding="utf-8")
    assert "SECRET_KEY_123" not in log


def test_init_warning_redacts_secrets_in_the_exception_itself(tmp_path, capsys,
                                                              mock_price_check):
    """多層防御: DataUnhealthy のメッセージ自体に秘密が載っていても伏字にする。

    現状 price_provider 側で抑止済みだが、そこに依存すると抑止層が 1 枚に
    なる (将来のソース追加や、_safe_error を通さない DataUnhealthy 送出で
    無音の穴が開く)。init の print 側でも通していることを固定する。
    """
    _example(tmp_path)
    mock_price_check.return_value.healthcheck.side_effect = DataUnhealthy(
        "boom while calling https://api.twelvedata.com/quote"
        "?apikey=SECRET_KEY_123")
    assert run_init(tmp_path) == 0
    out = capsys.readouterr().out
    assert "SECRET_KEY_123" not in out
    assert "boom" in out                # 診断情報は落とさない


def test_init_does_not_swallow_unexpected_errors(tmp_path, mock_price_check):
    """DataUnhealthy 以外は握り潰さない (init を「常に成功する」コマンドにしない)。

    実装バグや設定ミスまで警告に落とすと init の意味が無くなる。
    かつ healthcheck は state 更新の前に走るので、落ちた場合は
    **未初期化のまま**残り、起動ガードが引き続き止める。
    """
    _example(tmp_path)
    mock_price_check.return_value.healthcheck.side_effect = \
        TypeError("bug in provider")
    with pytest.raises(TypeError):
        run_init(tmp_path)
    with pytest.raises(SystemExit) as e:
        ensure_initialized(tmp_path)
    assert e.value.code == 2


# ---- stdin 非 TTY での daemon fallback の通知 --------------------------------


def _run_entry(tmp_path, monkeypatch, argv, isatty):
    _example(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: isatty)
    seen = []
    monkeypatch.setattr("agentic_fx.service.run_service",
                        lambda root, daemon: seen.append(daemon) or 0)
    assert entry_main(argv) == 0
    return seen


def test_entry_non_tty_without_flag_falls_back_to_daemon_with_notice(
        tmp_path, monkeypatch, capsys):
    seen = _run_entry(tmp_path, monkeypatch, [], isatty=False)
    assert seen == [True]
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1
    assert "daemon" in err and "--daemon" in err


def test_entry_explicit_daemon_flag_is_silent(tmp_path, monkeypatch, capsys):
    seen = _run_entry(tmp_path, monkeypatch, ["--daemon"], isatty=False)
    assert seen == [True]
    assert capsys.readouterr().err == ""


def test_entry_tty_runs_interactive_and_silent(tmp_path, monkeypatch, capsys):
    seen = _run_entry(tmp_path, monkeypatch, [], isatty=True)
    assert seen == [False]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_init_config_file_rejects_non_regular_source_without_side_effects(tmp_path, kind):
    root = tmp_path / "root"
    root.mkdir()
    _example(root)
    source = tmp_path / "source.yaml"
    if kind == "symlink":
        real = tmp_path / "real.yaml"
        real.write_bytes((root / "config" / "settings.yaml.example").read_bytes())
        source.symlink_to(real)
    else:
        os.mkfifo(source)

    def names():
        return sorted(str(p.relative_to(root)) for p in root.rglob("*"))

    before = (names(), _tree_bytes(root))
    assert run_init(root, config_file=source) == 1
    assert (names(), _tree_bytes(root)) == before


def test_non_interactive_init_places_a_marker_that_names_the_settings_it_commits(tmp_path, monkeypatch):
    import hashlib

    from agentic_fx.store import setup_marker

    _example(tmp_path)
    seen = {}
    real = setup_marker.remove_setup_marker

    def remember(root, **kwargs):
        seen["marker"] = setup_marker.read_setup_marker(root)
        return real(root, **kwargs)

    monkeypatch.setattr("agentic_fx.service.remove_setup_marker", remember)
    assert run_init(tmp_path) == 0
    expected = hashlib.sha256((tmp_path / "config" / "settings.yaml").read_bytes()).hexdigest()
    assert seen["marker"].phase == "commit" and seen["marker"].settings_sha256 == expected
    assert seen["marker"].started_at


def test_non_interactive_init_records_that_linger_was_not_checked(tmp_path):
    _example(tmp_path)
    assert run_init(tmp_path) == 0
    assert read_setup_record(tmp_path).record.data["linger"] == {"state": "not_checked"}
