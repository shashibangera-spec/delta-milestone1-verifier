"""Pure orchestration guards for the V1.7 post-collector daily job."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone


def session_date_for_collector_run(created_at: str) -> date | None:
    """Return the prior UTC session date only for the scheduled 00:02 UTC cycle.

    GitHub's workflow_run.created_at timestamp is the authoritative cycle
    timestamp. A delayed downstream workflow must never use its own wall clock.
    """
    value = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("collector created_at must include a timezone")
    run_time = value.astimezone(timezone.utc)
    if (run_time.hour, run_time.minute) != (0, 2):
        return None
    return run_time.date() - timedelta(days=1)
