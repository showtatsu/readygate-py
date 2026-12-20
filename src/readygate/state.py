"""The ONLINE/OFFLINE state and the state file."""

import os

from .timefmt import fmt_time, now

ONLINE = "ONLINE"
OFFLINE = "OFFLINE"


def parse(text: str) -> str:
    """Accept only ONLINE or OFFLINE (any letter case)."""
    value = text.strip().upper()
    if value not in (ONLINE, OFFLINE):
        raise ValueError("invalid state %r (expected ONLINE or OFFLINE)" % text.strip())
    return value


def read(path: str) -> str:
    """Read the state file. Blank lines and '#' comments are ignored and
    exactly one state line is expected. Raises OSError or ValueError."""
    with open(path, encoding="ascii", errors="replace") as f:
        lines = [ln.strip() for ln in f]
    states = [ln for ln in lines if ln and not ln.startswith("#")]
    if not states:
        raise ValueError("state file contains no state line")
    if len(states) > 1:
        raise ValueError("state file has more than one state line")
    return parse(states[0])


def write(path: str, state: str) -> None:
    """Store the state durably: write a temporary file in the same
    directory, fsync it, rename it over the state file and fsync the
    directory. On error the previous state file is left in place."""
    if state not in (ONLINE, OFFLINE):
        raise ValueError("invalid state %r" % state)
    directory = os.path.dirname(os.path.abspath(path))
    tmp = os.path.join(directory, "." + os.path.basename(path) + ".tmp")
    content = ("# ReadyGate desired state. Written by readygate at %s.\n"
               "# Valid values: ONLINE or OFFLINE.\n%s\n"
               % (fmt_time(now()), state))
    try:
        with open(tmp, "w", encoding="ascii") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.rename(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
