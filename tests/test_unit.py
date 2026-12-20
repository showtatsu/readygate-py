"""Unit tests for the parts of ReadyGate that do not need a running daemon."""

import os
import socket
import tempfile
import threading
import time
import unittest

from readygate import config, state
from readygate.daemon import BUSY, MISMATCH, OK, SAVE_FAILED, Manager
from readygate.logger import Logger
from readygate.observer import LOST, MONITOR_LOST, MONITOR_RECOVERED, WAITING, Observer


class NullLogger:
    dropped = 0

    def info(self, msg):
        pass

    warn = error = info


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ConfigTest(unittest.TestCase):
    def load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write(text)
        self.addCleanup(os.unlink, f.name)
        return config.load(f.name)

    def test_values(self):
        cfg = self.load("# comment\nlisten = [::]:9000\nmonitor_timeout = 1500ms\n"
                        "monitor_sources = 192.0.2.1, ::ffff:192.0.2.2  2001:db8::1\n")
        self.assertEqual(cfg.listen, ("::", 9000))
        self.assertEqual(cfg.monitor_timeout, 1.5)
        self.assertEqual(cfg.monitor_sources, ["192.0.2.1", "192.0.2.2", "2001:db8::1"])
        self.assertEqual(cfg.rebind_interval, 5.0)  # default kept

    def test_errors(self):
        for text, want in [
            ("listen = localhost:80\n", "host names are not allowed"),
            ("foo = 1\n", "unknown setting"),
            ("monitor_timeout = 500ms\n", "at least 1s"),
            ("monitor_timeout = 16\n", "duration"),
            ("monitor_sources = bigip1\n", "not an IP address"),
            ("just text\n", "key = value"),
        ]:
            with self.subTest(text=text):
                with self.assertRaisesRegex(config.ConfigError, want):
                    self.load(text)


class StateFileTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "state")

    def test_round_trip(self):
        for s in (state.ONLINE, state.OFFLINE):
            state.write(self.path, s)
            self.assertEqual(state.read(self.path), s)
        self.assertEqual(os.listdir(self.dir.name), ["state"])  # no temporary file left

    def test_invalid(self):
        for text in ("", "# only a comment\n", "MAYBE\n", "ONLINE\nOFFLINE\n"):
            with open(self.path, "w") as f:
                f.write(text)
            with self.assertRaises(ValueError):
                state.read(self.path)
        with open(self.path, "w") as f:
            f.write("  online  \n")
        self.assertEqual(state.read(self.path), state.ONLINE)

    def test_missing(self):
        with self.assertRaises(OSError):
            state.read(self.path)


class ObserverTest(unittest.TestCase):
    def test_lost_and_recovered(self):
        o = Observer(NullLogger(), 16, 10, 8, 100, expected=["192.0.2.9"])
        o.set_listening(True, 1000)
        o.record("192.0.2.1", 1001)
        with o._lock:
            o._drain()
            o._check_lost(1011)  # 10s after the last connection: still OK
            o._check_lost(1012)
        sources = {s["addr"]: s for s in o.snapshot()["sources"]}
        self.assertEqual(sources["192.0.2.1"]["status"], LOST)
        self.assertEqual(sources["192.0.2.1"]["lost_since"], 1011)
        self.assertEqual(sources["192.0.2.9"]["status"], LOST)  # expected but never seen

        o.record("192.0.2.1", 1020)
        sources = {s["addr"]: s for s in o.snapshot()["sources"]}
        self.assertEqual(sources["192.0.2.1"]["status"], "OK")
        self.assertEqual(sources["192.0.2.1"]["last_recovered"], 1020)
        kinds = [e["kind"] for e in o.events()]
        self.assertEqual(kinds.count(MONITOR_LOST), 2)
        self.assertEqual(kinds.count(MONITOR_RECOVERED), 1)

    def test_nothing_lost_while_closed(self):
        o = Observer(NullLogger(), 16, 10, 8, 100, expected=["192.0.2.9"])
        with o._lock:
            o._check_lost(time.time() + 100)
        self.assertEqual(o.snapshot()["sources"][0]["status"], WAITING)
        self.assertEqual(o.events(), [])

    def test_bounded(self):
        o = Observer(NullLogger(), 16, 10, 2, 10)
        for i in range(20):  # queue holds 16
            o.record("192.0.2.%d" % i, 1000)
        snap = o.snapshot()
        self.assertEqual(snap["accepted"], 20)
        self.assertEqual(snap["records_dropped"], 4)
        self.assertEqual(len(snap["sources"]), 2)
        self.assertEqual(snap["untracked_connections"], 14)
        self.assertLessEqual(len(o.events()), 10)


class LoggerTest(unittest.TestCase):
    def test_never_blocks_when_output_is_stuck(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        log = Logger(w, 16)
        log.start()
        start = time.monotonic()
        for i in range(5000):  # far more than the pipe and the queue hold
            log.info("message %d %s" % (i, "x" * 100))
        self.assertLess(time.monotonic() - start, 2)
        self.assertGreater(log.dropped, 0)


class ManagerTest(unittest.TestCase):
    def manager(self, write_state):
        cfg = config.Config(listen=("127.0.0.1", free_port()), state_file="/nonexistent/state")
        m = Manager(cfg, Observer(NullLogger(), 16, 16, 8, 100), NullLogger(),
                    read_state=lambda path: state.ONLINE, write_state=write_state)
        m.start()
        self.addCleanup(m.shutdown)
        return m

    def test_save_failure_leaves_listener(self):
        def fail(path, s):
            raise OSError(28, "No space left on device")
        m = self.manager(fail)
        resp = m.change(state.OFFLINE)
        self.assertEqual(resp["code"], SAVE_FAILED)
        self.assertIn("left unchanged (ONLINE)", resp["message"])
        st = m.status()
        self.assertTrue(st["listening"])
        self.assertTrue(st["consistent"])
        self.assertEqual(st["last_save_error"], "No space left on device")

    def test_slow_save_makes_others_busy_and_status_answers(self):
        release = threading.Event()
        m = self.manager(lambda path, s: release.wait(10))
        results = []
        t = threading.Thread(target=lambda: results.append(m.change(state.OFFLINE)))
        t.start()
        time.sleep(0.1)
        self.assertEqual(m.change(state.ONLINE)["code"], BUSY)
        st = m.status()
        self.assertTrue(st["listening"])  # not switched before the save finishes
        self.assertEqual(st["pending"]["target"], state.OFFLINE)
        release.set()
        t.join()
        self.assertEqual(results[0]["code"], OK)
        self.assertFalse(m.status()["listening"])

    def test_port_in_use_is_mismatch(self):
        m = self.manager(lambda path, s: None)
        m.change(state.OFFLINE)
        with socket.socket() as blocker:
            blocker.bind(m.cfg.listen)
            blocker.listen()
            resp = m.change(state.ONLINE)
        self.assertEqual(resp["code"], MISMATCH)
        self.assertFalse(m.status()["consistent"])


if __name__ == "__main__":
    unittest.main()
