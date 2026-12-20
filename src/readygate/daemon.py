"""The daemon: state manager, control socket server and main loop."""

import json
import os
import signal
import socket
import socketserver
import stat
import threading

from . import __version__, observer as obs, state
from .config import Config, format_duration
from .listener import Listener
from .logger import Logger
from .observer import Observer
from .timefmt import fmt_time, now

# Result codes of the control protocol.
OK = "ok"
SAVE_FAILED = "save-failed"  # state file not updated, listener unchanged
MISMATCH = "mismatch"        # state saved, listener not switched
BUSY = "busy"                # another change is in progress
BAD_REQUEST = "bad-request"


def reply(ok: bool, code: str, message: str = "", **extra) -> dict:
    return dict(ok=ok, code=code, message=message, **extra)


class Manager:
    """Owns the desired state and the monitor listener.

    Two locks:
    - _change_lock serialises changes. It is only taken without waiting, so
      a stuck save makes later change requests fail fast with "busy".
    - _lock protects the fields below and is only held for short copies,
      never during file or socket I/O.
    """

    def __init__(self, cfg: Config, observer: Observer, logger: Logger,
                 read_state=state.read, write_state=state.write):
        self.cfg = cfg
        self._obs = observer
        self._log = logger
        self._read_state = read_state
        self._write_state = write_state
        host, port = cfg.listen
        self._addr = ("[%s]:%d" if ":" in host else "%s:%d") % (host, port)
        self._started_at = now()
        self._change_lock = threading.Lock()
        self._lock = threading.Lock()
        self._listener = None
        self._listening_since = 0.0
        self._listen_error = ""
        self._saved = None  # ONLINE, OFFLINE or None when unknown
        self._saved_note = ""
        self._last_save_error = ""
        self._pending = None

    # --- startup and background -----------------------------------------

    def start(self) -> None:
        """Read the startup state and apply it. If the state cannot be
        determined in time, stay OFFLINE."""
        result = {}

        def read():
            try:
                result["state"] = self._read_state(self.cfg.state_file)
            except (OSError, ValueError) as e:
                result["error"] = getattr(e, "strerror", None) or str(e)

        t = threading.Thread(target=read, name="startup-read", daemon=True)
        t.start()
        t.join(self.cfg.startup_state_timeout)
        if "state" not in result:
            reason = result.get("error") or ("reading the state file did not finish within %s"
                                             % format_duration(self.cfg.startup_state_timeout))
            with self._lock:
                self._saved_note = ("startup state could not be determined (%s); running OFFLINE"
                                    % reason)
            self._obs.add_event(obs.STARTED, "readygate %s started; %s"
                                % (__version__, self._saved_note))
            return
        with self._lock:
            self._saved = result["state"]
            self._saved_note = "loaded from the state file at startup"
        self._obs.add_event(obs.STARTED, "readygate %s started; state file says %s"
                            % (__version__, result["state"]))
        if result["state"] == state.ONLINE:
            with self._change_lock:
                self._open_listener()

    def run_rebind(self, stop: threading.Event) -> None:
        """Retry opening the listener while ONLINE is saved but the
        listener is closed (for example the port was in use)."""
        while not stop.wait(self.cfg.rebind_interval):
            if not self._needs_rebind() or not self._change_lock.acquire(blocking=False):
                continue
            try:
                if self._needs_rebind():
                    self._open_listener()
            finally:
                self._change_lock.release()

    def _needs_rebind(self) -> bool:
        with self._lock:
            return self._saved == state.ONLINE and self._listener is None

    # --- listener (call with _change_lock held) -------------------------

    def _open_listener(self) -> bool:
        try:
            listener = Listener(self.cfg.listen[0], self.cfg.listen[1], self._obs)
        except OSError as e:
            error = e.strerror or str(e)
            with self._lock:
                repeated = self._listen_error == error
                self._listen_error = error
            if not repeated:
                self._obs.add_event(obs.LISTENER_FAILED,
                                    "could not open the monitor listener on %s: %s (will retry every %s)"
                                    % (self._addr, error, format_duration(self.cfg.rebind_interval)))
            return False
        t = now()
        with self._lock:
            self._listener = listener
            self._listening_since = t
            self._listen_error = ""
        self._obs.set_listening(True, t)
        self._obs.add_event(obs.LISTENER_OPENED,
                            "monitor listener opened on %s; monitor connections are accepted" % self._addr)
        return True

    def _close_listener(self, reason: str) -> None:
        with self._lock:
            listener, self._listener = self._listener, None
            self._listening_since = now()
        if listener is None:
            return
        listener.close()
        self._obs.set_listening(False, now())
        self._obs.add_event(obs.LISTENER_CLOSED,
                            "monitor listener on %s closed locally (%s); this does not confirm that "
                            "BIG-IP has marked the member down or that existing connections have finished"
                            % (self._addr, reason))

    # --- admin commands ---------------------------------------------------

    def change(self, target: str) -> dict:
        """Save the target state first; switch the listener only if the save
        succeeded. Success is reported only when both steps succeeded."""
        if not self._change_lock.acquire(blocking=False):
            with self._lock:
                p = self._pending
            if p:
                msg = ("another change to %s is in progress (%s since %s); try again later"
                       % (p["target"], p["phase"], fmt_time(p["since"])))
            else:
                msg = "another state change is in progress; try again later"
            return reply(False, BUSY, msg)
        try:
            return self._change(target)
        finally:
            with self._lock:
                self._pending = None
            self._change_lock.release()

    def _change(self, target: str) -> dict:
        with self._lock:
            self._pending = {"target": target, "phase": "saving the state file", "since": now()}
        try:
            self._write_state(self.cfg.state_file, target)
        except (OSError, ValueError) as e:
            error = getattr(e, "strerror", None) or str(e)
            with self._lock:
                self._last_save_error = error
                current = state.ONLINE if self._listener else state.OFFLINE
            msg = ("could not save %s to the state file %s: %s; the listener was left unchanged (%s)"
                   % (target, self.cfg.state_file, error, current))
            self._obs.add_event(obs.SAVE_FAILED, msg)
            return reply(False, SAVE_FAILED, msg)

        with self._lock:
            self._saved = target
            self._saved_note = "saved by an admin command at " + fmt_time(now())
            self._last_save_error = ""
            self._pending["phase"] = "switching the listener"
            is_open = self._listener is not None
        self._obs.add_event(obs.STATE_SAVED, "saved %s to the state file %s"
                            % (target, self.cfg.state_file))

        if target == state.ONLINE:
            if is_open:
                return reply(True, OK, "ONLINE: state saved; the monitor listener on %s was already open"
                             % self._addr)
            if not self._open_listener():
                msg = ("MISMATCH: ONLINE was saved to the state file, but the monitor listener on %s "
                       "could not be opened: %s; the daemon will keep retrying every %s"
                       % (self._addr, self._listen_error, format_duration(self.cfg.rebind_interval)))
                self._obs.add_event(obs.MISMATCH, msg)
                return reply(False, MISMATCH, msg)
            return reply(True, OK, "ONLINE: state saved and the monitor listener on %s is open"
                         % self._addr)

        if not is_open:
            return reply(True, OK, "OFFLINE: state saved; the monitor listener on %s was already closed"
                         % self._addr)
        self._close_listener("admin command")
        return reply(True, OK, "OFFLINE: state saved and the monitor listener on %s is closed locally. "
                     "BIG-IP marks the member down only after its monitor times out; existing "
                     "connections are not touched" % self._addr)

    def status(self) -> dict:
        """A snapshot. Never waits for a change in progress."""
        with self._lock:
            listener = self._listener
            st = {
                "version": __version__,
                "now": now(),
                "started_at": self._started_at,
                "listen_addr": self._addr,
                "listening": listener is not None,
                "listening_since": self._listening_since if listener else 0.0,
                "listen_error": self._listen_error,
                "accept_errors": listener.accept_errors if listener else 0,
                "state_file": self.cfg.state_file,
                "saved": self._saved or "UNKNOWN",
                "saved_note": self._saved_note,
                "last_save_error": self._last_save_error,
                "pending": dict(self._pending) if self._pending else None,
            }
        st["consistent"] = st["saved"] != "UNKNOWN" and (st["saved"] == state.ONLINE) == st["listening"]
        st["monitor_timeout"] = format_duration(self.cfg.monitor_timeout)
        st.update(self._obs.snapshot())
        st["log_dropped"] = self._log.dropped
        return st

    def shutdown(self) -> None:
        """Close the listener without changing the state file."""
        self._obs.add_event(obs.STOPPING, "readygate is stopping; the state file is not changed")
        with self._lock:
            listener, self._listener = self._listener, None
        if listener:
            listener.close()


