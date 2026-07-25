from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path


def natural_sort_key(value: str) -> tuple:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in re.split(r"(\d+)", value)
    )


def local_timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def unique_output_dir(root: Path, now: datetime | None = None) -> Path:
    now = now or datetime.now()
    base = now.strftime("%Y%m%d_%H%M%S")
    candidate = root / base
    suffix = 2
    while candidate.exists():
        candidate = root / f"{base}_{suffix:02d}"
        suffix += 1
    candidate.mkdir(parents=True)
    return candidate
