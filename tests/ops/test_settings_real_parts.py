"""設定の反映が既定で使う部品を、差し替えずに通す。

相手だけを、この機械で起こした HTTP server・実行 file・替え玉の systemctl にする。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from agentic_fx import service as service_mod
from agentic_fx.config import load_settings_text
from agentic_fx.core import unit_admission as ua
from agentic_fx.ops import settings_apply as A
from agentic_fx.ops import settings_requests as R
from agentic_fx.ops import settings_view as V
from agentic_fx.setup import checks, time_limit
from agentic_fx.setup.running_settings import RunningSettings

from .conftest import wait_job
from .test_change_requests import _Env, env  # noqa: F401
from .test_settings_requests import TEXT

# conftest は test ごとに差し替えるので、読み込んだ時の実体を持っておく
REAL_FETCH = V._fetch
OLD_TRADE, OLD_IMPROVE = (load_settings_text(TEXT).runner.trade.model,
                          load_settings_text(TEXT).runner.improve.model)


class Server:
    """`slow` のときは、header か本文を 1 byte ずつ届け続ける。"""

    def __init__(self):
        self.models, self.slow, self.asked = [OLD_TRADE, OLD_IMPROVE, "listed"], None, []
        self.stopped = threading.Event()
        self.reading = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                owner.asked.append((self.path, self.headers.get("X-Bridge-Api-Key")))
                body = json.dumps(["JP225"] if self.path == "/symbols" else {
                    "data": [{"id": name} for name in owner.models]}).encode()
                owner.reading.set()
                if owner.slow == "header":
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                    return self.trickle()
                self.send_response(200)
                self.send_header("Content-Length",
                                 str(10 ** 6 if owner.slow else len(body)))
                self.end_headers()
                if owner.slow:
                    return self.trickle()
                self.wfile.write(body)

            def trickle(self):
                with contextlib.suppress(OSError):
                    while not owner.stopped.wait(0.05):
                        self.wfile.write(b" ")
                        self.wfile.flush()

            def log_message(self, *_args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.stopped.set()
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def server():
    made = Server()
    yield made
    made.close()


def script(path, body):
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


CODEX = """
import json, sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli 9.9"); sys.exit()
for line in sys.stdin:
    req = json.loads(line)
    result = {} if req["method"] == "initialize" else {
        "data": [{"id": "codex-model"}], "nextCursor": None}
    print(json.dumps({"id": req["id"], "result": result}), flush=True)
