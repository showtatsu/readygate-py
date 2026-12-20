"""Time helpers. Times are float seconds since the epoch (time.time())."""

import time
from datetime import datetime


def now() -> float:
    return time.time()


def fmt_time(t: float) -> str:
    """RFC 3339 local time, or "never" for 0."""
    if not t:
        return "never"
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def fmt_span(seconds: float) -> str:
    """Round to whole seconds, e.g. "1m5s" or "3s"."""
    s = int(round(seconds))
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if h:
        return "%dh%dm%ds" % (h, m, s)
    if m:
        return "%dm%ds" % (m, s)
    return "%ds" % s