class _ControlHandler(socketserver.StreamRequestHandler):
    timeout = 10  # seconds, per client

    def handle(self):
        try:
            line = self.rfile.readline(64 * 1024)
            req = json.loads(line)
            resp = self.server.dispatch(req)
        except (OSError, ValueError, AttributeError):
            resp = reply(False, BAD_REQUEST, "invalid request")
        try:
            self.wfile.write(json.dumps(resp).encode("ascii") + b"\n")
        except OSError:
            pass  # the client gave up


class ControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Serves admin requests on a Unix socket, one thread per client."""

    daemon_threads = True

    def __init__(self, path: str, manager: Manager, observer: Observer):
        self.manager = manager
        self.observer = observer
        os.makedirs(os.path.dirname(path) or ".", mode=0o750, exist_ok=True)
        _remove_stale_socket(path)
        super().__init__(path, _ControlHandler)
        os.chmod(path, 0o660)

    def dispatch(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "status":
            return reply(True, OK, status=self.manager.status())
        if cmd in ("online", "offline"):
            return self.manager.change(cmd.upper())
        if cmd == "events":
            return reply(True, OK, events=self.observer.events(int(req.get("events", 0))))
        return reply(False, BAD_REQUEST, "unknown command %r" % cmd)


def _remove_stale_socket(path: str) -> None:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise OSError("control socket path %s exists and is not a socket" % path)
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(path)
    except OSError:
        os.unlink(path)  # left over from a previous run
        return
    finally:
        probe.close()
    raise OSError("another readygate daemon is already serving %s" % path)


def serve(cfg: Config) -> int:
    """Run the daemon until SIGTERM or SIGINT."""
    logger = Logger(2, cfg.log_queue)  # stderr, collected by journald
    logger.start()
    observer = Observer(logger, cfg.record_queue, cfg.monitor_timeout, cfg.max_sources,
                        cfg.event_history, cfg.monitor_sources)
    stop = threading.Event()
    threading.Thread(target=observer.run, args=(stop,), name="observer", daemon=True).start()

    manager = Manager(cfg, observer, logger)
    try:
        server = ControlServer(cfg.control_socket, manager, observer)
    except OSError as e:
        logger.error("cannot open control socket: %s" % (e.strerror or e))
        logger.close(1)
        return 1
    threading.Thread(target=server.serve_forever, name="control", daemon=True).start()

    manager.start()
    threading.Thread(target=manager.run_rebind, args=(stop,), name="rebind", daemon=True).start()

    received = []

    def on_signal(signum, frame):
        received.append(signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while not stop.wait(1):
        pass
    logger.info("received %s; shutting down" % received[0])
    manager.shutdown()
    server.server_close()
    try:
        os.unlink(cfg.control_socket)
    except OSError:
        pass
    logger.close(2)
    # Do not wait for threads that may be stuck (for example a state save).
    os._exit(0)
