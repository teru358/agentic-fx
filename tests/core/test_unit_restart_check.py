"""設定の反映で終わった後に、systemd が起こし直す設定かの確認。systemctl は起こさない。"""
from __future__ import annotations

import pytest

from agentic_fx.core import unit_admission as ua
from agentic_fx.setup.unit import _TEMPLATE

PID = 4242


def props(**over):
    base = {"MainPID": str(PID), "Restart": "on-failure", "RestartPreventExitStatus": "75 76 78",
            "SuccessExitStatus": "", "OnFailure": "afx-alert.service"}
    base.update(over)
    return {key: value for key, value in base.items() if value is not None}


def check(values, *, identify=lambda: "afx.service"):
    seen = []

    def run(argv, env):
        seen.append(argv)
        return "".join(f"{k}={v}\n" for k, v in values.items()).encode()
    result = ua.check_restart(main_pid=PID, identify=identify,
                              locate=lambda: "/usr/bin/systemctl", run=run)
    return result, seen


def test_shipped_unit_values_restart():
    lines = dict(line.split("=", 1) for line in _TEMPLATE.splitlines() if "=" in line)
    result, seen = check(props(**{key: lines[key] for key in (
        "Restart", "RestartPreventExitStatus", "OnFailure")}))
    assert result == ua.RestartCheck(None, True)
    assert seen[0][0:4] == ["/usr/bin/systemctl", "--user", "--no-pager", "show"]
    assert seen[0][-2:] == ["--", "afx.service"]


@pytest.mark.parametrize("over, refusal", [
    ({"Restart": "always", "SuccessExitStatus": "77"}, None),
    ({"SuccessExitStatus": None, "RestartPreventExitStatus": None}, None),
    ({"RestartPreventExitStatus": "75 HUP"}, None),
    ({"RestartPreventExitStatus": "75 77"}, ua.UNIT_NOT_RESTARTING),
    ({"RestartPreventExitStatus": "NOPERM"}, ua.UNIT_NOT_RESTARTING),
    ({"RestartPreventExitStatus": "{ 75 }"}, ua.UNIT_NOT_RESTARTING),
    ({"SuccessExitStatus": "77"}, ua.UNIT_NOT_RESTARTING),
    # 停止が固まると、期限で 1 を返して終わる
    ({"RestartPreventExitStatus": "1"}, ua.UNIT_NOT_RESTARTING),
    ({"RestartPreventExitStatus": "75 FAILURE"}, ua.UNIT_NOT_RESTARTING),
    ({"Restart": "always", "RestartPreventExitStatus": "1"}, ua.UNIT_NOT_RESTARTING),
    ({"SuccessExitStatus": "1"}, ua.UNIT_NOT_RESTARTING),
    ({"SuccessExitStatus": "143", "RestartPreventExitStatus": "11"}, None),
    ({"Restart": "no"}, ua.UNIT_NOT_RESTARTING),
    ({"Restart": "on-abnormal"}, ua.UNIT_NOT_RESTARTING),
    ({"Restart": None}, ua.UNIT_NOT_RESTARTING),
    ({"MainPID": "1"}, ua.NOT_UNDER_SYSTEMD),
])
def test_restart_table(over, refusal):
    assert check(props(**over))[0].refusal == refusal


def test_missing_alert_unit_is_reported():
    assert check(props(OnFailure=""))[0] == ua.RestartCheck(None, False)
    assert check(props(OnFailure=None))[0] == ua.RestartCheck(None, False)


def test_outside_a_unit_does_not_ask_systemctl():
    def outside():
        raise ua.AdmissionError(ua.REASON_DELEGATION_MISSING, "no unit")
    result, seen = check(props(), identify=outside)
    assert result.refusal == ua.NOT_UNDER_SYSTEMD and seen == []


def test_unanswered_question_refuses():
    def broken(_argv, _env):
        raise ua.AdmissionError(ua.REASON_DELEGATION_MISSING, "timeout")
    assert ua.check_restart(main_pid=PID, identify=lambda: "afx.service",
                            locate=lambda: "x", run=broken).refusal == ua.UNIT_NOT_RESTARTING


def test_show_works_when_the_daemon_holds_more_than_1024_files():
    """動き続けた daemon から呼ぶので、新しい fd の番号は select の上限を超えうる。"""
    import os
    import resource
    import sys

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard < 1200:
        pytest.skip("開ける file の上限が小さい")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1200), hard))
    held = [os.open(os.devnull, os.O_RDONLY) for _ in range(1030)]
    try:
        assert ua.run_show([sys.executable, "-c", "print('A=1')"], dict(os.environ)) == b"A=1\n"
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
