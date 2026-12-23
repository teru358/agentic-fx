"""再試行の周期を変えず、継続故障の記録だけを間引く。"""
from datetime import datetime, timedelta


class FailureBackoff:
    def __init__(self) -> None:
        self._next: dict[object, tuple[datetime, int, object]] = {}

    def due(self, key: object, now: datetime, cause: object = None) -> bool:
        """`cause` (例外の型など) が前回と違えば、新しい故障として数え直す。"""
        pending = self._next.get(key)
        if pending is not None and pending[2] != cause:
            pending = None
        if pending is not None and now < pending[0]:
            return False
        delay = 60 if pending is None else min(pending[1] * 2, 3600)
        self._next[key] = (now + timedelta(seconds=delay), delay, cause)
        return True

    def recovered(self, key: object) -> None:
        self._next.pop(key, None)
