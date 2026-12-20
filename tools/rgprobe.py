#!/usr/bin/python3
"""rgprobe: a pseudo BIG-IP TCP monitor for testing ReadyGate.

It connects to the target repeatedly from several threads and reports
successes, failures and the slowest connect time.
"""

import argparse
import socket
import sys
import threading
import time


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def main():
    p = argparse.ArgumentParser(description="Pseudo BIG-IP TCP monitor for ReadyGate tests.")
    p.add_argument("--addr", default="127.0.0.1:10080", help="target IP:port")
    p.add_argument("--workers", type=int, default=1, help="parallel workers")
    p.add_argument("--interval", type=float, default=0.1, help="seconds between connects per worker")
    p.add_argument("--timeout", type=float, default=1.0, help="connect timeout in seconds")
    p.add_argument("--duration", type=float, default=0, help="stop after N seconds (0: until Ctrl-C)")
    p.add_argument("--source", default="", help="local source IP (optional)")
    p.add_argument("--report", type=float, default=5, help="print a summary every N seconds")
    args = p.parse_args()

    host, _, port = args.addr.rpartition(":")
    target = (host.strip("[]"), int(port))
    stats = {"ok": 0, "fail": 0, "max": 0.0}
    lock = threading.Lock()
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            t0 = time.monotonic()
            try:
                with socket.create_connection(target, args.timeout,
                                              (args.source, 0) if args.source else None):
                    pass
                with lock:
                    stats["ok"] += 1
                    stats["max"] = max(stats["max"], time.monotonic() - t0)
            except OSError as e:
                with lock:
                    stats["fail"] += 1
                print("%s FAIL %s" % (stamp(), e), flush=True)
            stop.wait(args.interval)

    def summary():
        with lock:
            print("%s ok=%d fail=%d max_connect_latency=%.1fms"
                  % (stamp(), stats["ok"], stats["fail"], stats["max"] * 1000), flush=True)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(args.workers)]
    for t in threads:
        t.start()
    end = time.monotonic() + args.duration if args.duration else None
    try:
        while not end or time.monotonic() < end:
            time.sleep(min(args.report, end - time.monotonic()) if end else args.report)
            summary()
    except KeyboardInterrupt:
        pass
    stop.set()
    for t in threads:
        t.join()
    summary()
    return 1 if stats["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