"""


@pytest.fixture
def parts(tmp_path, monkeypatch, server):
    """既定の部品が外へ出る先を、全部この機械の替え玉に向けた設定。"""
    monkeypatch.setattr(V, "_fetch", REAL_FETCH)
    codex = script(tmp_path / "codex", CODEX)
    claude = script(tmp_path / "claude", "print('claude 1.2.3')")
    credentials = tmp_path / "credentials.json"
    credentials.write_text("{}")
    text = TEXT
    for old, new in (("http://localhost:8080/v1", f"{server.url}/v1"),
                     ("bin: claude ", f"bin: {claude} "),
                     ("~/.claude/.credentials.json", str(credentials)),
                     ("/path/to/vendor/x86_64-unknown-linux-musl/bin/codex", str(codex))):
        assert old in text
        text = text.replace(old, new, 1)
    values = {"MainPID": os.getpid(), "Restart": "on-failure", "OnFailure": "alert.service"}
    systemctl = script(tmp_path / "systemctl", f"for k, v in {values!r}.items(): print(f'{{k}}={{v}}')")
    monkeypatch.setitem(ua.check_restart.__kwdefaults__, "identify", lambda: "afx.service")
    monkeypatch.setitem(ua.check_restart.__kwdefaults__, "locate", lambda: str(systemctl))
    # 検査する env は、この test を起こした shell のもの
    monkeypatch.setattr(service_mod, "_check_service_initial_env_has_no_secrets",
                        lambda *_a, **_kw: None)
    return SimpleNamespace(text=text, settings=load_settings_text(text), server=server,
                           codex=codex, claude=claude, systemctl=systemctl)


def with_choice(settings, role, backend, model):
    return settings.model_copy(update={"runner": settings.runner.model_copy(update={
        role: getattr(settings.runner, role).model_copy(
            update={"backend": backend, "model": model})})})


# ---------------------------------------------------------------- 一覧

def view_of(parts, tmp_path, settings):
    from agentic_fx.store import db

    root = tmp_path / "v"
    (root / "config").mkdir(parents=True)
    (root / "config/settings.yaml").write_text(parts.text)

    def open_conn():
        return db.connect(root / "a.db")
    conn = open_conn()
    db.init_db(conn)
    conn.close()
    from datetime import datetime, timezone
    return V.SettingsView(root, RunningSettings(parts.text, settings), connect=open_conn,
                          clock=lambda: datetime.now(timezone.utc)), open_conn


def test_the_view_lists_models_with_its_own_parts(parts, tmp_path):
    view, _connect = view_of(parts, tmp_path, parts.settings)
    view.refresh()
    models = view.config()["models"]
    expected = {"status": "listed", "models": parts.server.models, "truncated": False}
    assert models["local"] == models["opencode"] == expected
    assert models["codex"] == {"status": "listed", "models": ["codex-model"], "truncated": False}
    assert view.config()["applied"] is True and view.faults() == []


def test_the_check_after_start_reads_versions_and_lists_with_its_own_parts(parts, tmp_path):
    from agentic_fx.store import alert_state

    settings = with_choice(parts.settings, "improve", "codex", "codex-model")
    settings = with_choice(settings, "trade", "local", "gone")
    view, open_conn = view_of(parts, tmp_path, settings)
    view.check_after_start()
    assert view.faults() == [
        {"code": "model_unavailable", "role": "trade", "backend": "local", "model": "gone"}]
    conn = open_conn()
    known = json.loads(alert_state.get(conn, alert_state.MODEL_CHECK_KEY))
    conn.close()
    assert known == {"improve": ["codex", "codex-model", "codex-cli 9.9"]}


@pytest.mark.parametrize("slow", ["header", "body"])
def test_a_trickling_list_does_not_hold_the_view(parts, monkeypatch, slow):
    parts.server.slow = slow
    monkeypatch.setattr(V, "_FETCH_LIMIT_SEC", 0.5)
    started = time.monotonic()
    assert REAL_FETCH(parts.settings, "llama_swap").result == "unverified"
    assert time.monotonic() - started < 5


# ---------------------------------------------------------------- 依頼を作る前の検査

class Rig:
    def __init__(self, env, tmp_path, parts):  # noqa: F811
        self.env, self.parts = env, parts
        self.root = tmp_path / "daemon"
        (self.root / "config").mkdir(parents=True)
        self.path = R.settings_path(self.root)
        self.path.write_text(parts.text)
        self.stop = threading.Event()
        env.service = self.service = env.env.service()
        self.apply = A.SettingsApply(
            self.root, RunningSettings(parts.text, parts.settings),
            improve=SimpleNamespace(intake_view=lambda: (False, False)), trade=None,
            connect=None, clock=env.env.wall, stop_event=self.service.stop_event,
            parts=A.Parts(try_improve_model=None, try_trade_model=None, request_restart=None,
                          improve_wait_sec=1, trade_wait_sec=1),
            activity=SimpleNamespace(write=lambda *a: None))
        self.service.attach_settings(self.apply, None)

    def ask(self, changes):
        return self.env.create({"kind": "settings_apply", "reason": "r", "changes": changes})

    def result(self, changes):
        reply = self.ask(changes)
        job = wait_job(self.service, reply["job_id"], timeout=30)
        assert job["state"] == "done", job
        return job["result"]


@pytest.fixture
def rig(env, tmp_path, parts):  # noqa: F811
    return Rig(env, tmp_path, parts)


def test_a_request_is_checked_by_the_default_probes(rig):
    result = rig.result({"runner.trade.backend": "claude", "runner.trade.model": "sonnet",
                         "runner.improve.model": "listed"})
    assert result["created"] is True, result
    view = rig.env.view(result["request_id"])
    assert view["warnings"] == [] and view["unreadable"] == []
    assert view["models"] == [
        {"role": "trade", "backend": "claude", "model": "sonnet",
         "cli_version": "claude 1.2.3", "listed": "unknown", "listed_reason": "no_catalogue"},
        {"role": "improve", "backend": "local", "model": "listed", "cli_version": None,
         "listed": "available", "listed_reason": ""}]


def test_the_default_probes_refuse(rig):
    result = rig.result({"runner.improve.model": "gone"})
    assert result["reason"] == "model_not_found"
    assert result["detail"]["models"] == rig.parts.server.models
    result = rig.result({"runner.improve.backend": "codex", "runner.improve.model": "codex-model"})
    assert (result["reason"], [f["code"] for f in result["detail"]["findings"]]) == (
        "check_failed", ["cli_not_elf"]), "本物の起動前検査が断る"
    script(rig.parts.systemctl, "print('MainPID=1\\nRestart=always')")
    assert rig.result({"runner.improve.model": "listed"})["reason"] == ua.NOT_UNDER_SYSTEMD


def test_the_default_probes_list_codex_models(parts):
    listed = R.listing_of(parts.settings, "codex", "codex-model")
    assert (listed.status, listed.models) == ("available", ("codex-model",))
    assert R.listing_of(parts.settings, "opencode", "gone").status == "unavailable"


@pytest.mark.parametrize("slow", ["header", "body"])
@pytest.mark.parametrize("by", ["limit", "stop"])
def test_a_trickling_answer_ends_the_check_by_limit_and_by_stop(rig, monkeypatch, slow, by):
    server = rig.parts.server
    server.slow = slow
    limit = 0.6 if by == "limit" else 60
    original = R.prepare
    monkeypatch.setattr(R, "prepare", lambda *a, **kw: original(*a, limit_sec=limit, **kw))
    started = time.monotonic()
    reply = rig.ask({"runner.improve.model": "listed"})
    if by == "stop":
        assert server.reading.wait(10)
        rig.service.stop_event.set()
    job = wait_job(rig.service, reply["job_id"], timeout=20)
    assert time.monotonic() - started < 10
    if by == "stop":
        assert job["state"] != "done"
    else:
        assert job["result"]["reason"] == "check_failed"
        assert job["result"]["detail"]["findings"] == [
            {"code": "startup_check_failed", "message": R.LIMIT_MESSAGE}]
    assert rig.env.conn.execute("SELECT COUNT(*) FROM supervise_requests").fetchone()[0] == 0
    # server は届け続けている
    for thread in [t for t in threading.enumerate() if t.name == "afx-limited-get"]:
        thread.join(10)
        assert not thread.is_alive(), "閉じた接続を読み続けない"


def running(pid):
    try:
        with open(f"/proc/{pid}/stat") as status:
            return status.read().split()[2] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


@pytest.mark.parametrize("cli", ["version", "codex"])
def test_a_hanging_cli_and_its_children_end_with_the_limit(parts, tmp_path, cli):
    note = tmp_path / "pid"
    script(parts.codex, "import subprocess, sys, time\n"
           f"p = subprocess.Popen(['sleep', '60']); open({str(note)!r}, 'w').write(str(p.pid))\n"
           "time.sleep(60)")
    started = time.monotonic()
    with time_limit.within(time_limit.Limit(3.0)):
        if cli == "version":
            assert R.cli_version(str(parts.codex)) is None
        else:
            assert R.listing_of(parts.settings, "codex", "x").status == "unknown"
    assert time.monotonic() - started < 12
    child = int(note.read_text())
    if cli == "codex":
        os.kill(child, 9)  # この test が起こした子だけ
        return
    end = time.monotonic() + 5
    while running(child):
        assert time.monotonic() < end
        time.sleep(0.05)


def test_a_check_that_used_up_its_time_makes_no_request(rig, monkeypatch):
    """検査の後、書込みの順番を待つ間に期限が切れた場合。"""
    original = R.prepare

    def prepare(*args, **kwargs):
        prepared = original(*args, **kwargs)
        prepared.limit._deadline = 0.0
        return prepared
    monkeypatch.setattr(R, "prepare", prepare)
    result = rig.result({"alert.consecutive_gate_reject": 7})
    assert (result["created"], result["reason"]) == (False, "check_failed")


def test_the_candidate_address_stays_out_of_the_log(parts, caplog):
    from agentic_fx.setup import candidate_logs

    # 本体は httpx の記録を止めているが、止まっていなくても出さない
    caplog.set_level(logging.DEBUG, logger="httpx")
    with candidate_logs.withheld(), time_limit.within(time_limit.Limit(10)):
        assert time_limit.get(f"{parts.server.url}/v1/models").status_code == 200
    assert candidate_logs.WITHHELD in caplog.text
    assert parts.server.url not in caplog.text and "/v1/models" not in caplog.text


def test_a_large_answer_is_not_read_to_the_end(parts, monkeypatch):
    monkeypatch.setattr(time_limit, "MAX_RESPONSE_BYTES", 10)
    with time_limit.within(time_limit.Limit(10)):
        assert checks.list_llama_swap_models(
            f"{parts.server.url}/v1", fetch=time_limit.get).result == "unverified"
        with pytest.raises(httpx.ReadError):
            time_limit.get(f"{parts.server.url}/v1/models")


# ---------------------------------------------------------------- 鍵の宛先

def test_the_bridge_key_goes_only_to_the_running_address(rig, monkeypatch):
    """候補の宛先と file の宛先が同じでも、稼働中と違えば鍵を送らない。"""
    monkeypatch.setenv("MT5_BRIDGE_API_KEY", "bridge-key-value")
    server = rig.parts.server
    text = rig.parts.text
    old = next(line for line in text.splitlines() if line.startswith("  mt5:"))
    text = text.replace(old, f'  mt5: {{enabled: true, bridge_url: "{server.url}"}}\n  primary: mt5')
    text = text.replace("watch_symbols: []", "watch_symbols: [JP225]").replace(
        "yfinance:   {enabled: true}", "yfinance:   {enabled: false}")
    assert load_settings_text(text).datafeed.watch_symbols
    rig.path.write_text(text)
    rig.result(None)
    assert ("/symbols", None) in server.asked
    server.asked.clear()
    with rig.service._ops_lock:      # job の完了を知らせた後の event の書込みと、同じ接続を使う
        rig.env.conn.execute("DELETE FROM supervise_requests")
        rig.env.conn.commit()
    rig.apply.running = RunningSettings(text, load_settings_text(text))
    assert rig.result({"alert.consecutive_gate_reject": 7})["created"] is True
    assert ("/symbols", "bridge-key-value") in server.asked
