"""価格源の停止と回復の純粋な状態遷移。"""
from dataclasses import dataclass
from datetime import datetime

from agentic_fx.core import display_time
from agentic_fx.core.timeutil import as_utc
from agentic_fx.datafeed import notice_rules

STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_EMPTY = "empty"
STATUS_IDLE = "idle"


@dataclass(frozen=True, slots=True)
class KeyView:
    key: tuple[str, str]
    one_m: bool
    status: str
    stalled: bool
    stall_start: datetime | None

    @property
    def problem(self) -> bool:
        return self.stalled or self.status in (STATUS_FAILED, STATUS_EMPTY)


@dataclass(frozen=True, slots=True)
class Facts:
    now: datetime
    flat: bool
    keys: tuple[KeyView, ...]
    healthy: bool
    read_error: bool = False
    noticed: bool = False
    stopped_recorded: bool = False
    resumed_recorded: bool = False
    protection_behind: bool = False


@dataclass(frozen=True, slots=True)
class Effects:
    opened: bool = False
    activities: tuple = ()
    notices: tuple = ()
    blocked: bool = False
    recovered: bool = False


def outage_transition(row: dict, f: Facts) -> tuple[dict, Effects]:
    now = as_utc(f.now)
    stamp = now.isoformat()
    state = "ready" if row.get("state") == "ready" else "stopped"
    epoch = row.get("epoch", 0)
    entered = notice_rules.stop_origin(
        row.get("state"), row.get("entered_degraded_at"), row.get("restricted_since"))
    ready_since = row.get("ready_since")
    activities = []
    notices = []
    opened = recovered = False
    if state == "stopped" and entered is None:
        entered = stamp
    if f.read_error or any(k.problem for k in f.keys):
        if state == "ready":
            if not notice_rules.same_stop(ready_since, now):
                epoch += 1
                entered = stamp
                opened = True
            elif entered is None:
                entered = stamp
            details = []
            for label, one_m in (("one_m", True), ("upper", False)):
                for reason in ("stalled", "failed", "empty"):
                    keys = sorted(k.key for k in f.keys if k.one_m == one_m and
                                  (k.stalled if reason == "stalled" else k.status == reason))
                    details.append(f"{label}_{reason}={keys}")
            activities.append(("datafeed_stopped",
                               f"epoch={epoch} continued={not opened} " + " ".join(details)))
        state = "stopped"
        ready_since = None
    elif state == "stopped" and f.healthy:
        state = "ready"
        ready_since = stamp
        recovered = True
        activities.append(display_time.datafeed_recovered(epoch, entered)[1:])
    # この tick に復帰しても、そこまでの停止が通知の時間に届いていれば知らせる
    if ((state == "stopped" or recovered) and not f.stopped_recorded
            and notice_rules.stop_after_open_minutes(entered, now, flat=f.flat)):
        notices.append(("stopped", ""))
    if (state == "ready" and not recovered and f.noticed and not f.resumed_recorded
            and not f.protection_behind
            and notice_rules.resumed_after_open_minutes(ready_since, now)):
        notices.append(("resumed", ""))
    return {"state": state, "epoch": epoch, "entered_degraded_at": entered,
            "ready_since": ready_since}, Effects(
                opened=opened, activities=tuple(activities), notices=tuple(notices),
                blocked=f.read_error, recovered=recovered)
