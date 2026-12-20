"""The readygate command: runs the daemon or talks to it."""

import argparse
import json
import socket
import sys

from . import __version__, config, daemon
from .timefmt import fmt_span, fmt_time

EXIT_OK = 0
EXIT_ERROR = 1     # daemon unreachable, state not saved, another change running
EXIT_USAGE = 2
EXIT_MISMATCH = 3  # saved state and listener differ, or state unknown

USAGE = """\
Usage: readygate <command> [options]

Commands:
  serve      Run the daemon (normally started by systemd).
  status     Show the listener state, the saved state and monitor sources.
  online     Save ONLINE, then open the monitor listener.
  offline    Save OFFLINE, then close the monitor listener.
  events     Show recent events (listener changes, monitor lost/recovered).
  version    Show the version.
  help       Show this help.

Common options:
  --config PATH   Configuration file (default /etc/readygate/readygate.conf).
  --socket PATH   Control socket (overrides control_socket in the config).

Options for status and events:
  --json          Print JSON instead of text (times are seconds since the epoch).
Options for events:
  -n N            Number of events to show (default 20, 0 for all kept).
Options for online and offline:
  --timeout D     How long to wait for the daemon (default 15s).

Exit status:
  0  success
  1  error (daemon unreachable, state file not saved, another change running)
  2  usage error
  3  mismatch (saved state and listener state differ, or state unknown)

ONLINE means the monitor port accepts TCP connections. OFFLINE means the port
is closed. readygate only opens and closes its own listening socket; it does
not touch business traffic or existing connections, and it cannot tell
whether BIG-IP has already marked the member up or down.
"""

COMMANDS = ("serve", "status", "online", "offline", "events", "version", "help")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("readygate: %s\nRun \"readygate help\" for usage.\n" % message)
        sys.exit(EXIT_USAGE)


def parse_args(argv):
    p = _Parser(prog="readygate", add_help=False, allow_abbrev=False)
    p.add_argument("command", nargs="?")
    p.add_argument("-h", "--help", action="store_true")
    p.add_argument("--version", action="store_true")
    p.add_argument("--config", default=config.DEFAULT_PATH)
    p.add_argument("--socket")
    p.add_argument("--json", action="store_true")
    p.add_argument("-n", type=int, default=20)
    p.add_argument("--timeout", type=config.parse_duration, default=15.0)
    args = p.parse_args(argv)
    if args.help:
        args.command = "help"
    elif args.version:
        args.command = "version"
    if args.command not in COMMANDS:
        p.error("unknown command %r" % args.command if args.command else "no command given")
    return args


