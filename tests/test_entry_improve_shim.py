"""廃止した `afx improve …` は特別な案内を持たず、普通の argparse の使い方エラーになる。"""
from __future__ import annotations

import pytest

from agentic_fx.entry import main
from tests.fixtures.fs_tree import tree_snapshot

IMPROVE_SHAPES = [
    ["improve"],
    ["improve", "--help"],
    ["improve", "verify-backend"],
    ["improve", "verify-backend", "--backend", "local"],
    ["improve", "verify-backend", "--backend", "codex", "--provider", "chatgpt"],
    ["improve", "bogus", "--x"],
]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text("schema_version: 1\n")
    return tmp_path


def _forbid_everything(monkeypatch):
    touched: list[str] = []

    def spy(name):
        def call(*_args, **_kwargs):
            touched.append(name)
            raise AssertionError(name)
        return call

    monkeypatch.setattr("agentic_fx.loops.verify_backend.verify_backend", spy("backend"))
    monkeypatch.setattr("agentic_fx.backtest.cli.verify_backend_command", spy("check_backend"))
    monkeypatch.setattr("agentic_fx.backtest.cli.dispatch", spy("dispatch"))
    monkeypatch.setattr("agentic_fx.service.run_service", spy("service"))
    monkeypatch.setattr("agentic_fx.service.run_init", spy("init"))
    monkeypatch.setattr("agentic_fx.store.db.connect", spy("db"))
    return touched


@pytest.mark.parametrize("daemon", [0, 1, 2])
@pytest.mark.parametrize("argv", IMPROVE_SHAPES, ids=lambda argv: " ".join(argv))
def test_every_improve_shape_is_an_argparse_error_and_touches_nothing(
        root, monkeypatch, capsys, argv, daemon):
    touched = _forbid_everything(monkeypatch)
    before = tree_snapshot(root)

    with pytest.raises(SystemExit) as exc:
        main(["--daemon"] * daemon + argv)

    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "invalid choice: 'improve'" in captured.err
    assert "廃止されました" not in captured.err
    assert captured.out == ""
    assert touched == []
    assert tree_snapshot(root) == before
    assert not (root / "data").exists()


def test_check_backend_replaces_the_removed_entry(root, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["check", "backend"])
    assert exc.value.code == 2
    assert "--backend" in capsys.readouterr().err
