import threading
from unittest.mock import MagicMock

from agentic_fx.shell import run_shell


def _run(lines):
    cmds = MagicMock()
    cmds.dispatch.return_value = "OK"
    stop = threading.Event()
    it = iter(lines)
    outputs = []

    def fake_input(prompt=""):
        try:
            return next(it)
        except StopIteration:
            raise EOFError

    assert run_shell(cmds, stop, input_fn=fake_input, print_fn=outputs.append) is True
    return cmds, stop, outputs


def test_stop_is_an_ordinary_word_passed_to_dispatch():
    """シェルに終了の命令は無い。`stop` も他の語と同じく dispatch へ渡り、入力を閉じるまで続く。"""
    cmds, stop, outputs = _run(["stop", "status"])
    assert [c.args for c in cmds.dispatch.call_args_list] == [("stop",), ("status",)]
    assert outputs == ["OK", "OK"]
    assert stop.is_set()  # 入力の終わり (EOF) で立つ


def test_eof_sets_event():
    _, stop, _ = _run([])
    assert stop.is_set()


def test_commands_dispatched_and_printed():
    cmds, _, outputs = _run(["status"])
    cmds.dispatch.assert_called_once_with("status")
    assert outputs == ["OK"]


def test_empty_line_ignored():
    cmds, _, _ = _run(["", "  "])
    cmds.dispatch.assert_not_called()


def test_dispatch_keyboard_interrupt_sets_event():
    """dispatch 実行中の Ctrl-C は stop_event.set() して例外を吸収"""
    cmds = MagicMock()
    cmds.dispatch.side_effect = KeyboardInterrupt()
    stop = threading.Event()
    outputs = []

    def fake_input(prompt=""):
        return "ask something"

    assert run_shell(cmds, stop, input_fn=fake_input, print_fn=outputs.append) is True
    assert stop.is_set()
    cmds.dispatch.assert_called_once_with("ask something")


def test_external_stop_event_prevents_dispatch():
    """input_fn から返った後、外部で stop_event.set() されていたら dispatch しない"""
    cmds = MagicMock()
    cmds.dispatch.return_value = "OK"
    stop = threading.Event()
    outputs = []
    call_count = [0]

    def fake_input(prompt=""):
        if call_count[0] == 0:
            call_count[0] += 1
            return "first"
        # 2 番目の input で stop_event.set() (外部割り込み想定)
        stop.set()
        return "second"  # raise しない — 再チェックが無ければ dispatch("second") される
        # 3 回目以降は呼ばれない (while 条件で抜ける) が念のため

    assert run_shell(cmds, stop, input_fn=fake_input, print_fn=outputs.append) is False
    assert stop.is_set()
    # dispatch は 1 回だけ呼ばれるべき (2 番目の input の直後に stop が効く)
    cmds.dispatch.assert_called_once_with("first")
