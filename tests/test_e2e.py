"""End-to-end tests that run the real daemon and commands (Linux only).

Every command runs with LANG=C LC_ALL=C and its output must be plain ASCII.
"""

import fcntl
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
F_SETPIPE_SZ = 1031


def c_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LANG", "LC_"))}
    env.update(LANG="C", LC_ALL="C", PYTHONPATH=SRC)
    return env


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dial(port, source=""):
    """Connect like a TCP monitor. Raises OSError on failure."""
    with socket.socket() as s:
        s.settimeout(1)
        if source:
            s.bind((source, 0))
        s.connect(("127.0.0.1", port))


def refused(port):
    try:
        dial(port)
    except OSError:
        return True
    return False


def probe(port, seconds, workers):
    """Connect continuously from several threads, like a very aggressive
    BIG-IP monitor. Returns (attempts, failures, first_error)."""
    counts = {"attempts": 0, "failures": 0, "first": None}
    lock = threading.Lock()
    end = time.time() + seconds

    def worker():
        while time.time() < end:
            try:
                dial(port)
                error = None
            except OSError as e:
                error = e
            with lock:
                counts["attempts"] += 1
                if error:
                    counts["failures"] += 1
                    counts["first"] = counts["first"] or error
            time.sleep(0.005)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return counts["attempts"], counts["failures"], counts["first"]