def call(socket_path: str, request: dict, timeout: float) -> dict:
    """Send one JSON request line and read one JSON response line."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        try:
            s.connect(socket_path)
        except OSError as e:
            raise RuntimeError("cannot connect to the readygate daemon at %s: %s"
                               % (socket_path, e.strerror or e)) from None
        try:
            s.sendall(json.dumps(request).encode("ascii") + b"\n")
            line = s.makefile("rb").readline()
        except OSError as e:
            raise RuntimeError("no response from the readygate daemon within %s: %s"
                               % (fmt_span(timeout), e.strerror or e)) from None
        if not line:
            raise RuntimeError("the readygate daemon closed the connection without a response")
        try:
            return json.loads(line)
        except ValueError:
            raise RuntimeError("invalid response from the readygate daemon") from None
    finally:
        s.close()


def main(argv=None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    out, err = sys.stdout, sys.stderr

    if args.command == "help":
        out.write(USAGE)
        return EXIT_OK
    if args.command == "version":
        out.write("readygate %s\n" % __version__)
        return EXIT_OK

    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        err.write("readygate: cannot load configuration: %s\n" % e)
        return EXIT_ERROR
    if args.socket:
        cfg.control_socket = args.socket

    if args.command == "serve":
        return daemon.serve(cfg)

    try:
        if args.command == "status":
            resp = call(cfg.control_socket, {"cmd": "status"}, 5)
            st = resp["status"]
            out.write(json.dumps(st, indent=2) + "\n" if args.json else format_status(st))
            return EXIT_OK if st["consistent"] else EXIT_MISMATCH
        if args.command == "events":
            resp = call(cfg.control_socket, {"cmd": "events", "events": args.n}, 5)
            out.write(json.dumps(resp["events"], indent=2) + "\n" if args.json
                      else format_events(resp["events"]))
            return EXIT_OK
        resp = call(cfg.control_socket, {"cmd": args.command}, args.timeout)  # online/offline
    except RuntimeError as e:
        err.write("readygate: %s\n" % e)
        if args.command in ("online", "offline"):
            err.write('readygate: the result of the %s request is unknown; run "readygate status" '
                      "to check\n" % args.command)
        return EXIT_ERROR

    if resp["ok"]:
        out.write(resp["message"] + "\n")
        return EXIT_OK
    err.write("readygate: %s\n" % resp["message"])
    return EXIT_MISMATCH if resp["code"] == daemon.MISMATCH else EXIT_ERROR


def format_status(st: dict) -> str:
    lines = []
    add = lines.append
    if st["listening"]:
        add("Listener:      ONLINE - accepting monitor connections on %s since %s"
            % (st["listen_addr"], fmt_time(st["listening_since"])))
    else:
        add("Listener:      OFFLINE - not listening on %s; connection attempts cannot be observed"
            % st["listen_addr"])
    if st["listen_error"]:
        add("Listen error:  %s" % st["listen_error"])
    add("Saved state:   %s (%s)" % (st["saved"], st["state_file"]))
    if st["saved_note"]:
        add("               %s" % st["saved_note"])
    if st["last_save_error"]:
        add("Last save error: %s" % st["last_save_error"])
    if st["consistent"]:
        add("Consistency:   OK - listener matches the saved state")
    elif st["saved"] == "UNKNOWN":
        add('Consistency:   UNKNOWN - no valid saved state; running OFFLINE. '
            'Run "readygate online" or "readygate offline" to set it')
    else:
        add("Consistency:   MISMATCH - saved state is %s but the listener is %s"
            % (st["saved"], "ONLINE (open)" if st["listening"] else "OFFLINE (closed)"))
    p = st["pending"]
    if p:
        add("Change:        to %s in progress (%s since %s)"
            % (p["target"], p["phase"], fmt_time(p["since"])))
    else:
        add("Change:        none in progress")
    add("Daemon:        readygate %s, started %s" % (st["version"], fmt_time(st["started_at"])))
    add("Monitor sources (lost after %s without a connection while ONLINE):" % st["monitor_timeout"])
    if not st["sources"]:
        add("  none seen yet")
    for s in st["sources"]:
        ago = " (%s ago)" % fmt_span(st["now"] - s["last_seen"]) if s["last_seen"] else ""
        add("  %-39s %-7s last %s%s, connections %d%s"
            % (s["addr"], s["status"], fmt_time(s["last_seen"]), ago, s["connections"],
               " expected" if s["expected"] else ""))
        if s["status"] == "LOST":
            add("  %-39s         lost since %s" % ("", fmt_time(s["lost_since"])))
        elif s["last_recovered"]:
            add("  %-39s         last lost %s, recovered %s"
                % ("", fmt_time(s["last_lost"]), fmt_time(s["last_recovered"])))
    add("Counters:      accepted %d, records dropped %d, untracked %d, log messages dropped %d, "
        "accept errors %d" % (st["accepted"], st["records_dropped"], st["untracked_connections"],
                              st["log_dropped"], st["accept_errors"]))
    if st["untracked_connections"]:
        add("Note:          connections from more than max_sources (%d) addresses are not tracked"
            % st["max_sources"])
    if st["records_dropped"]:
        add("Note:          some connection records were dropped; last-seen times may be incomplete")
    add("Note:          the listener state is local only. It does not show whether BIG-IP has "
        "marked this member up or down, or whether existing connections have finished.")
    return "\n".join(lines) + "\n"


def format_events(events: list) -> str:
    if not events:
        return "no events\n"
    return "".join("%s  %-19s %s\n" % (fmt_time(e["time"]), e["kind"], e["message"])
                   for e in events)
