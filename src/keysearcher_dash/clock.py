"""Injectable wall-clock boundary for leases and policy decisions."""

import datetime as dt


def utc_now() -> dt.datetime:
    """Return an aware UTC timestamp from the process wall clock."""

    return dt.datetime.now(dt.UTC)
