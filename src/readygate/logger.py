"""Bounded asynchronous logger.

Callers never block: lines go to a bounded queue and a single writer thread
writes them to the output. If the output is slow or stuck (for example a
full pipe to journald), new lines are dropped and counted, and the number of
dropped lines is reported once output resumes.

The standard "logging" module is not used on purpose: its handlers hold a
lock while writing, so one stuck write would block every thread that logs.
"""

import os
import queue
import threading

from .timefmt import fmt_time, now


class Logger:
    def __init__(self, fd: int, queue_len: int):
        self._fd = fd
        self._queue = queue.Queue(maxsize=queue_len)
        self._dropped_since_write = 0
        self.dropped = 0  # total dropped since start
        self._thread = threading.Thread(target=self._run, name="log-writer", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def info(self, msg: str) -> None:
        self._put("info", msg)

    def warn(self, msg: str) -> None:
        self._put("warn", msg)

    def error(self, msg: str) -> None:
        self._put("error", msg)

    def _put(self, level: str, msg: str) -> None:
        line = "%s %s %s\n" % (fmt_time(now()), level, msg)
        try:
            self._queue.put_nowait(line)
        except queue.Full:
            # Counters are updated under the GIL; an occasional lost
            # increment under contention is acceptable for a statistic.
            self._dropped_since_write += 1
            self.dropped += 1

    def _run(self) -> None:
        while True:
            line = self._queue.get()
            if line is None:
                return
            if self._dropped_since_write:
                count, self._dropped_since_write = self._dropped_since_write, 0
                self._write("%s warn %d log messages were dropped because log output "
                            "was slow or blocked\n" % (fmt_time(now()), count))
            self._write(line)

    def _write(self, line: str) -> None:
        data = line.encode("ascii", "replace")
        try:
            while data:
                written = os.write(self._fd, data)
                data = data[written:]
        except OSError:
            pass  # nowhere to report it; keep running

    def close(self, timeout: float) -> None:
        """Write the queued lines, waiting at most timeout seconds."""
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            return
        self._thread.join(timeout)
