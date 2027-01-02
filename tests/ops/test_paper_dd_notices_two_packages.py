"""paper の DD 作動・口座記録の故障の event が、daemon の schema と afx-ops の schema・文面の両方を通る。

afx-ops は別 venv なので、source を子 process に読ませて同じ event を通す。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from agentic_fx.ops import events as ev

AFX_OPS = Path(__file__).resolve().parents[2] / "afx-ops"

CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from afx_ops.gate.render import render_event
from afx_ops.notify.payload import encode_event
out = []
for event in json.load(sys.stdin):
    payload = encode_event(event)
    out.append([payload["code"], render_event(event).content])
print(json.dumps(out))
"""


def _event(event_id, code, fields):
    return {"id": event_id, "ts": "2026-12-09T00:00:00+00:00", "code": code,
            "ref": "instance", "fields": fields}


def test_both_packages_accept_the_events_and_render_the_fixed_sentences():
    trip = {"guard_kind": ev.PAPER_DD_GUARD_KIND, "state": "tripped", "generation": 12}
    failed = {"component_code": ev.PAPER_ACCOUNT_RECORD_COMPONENT, "health_code": "failed"}
    restored = {"component_code": ev.PAPER_ACCOUNT_RECORD_COMPONENT, "health_code": "restored"}
    events = [_event(1, "guard_state_changed", trip),
              _event(2, "service_health_changed", failed),
              _event(3, "service_health_changed", restored)]
    for e in events:
        ev.validate_fields(e["code"], e["fields"], e["ref"])
    done = subprocess.run([sys.executable, "-I", "-c", CHILD, str(AFX_OPS)],
                          input=json.dumps(events), capture_output=True, text=True,
                          check=True, timeout=60)
    rendered = json.loads(done.stdout)
    assert rendered[0][1] == (
        "[警告]\npaper の DD - 作動を記録しました (作動 #12)\n"
        "paper の DD 作動を記録しました (作動 #12)。記録のみで、取引は続けています。"
        "操作は不要です。live なら新規の約定を止めていた地点で、HWM を付け直しました。")
    assert "%" not in rendered[0][1]
    assert "口座記録の故障 (DD 記録を含む)" in rendered[1][1]
    assert "口座記録の故障 (DD 記録を含む)" in rendered[2][1]
    assert rendered[1][1].startswith("[警告]\n口座記録 - 故障を検出しました\n")
    assert rendered[2][1].startswith("[回復]\n口座記録 - 回復しました\n")