class Daemon:
    def __init__(self, test, extra=""):
        self.test = test
        self.dir = tempfile.mkdtemp(prefix="readygate-e2e-")
        test.addCleanup(shutil.rmtree, self.dir, True)
        test.addCleanup(self.kill)
        self.port = free_port()
        self.conf = self.path("readygate.conf")
        self.state = self.path("state")
        with open(self.conf, "w") as f:
            f.write("listen = 127.0.0.1:%d\nstate_file = %s\ncontrol_socket = %s\nlog_queue = 16\n%s"
                    % (self.port, self.state, self.path("readygate.sock"), extra))
        self.proc = None

    def path(self, name):
        return os.path.join(self.dir, name)

    def start(self, stderr=None):
        log = None
        if stderr is None:
            log = stderr = open(self.path("daemon.log"), "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "readygate", "serve", "--config", self.conf],
                                     env=c_env(), stderr=stderr)
        if log:
            log.close()
        deadline = time.time() + 10
        while self.run("status")[1] == 1:
            if time.time() > deadline:
                self.test.fail("daemon did not start")
            time.sleep(0.05)

    def kill(self):
        if self.proc:
            self.proc.kill()  # SIGKILL: no clean shutdown
            self.proc.wait()
            self.proc = None

    def run(self, *args):
        p = subprocess.run([sys.executable, "-m", "readygate", *args, "--config", self.conf],
                           env=c_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = p.stdout.decode("latin-1")
        if not out.isascii():
            self.test.fail("non-ASCII output from %s: %r" % (args, out))
        return out, p.returncode

    def must(self, want, *args):
        out, code = self.run(*args)
        if code != want:
            self.test.fail("readygate %s: exit %d, want %d\n%s" % (" ".join(args), code, want, out))
        return out

    def write_state(self, text):
        with open(self.state, "w") as f:
            f.write(text)


class EndToEnd(unittest.TestCase):
    def test_stuck_log_and_stuck_save_keep_monitor_answered(self):
        """While ONLINE, the log output (a 4 KiB stderr pipe nobody reads) and
        the state save (temporary file replaced by a FIFO nobody reads) are
        both stuck. Monitor connections must keep succeeding."""
        d = Daemon(self, "monitor_timeout = 30s\n")
        d.write_state("ONLINE\n")
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        fcntl.fcntl(w, F_SETPIPE_SZ, 4096)
        d.start(stderr=w)
        os.close(w)

        # Fill the log: each new source address logs a line.
        for i in range(1, 121):
            dial(d.port, "127.0.%d.%d" % (i // 250, i % 250 + 1))

        # Stick the state save.
        fifo = d.path(".state.tmp")
        os.mkfifo(fifo)
        out = d.must(1, "offline", "--timeout", "2s")
        self.assertIn("result of the offline request is unknown", out)

        attempts, failures, first = probe(d.port, 10, 8)
        print("\ncontinuous probe for 10s with stuck log and stuck save: "
              "%d attempts, %d failures" % (attempts, failures))
        self.assertEqual(failures, 0, "first error: %s" % first)
        self.assertGreater(attempts, 1000)

        st = d.must(0, "status")
        print("status during the stuck save:\n" + "\n".join(st.splitlines()[:6]))
        self.assertIn("Listener:      ONLINE", st)
        self.assertIn("Change:        to OFFLINE in progress (saving the state file", st)
        self.assertIn("Consistency:   OK", st)
        self.assertNotIn("log messages dropped 0,", st)
        self.assertIn("another change to OFFLINE is in progress", d.must(1, "online"))

        # Release the FIFO. fsync on a FIFO fails, so the save fails and the
        # listener must stay ONLINE.
        def drain():
            with open(fifo, "rb") as f:
                f.read()
        threading.Thread(target=drain, daemon=True).start()
        deadline = time.time() + 5
        while "Change:        none in progress" not in st:
            self.assertLess(time.time(), deadline, "change did not finish:\n" + st)
            time.sleep(0.1)
            st = d.must(0, "status")
        self.assertIn("Listener:      ONLINE", st)
        self.assertIn("Last save error:", st)
        dial(d.port)

        # With the FIFO gone, OFFLINE succeeds and the port is closed.
        if os.path.exists(fifo):
            os.unlink(fifo)
        print("offline: " + d.must(0, "offline"))
        self.assertTrue(refused(d.port))

    def test_offline_survives_restart(self):
        d = Daemon(self)
        d.start()
        # No state file yet: undetermined means OFFLINE.
        out = d.must(3, "status")
        self.assertIn("Saved state:   UNKNOWN", out)
        self.assertIn("Listener:      OFFLINE", out)

        d.must(0, "online")
        dial(d.port)
        d.must(0, "offline")

        d.kill()  # as after a crash or an OS reboot
        d.start()
        out = d.must(0, "status")
        self.assertIn("Saved state:   OFFLINE", out)
        self.assertIn("Listener:      OFFLINE", out)
        self.assertTrue(refused(d.port))

        d.must(0, "online")
        d.kill()
        d.start()
        self.assertIn("Listener:      ONLINE", d.must(0, "status"))

        # A broken state file means OFFLINE.
        d.kill()
        d.write_state("MAYBE\n")
        d.start()
        self.assertIn("Listener:      OFFLINE", d.must(3, "status"))

    def test_monitor_lost_and_recovered(self):
        d = Daemon(self, "monitor_timeout = 1s\nmonitor_sources = 127.0.0.1, 127.0.0.2\n")
        d.start()
        d.must(0, "offline")
        time.sleep(2.5)
        self.assertNotIn("monitor-lost", d.must(0, "events", "-n", "0"), "lost reported while OFFLINE")

        d.must(0, "online")
        for _ in range(5):
            dial(d.port, "127.0.0.1")
            time.sleep(0.2)
        time.sleep(2.5)  # silence longer than monitor_timeout
        st = d.must(0, "status")
        self.assertRegex(st, r"127\.0\.0\.1 +LOST")

        dial(d.port, "127.0.0.1")
        time.sleep(0.3)
        ev = d.must(0, "events", "-n", "0")
        print("\nevents:\n" + ev)
        self.assertIn("monitor-lost        no monitor connection from 127.0.0.1 for 1s", ev)
        self.assertIn("monitor-recovered   monitor connections from 127.0.0.1 resumed", ev)
        self.assertIn("monitor-lost        no monitor connection from 127.0.0.2 within 1s "
                      "after the listener opened", ev)
        with open(d.path("daemon.log")) as f:
            self.assertIn("warn monitor-lost: no monitor connection from 127.0.0.1", f.read())

    def test_help_and_errors_with_lang_c(self):
        d = Daemon(self)
        self.assertIn("Usage: readygate", d.must(0, "help"))
        d.must(2, "bogus")
        self.assertIn("cannot connect to the readygate daemon", d.must(1, "status"))

    def test_port_in_use_is_a_mismatch(self):
        d = Daemon(self, "rebind_interval = 200ms\n")
        d.start()
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", d.port))
        blocker.listen()
        out = d.must(3, "online")
        self.assertIn("MISMATCH: ONLINE was saved", out)
        self.assertIn("MISMATCH - saved state is ONLINE", d.must(3, "status"))
        blocker.close()
        time.sleep(0.6)  # the daemon retries every rebind_interval
        self.assertIn("Consistency:   OK", d.must(0, "status"))
        dial(d.port)


if __name__ == "__main__":
    unittest.main()
