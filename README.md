# ReadyGate (Python)

ReadyGate is a small resident TCP responder for BIG-IP health monitors. It
lets a server administrator ask BIG-IP to stop or resume sending **new**
connections to this server with a local command only.

- **ONLINE**: the monitor port accepts TCP connections, so the BIG-IP TCP
  monitor succeeds.
- **OFFLINE**: the monitor port is closed, so the monitor fails and BIG-IP
  stops sending new connections after its monitor timeout.

In both states the process keeps running under systemd. ReadyGate never
touches business traffic or existing connections; it only opens and closes
its own listening socket.

This is the Python version of
[readygate-go](https://github.com/showtatsu/readygate-go) with the same
behaviour, configuration and state file. It uses only the Python standard
library (Python 3.9 or later) and is installed as one executable file.
See [docs/DESIGN.md](docs/DESIGN.md) for the design.

## What the monitor response depends on

The accept thread only accepts, reads the clock and peer address, closes the
connection, and offers a record to a bounded in-memory queue without waiting.
It depends on the kernel TCP stack, the Python interpreter and the process
being alive. It does not wait for the state file, logging, the admin socket,
DNS, or any lock held during I/O. If logging or recording falls behind,
entries are dropped and counted instead of delaying the response.

## Install

Requires `/usr/bin/python3` (3.9 or later). From a release tarball
(`readygate-<version>.tar.gz`):

```sh
tar xzf readygate-v0.1.0.tar.gz
cd readygate-v0.1.0
sudo install -m 0755 readygate /usr/local/bin/readygate
sudo install -D -m 0644 packaging/readygate.sysusers /usr/lib/sysusers.d/readygate.conf
sudo install -D -m 0644 packaging/readygate.service /etc/systemd/system/readygate.service
sudo install -D -m 0644 packaging/readygate.conf /etc/readygate/readygate.conf   # first install only
sudo systemd-sysusers
sudo systemctl daemon-reload
sudo systemctl enable --now readygate
```

From source: `make build && sudo make install`, then the `systemd-sysusers`,
`daemon-reload` and `enable --now` steps above.

A fresh install has no state file, so ReadyGate starts **OFFLINE**. Run
`sudo readygate online` when the server is ready to receive traffic.

## Running in a container

A `Dockerfile` is included. The image runs `readygate serve` as an
unprivileged user with `LANG=C`, keeps the state file on a volume, and needs
only the Python standard library.

```sh
docker build -t readygate --build-arg VERSION=v0.1.0 .
docker run -d --name readygate --network host --restart always \
    -v readygate-state:/var/lib/readygate readygate
docker exec readygate readygate online
docker exec readygate readygate status
```

Or with Compose (`compose.yaml` uses the same settings):

```sh
docker compose up -d
docker compose exec readygate readygate online
```

**Use `--network host`.** Do not publish the port with `-p`. With `-p`,
Docker's port proxy (and the port forwarders of rootless Docker and Podman)
accepts the TCP connection on the host even while ReadyGate is OFFLINE, so a
BIG-IP TCP monitor can still succeed, and the source addresses ReadyGate sees
are the proxy's, not BIG-IP's. Both were checked: with `-p`, a connection to
the published port succeeded while ReadyGate was OFFLINE.

- **State across restarts:** the state file is in the
  `/var/lib/readygate` volume, so the last ONLINE/OFFLINE change survives
  `docker restart`, re-creating the container and host reboots
  (`--restart always`). A new, empty volume starts OFFLINE. If you use a
  bind mount instead of a named volume, make the directory writable by the
  container user (`docker run --rm --entrypoint id readygate` shows its uid).
- **Configuration:** the image contains the default
  `/etc/readygate/readygate.conf`. To change it, mount your own file there
  (`-v /etc/readygate/readygate.conf:/etc/readygate/readygate.conf:ro`). Keep
  `control_socket` inside the container so that `docker exec readygate
  readygate ...` works.
- **Logs:** events go to the container log (`docker logs readygate`). Like
  the journal, a stuck or slow log driver cannot delay the monitor response.
- **Health check:** the container is healthy while the daemon answers admin
  commands, in both ONLINE and OFFLINE. It does not mean ONLINE.
- **Stopping:** `docker stop` sends SIGTERM; the listener closes and the
  state file is left unchanged, as with systemd.

## BIG-IP side

Create a TCP monitor (or tcp_half_open) whose alias port is the ReadyGate port
(default 10080) and add it to the pool members together with the existing
monitors. Set `monitor_timeout` in the ReadyGate configuration to the BIG-IP
monitor timeout (default 16s) and, optionally, list the BIG-IP self IPs in
`monitor_sources`.

## Commands

All input and output is English and ReadyGate runs with `LANG=C`.

```
readygate status            Show listener state, saved state, monitor sources
readygate online            Save ONLINE, then open the monitor listener
readygate offline           Save OFFLINE, then close the monitor listener
readygate events [-n N]     Show recent events
readygate help | version
```

`status` and `events` accept `--json`. All commands accept `--config PATH`
(default `/etc/readygate/readygate.conf`) and `--socket PATH`.

Exit status: `0` success, `1` error (daemon unreachable, state not saved,
another change in progress), `2` usage error, `3` mismatch (saved state and
listener differ, or no valid saved state).

### How a change works

1. The target state is written to the state file (temporary file, fsync,
   rename, directory fsync).
2. Only after the save succeeds is the listener opened or closed.
3. Success is reported only when both steps succeeded.

| Situation | Result |
|---|---|
| Save fails | Error; the listener is left as it was. |
| Save is slow | The command times out with "result unknown"; the listener is left as it was until the save finishes. Other change requests fail with "busy". `status` keeps working and shows the change in progress. |
| Saved, but the port cannot be bound | `MISMATCH` (exit 3). The daemon retries every `rebind_interval`; `status` shows the mismatch until it is resolved. |

`offline` reports that the listener is **closed locally**. It does not mean
BIG-IP has already marked the member down, or that existing connections have
finished. Check BIG-IP and the application for that.

### Startup state

The state file (`/var/lib/readygate/state`) holds one line, `ONLINE` or
`OFFLINE`, and keeps the last successful change across reboots. You may edit
it by hand while the daemon is stopped. If the file is missing, invalid, or
cannot be read within `startup_state_timeout`, ReadyGate starts OFFLINE.
Stopping the daemon does not change the file.

### Observation

`readygate status` shows, per monitor source address, the last connection
time, the connection count and whether it is OK, LOST or WAITING.
`readygate events` shows listener changes, save failures, mismatches and
monitor lost/recovered times. The same events go to the journal
(`journalctl -u readygate`). A source is LOST after `monitor_timeout` without
a connection while ONLINE. Nothing is reported as lost while OFFLINE, because
connection attempts cannot be observed when the port is closed.

## Testing

```
make lint    # byte-compile, and ruff if installed
make test    # unit tests
make e2e     # end-to-end tests with the real daemon (Linux)
```

The end-to-end tests run every command with `LANG=C LC_ALL=C` and check:

- **Stuck log and stuck save while ONLINE**: the daemon's stderr is a 4 KiB
  pipe that nobody reads, and the state file save is blocked by a FIFO that
  nobody reads. Eight workers then connect continuously for 10 seconds. Last
  run: 15,481 connections, 0 failures (Python 3.13; 15,442 and 0 on 3.9).
  During this, `status` answers, shows the pending change and dropped log
  messages, and a second change is rejected as busy. After the save fails,
  the listener is still ONLINE.
- **OFFLINE survives a restart**: after `offline`, the daemon is killed with
  SIGKILL and started again; it comes back OFFLINE. ONLINE also survives, and
  a missing or broken state file starts OFFLINE.
- **Monitor lost and recovered**: a silent source is reported lost and then
  recovered, an expected source that never connects is reported lost, and
  nothing is reported lost while OFFLINE.
- **Port in use**: `online` reports MISMATCH, and the daemon opens the port
  once it is free.

`rgprobe` (built by `make build`) is a pseudo BIG-IP monitor for manual tests:

```
bin/rgprobe --addr 127.0.0.1:10080 --workers 4 --interval 0.05 --duration 60
```

## Releasing

Push a tag such as `v0.1.0`. The release workflow runs the tests and publishes
a tarball with a SHA-256 checksum.
