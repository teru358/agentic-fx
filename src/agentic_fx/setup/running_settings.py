"""起動のときに読んだ設定の全文と、そこから作った `Settings`。

起動の途中で settings は書き換わる (CLI の path の解決など)。file や候補と比べるのは、
書き換わる前のこの組だけにする。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from agentic_fx.config import Settings


@dataclass(frozen=True)
class RunningSettings:
    text: str = field(repr=False)
    settings: Settings = field(repr=False)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()
