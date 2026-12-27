"""起動のときに読んだ設定の全文と、そこから作った `Settings`。

起動の途中で settings は書き換わる (CLI の path の解決など)。file や候補と比べるのは、
書き換わる前のこの組だけにする。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from agentic_fx.config import Settings
from agentic_fx.setup.last_good import Fallback


@dataclass(frozen=True)
class RunningSettings:
    text: str = field(repr=False)
    settings: Settings = field(repr=False)
    #: 設定 file でなく、最後に正常に動いた控えで起動したときだけ入る
    fallback: Fallback | None = None

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()
