"""In-memory tracking of monitor connections and the event history.

The accept loop calls record(), which never blocks on I/O and never waits
for the lock used here. Records are processed by a separate thread. All
memory is bounded by the configured limits.
"""

import collections
import ipaddress
import queue
import threading

from .timefmt import fmt_span, fmt_time, now

# Event kinds.
STARTED = "started"
LISTENER_OPENED = "listener-opened"
LISTENER_CLOSED = "listener-closed"
LISTENER_FAILED = "listener-failed"
STATE_SAVED = "state-saved"
SAVE_FAILED = "save-failed"
MISMATCH = "mismatch"
MONITOR_FIRST_SEEN = "monitor-first-seen"
MONITOR_LOST = "monitor-lost"
MONITOR_RECOVERED = "monitor-recovered"
STOPPING = "stopping"

# Source status values.
WAITING = "WAITING"  # expected, not seen since the listener opened
OK = "OK"
LOST = "LOST"


class Source:
    def __init__(self, addr: str, expected: bool):
        self.addr = addr
        self.expected = expected
        self.status = WAITING if expected else OK
        self.first_seen = 0.0
        self.last_seen = 0.0
        self.connections = 0
        self.lost_since = 0.0
        self.last_lost = 0.0
        self.last_recovered = 0.0
        self.watch_from = 0.0  # when the listener last opened

    def to_dict(self) -> dict:
        d = dict(vars(self))
        del d["watch_from"]
        return d


class Observer:
    def __init__(self, logger, queue_len: int, timeout: float, max_sources: int,
                 history: int, expected=()):
        self._log = logger
        self._records = queue.Queue(maxsize=queue_len)
        self.timeout = timeout
        self._max_sources = max_sources
        # Written only by the accept thread.
        self.accepted = 0
        self.records_dropped = 0
        # Everything below is protected by _lock. The accept thread never
        # takes it.
        self._lock = threading.Lock()
        self._sources = {a: Source(a, True) for a in expected}
        self._untracked = 0
        self._listening = False
        self._events = collections.deque(maxlen=history)

    # --- called by the accept loop -------------------------------------

    def record(self, addr: str, at: float) -> None:
        """Note an accepted connection. Never blocks: when the queue is
        full the record is dropped and counted."""
        self.accepted += 1
        try:
            self._records.put_nowait((addr, at))
        except queue.Full:
            self.records_dropped += 1

    # --- observer thread -----------------------------------------------

    def run(self, stop: threading.Event, tick: float = 1.0) -> None:
        """Process records and check for lost sources until stop is set."""
        next_check = now() + tick
        while not stop.is_set():
            try:
                rec = self._records.get(timeout=max(0.0, next_check - now()))
                with self._lock:
                    self._apply(*rec)
            except queue.Empty:
                pass
            if now() >= next_check:
                with self._lock:
                    self._drain()
                    self._check_lost(now())
                next_check = now() + tick

    def _drain(self) -> None:
        while True:
            try:
                rec = self._records.get_nowait()
            except queue.Empty:
                return
            self._apply(*rec)

    def _apply(self, addr: str, at: float) -> None:
        src = self._sources.get(addr)
        if src is None:
            if len(self._sources) >= self._max_sources:
                self._untracked += 1
                return
            src = self._sources[addr] = Source(addr, False)
        if not src.first_seen:
            src.first_seen = at
            self._add_event(at, MONITOR_FIRST_SEEN, "first monitor connection from %s" % addr, addr)
        if src.status == LOST:
            silent_since = max(src.last_seen, src.watch_from)
            self._add_event(at, MONITOR_RECOVERED,
                            "monitor connections from %s resumed (silent since %s, lost for %s)"
                            % (addr, fmt_time(silent_since), fmt_span(at - src.lost_since)), addr)
            src.last_recovered = at
            src.lost_since = 0.0
        src.status = OK
        src.last_seen = max(src.last_seen, at)
        src.connections += 1

    def _check_lost(self, t: float) -> None:
        # Connection attempts cannot be observed while the port is closed,
        # so nothing is reported lost while OFFLINE.
        if not self._listening:
            return
        for addr, src in self._sources.items():
            ref = max(src.last_seen, src.watch_from)
            if src.status == LOST or t - ref <= self.timeout:
                continue
            src.status = LOST
            src.lost_since = src.last_lost = ref + self.timeout
            if src.last_seen < src.watch_from:
                msg = ("no monitor connection from %s within %s after the listener opened at %s"
                       % (addr, fmt_span(self.timeout), fmt_time(src.watch_from)))
            else:
                msg = ("no monitor connection from %s for %s (last seen %s)"
                       % (addr, fmt_span(self.timeout), fmt_time(src.last_seen)))
            self._add_event(t, MONITOR_LOST, msg, addr)

    # --- called by the manager and the control server ------------------

    def set_listening(self, is_open: bool, at: float) -> None:
        """Lost detection runs only while the listener is open."""
        with self._lock:
            self._drain()
            if is_open and not self._listening:
                for src in self._sources.values():
                    src.watch_from = at
            self._listening = is_open

    def add_event(self, kind: str, message: str) -> None:
        with self._lock:
            self._add_event(now(), kind, message)

    def _add_event(self, at: float, kind: str, message: str, source: str = "") -> None:
        if kind in (SAVE_FAILED, MISMATCH, LISTENER_FAILED):
            self._log.error("%s: %s" % (kind, message))
        elif kind == MONITOR_LOST:
            self._log.warn("%s: %s" % (kind, message))
        else:
            self._log.info("%s: %s" % (kind, message))
        self._events.append({"time": at, "kind": kind, "source": source, "message": message})

    def events(self, n: int = 0) -> list:
        """Up to n most recent events, oldest first (n <= 0: all kept)."""
        with self._lock:
            evs = list(self._events)
        return evs[-n:] if n > 0 else evs

    def snapshot(self) -> dict:
        with self._lock:
            self._drain()
            sources = [s.to_dict() for s in self._sources.values()]
            untracked = self._untracked
        sources.sort(key=lambda s: _ip_sort_key(s["addr"]))
        return {
            "sources": sources,
            "accepted": self.accepted,
            "records_dropped": self.records_dropped,
            "untracked_connections": untracked,
            "max_sources": self._max_sources,
        }


def _ip_sort_key(addr: str):
    ip = ipaddress.ip_address(addr)
    return (ip.version, ip)
