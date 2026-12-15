"""Idle-yielding local LLM shift lane selector for daytime vs overnight execution."""

from __future__ import annotations

from datetime import datetime


def select_lane_base_url(
    gate_root: str,
    *,
    local_hour: int | None = None,
    force_lane: str | None = None,
    daytime_start_hour: int = 6,
    daytime_end_hour: int = 22,
) -> tuple[str, bool]:
    """Return `(base_url, is_daytime_idle_mode)` routing daytime batch work to `/p2-idle/v1`."""
    root = gate_root.rstrip("/")
    if force_lane in {"p2", "p2-idle", "p1", "p0"}:
        return f"{root}/{force_lane}/v1", force_lane == "p2-idle"
    hr = datetime.now().hour if local_hour is None else int(local_hour)
    if daytime_start_hour <= hr < daytime_end_hour:
        return f"{root}/p2-idle/v1", True
    return f"{root}/p2/v1", False
