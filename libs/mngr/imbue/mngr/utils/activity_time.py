from datetime import datetime
from datetime import timezone


def seconds_since(activity_time: datetime | None) -> float | None:
    """Seconds elapsed since a UTC timestamp; None if input is None."""
    if activity_time is None:
        return None
    return (datetime.now(timezone.utc) - activity_time).total_seconds()


def compute_idle_seconds(
    user_activity: datetime | None,
    agent_activity: datetime | None,
    ssh_activity: datetime | None,
) -> float | None:
    """Compute idle seconds from the most recent activity time."""
    latest_activity = max(
        (t for t in (user_activity, agent_activity, ssh_activity) if t is not None),
        default=None,
    )
    return seconds_since(latest_activity)
