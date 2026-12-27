"""選んだ backend で回を始めてよいかの規則。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.core import improve_choice

# 2030-01-06 は日曜。冬の開場は 22:00 UTC
OPENING = datetime(2030, 1, 6, 22, 0, tzinfo=timezone.utc)
CEILING = 3600.0


@pytest.fixture(autouse=True)
def _ceiling(monkeypatch):
    monkeypatch.setattr(improve_choice, "improve_ceiling_sec", lambda _settings: CEILING)


def _settings(trade="local", url="http://localhost:8080/v1"):
    return SimpleNamespace(runner=SimpleNamespace(trade=SimpleNamespace(backend=trade)),
                           llama_swap=SimpleNamespace(base_url=url))


@pytest.mark.parametrize("checked", [False, True])
def test_opencode_needs_the_market_closed_until_the_run_ends(checked):
    need = CEILING if checked else (
        CEILING + improve_choice.CHECK_LIMIT_SEC + improve_choice.CHECK_CLEANUP_SEC)
    latest = OPENING - timedelta(seconds=need)
    assert improve_choice.market_allows(_settings(), "opencode", latest, checked=checked)
    assert not improve_choice.market_allows(
        _settings(), "opencode", latest + timedelta(seconds=1), checked=checked)


@pytest.mark.parametrize("backend, trade", [
    ("claude", "local"), ("codex", "local"), ("opencode", "claude")])
def test_other_combinations_run_while_the_market_is_open(backend, trade):
    moment = OPENING + timedelta(days=1)
    assert improve_choice.market_allows(_settings(trade), backend, moment, checked=False)


@pytest.mark.parametrize("url, matches", [
    ("http://localhost:8080/v1", True), ("http://127.0.0.1:8080/v1/", True),
    ("http://localhost:8081/v1", False), ("http://192.0.2.1:8080/v1", False),
    ("https://localhost:8080/v1", False), ("http://localhost:8080/other", False),
    ("http://localhost:bad/v1", False)])
def test_opencode_endpoint_is_the_one_the_isolation_allows(url, matches):
    assert improve_choice.opencode_endpoint_matches(_settings(url=url)) is matches
