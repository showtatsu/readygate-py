"""The monitor listener: the part of ReadyGate that BIG-IP depends on.

The accept loop runs in its own thread and only does this:

    accept() -> read the clock and the peer address -> close() -> record()

record() hands the result to a bounded queue without waiting. The loop does
no file I/O, no logging, no name resolution, and never waits for a lock that
any other part of the daemon holds while doing I/O.
"""

import socket
import threading
import time


class Listener:
    def __init__(self, host: str, port: int, recorder):
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sock.listen(socket.SOMAXCONN)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._recorder = recorder
        self._closing = False
        self.accept_errors = 0
        self._thread = threading.Thread(target=self._loop, name="monitor-accept", daemon=True)
        self._thread.start()

    def address(self):
        return self._sock.getsockname()[:2]

    def _loop(self) -> None:
        delay = 0.0
        while True:
            try:
                conn, peer = self._sock.accept()
            except OSError:
                if self._closing:
                    break
                # Temporary failure such as EMFILE or ECONNABORTED. Back off
                # briefly so the loop does not spin, then keep accepting.
                self.accept_errors += 1
                delay = min(max(delay * 2, 0.005), 1.0)
                time.sleep(delay)
                continue
            delay = 0.0
            at = time.time()
            conn.close()
            addr = peer[0]
            if addr.startswith("::ffff:") and "." in addr:
                addr = addr[7:]  # IPv4 client on an IPv6 socket
            self._recorder.record(addr, at)
        self._sock.close()

    def close(self) -> None:
        """Stop listening and wait for the accept loop to end. Only the
        listening socket is closed; nothing else is touched."""
        self._closing = True
        try:
            # On Linux this wakes the thread blocked in accept() and stops
            # the socket from listening.
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._thread.join()
