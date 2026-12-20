# ReadyGate design (Python)

ReadyGate is a small resident TCP responder. BIG-IP points a TCP monitor at the
ReadyGate port. While ReadyGate is ONLINE the port accepts connections, so the
monitor succeeds. While ReadyGate is OFFLINE the port is closed, so the monitor
fails and BIG-IP stops sending new connections to the member. ReadyGate never
touches business traffic or existing connections. It only opens and closes its
own listening socket.

This is the Python version of
[readygate-go](https://github.com/showtatsu/readygate-go). Behaviour, commands,
configuration and file formats are the same; option names follow Python
conventions (`--config` instead of `-config`).

## Priority: keep answering the monitor

If ReadyGate stops answering while it should be ONLINE, BIG-IP takes a healthy
server out of the pool. The design therefore keeps the monitor path as small as
possible and makes every other part of the daemon unable to stall it.

### What the monitor path depends on

The monitor path is one thread (`listener.py`) running this loop:

1. `accept()` on the listening socket.
2. `time.time()` and the peer address returned by `accept()` (a numeric
   address; no name lookup).
3. `close()` the connection.
4. `Observer.record()`: increment a counter and `put_nowait()` a small tuple
   into a bounded `queue.Queue`. If the queue is full the record is dropped
   and counted.

It depends only on:

- the kernel TCP stack and the listening socket (backlog, file descriptors),
- the Python interpreter: the GIL and the memory allocator. Other threads that
  block in I/O (log writes, the state file save, admin clients) release the
  GIL, so they cannot stall the accept thread,
- the internal mutex of the record queue, which `queue.Queue` holds only for
  a few bytecodes and never during I/O,
- the process staying alive (systemd `Restart=always`).

It does **not** depend on, and never waits for:

- the state file or any other file (no file I/O at all),
- log output (stderr/journald),
- the control socket or admin commands,
- DNS or any external service (the listen address must be an IP literal),
- the observer lock or the manager locks.

### How the other parts are kept away from it

| Part | Can it stall? | Effect on the monitor path |
|---|---|---|
| Observer (`observer.py`: per-source last-seen, lost/recovered detection) | No I/O, short lock | Fed by the bounded queue. If it falls behind, records are dropped and counted. |
| Logger (`logger.py`) | stderr can block (journald slow, pipe full) | Lines go to a bounded queue. A single writer thread does the blocking write. When the queue is full, lines are dropped and the count is reported later. The standard `logging` module is not used because its handlers hold a lock while writing. |
| State file save (`state.py`) | Disk can be slow or hang | Runs only inside an admin change request. The listener is switched only after the save succeeds. A stuck save holds only the change lock, which is never waited for, so further change requests fail fast with "busy" and `status` keeps working. |
| Control socket (`daemon.py`) | Admin client can be slow | One thread per client with a 10 s timeout. |
| Startup state read | Disk can hang | Read in a helper thread with a timeout. If the state cannot be determined, start OFFLINE. |

Memory is bounded: the record queue, the log queue, the event history and the
number of tracked monitor sources all have fixed upper limits set in the
configuration.

## State handling

- The desired state is stored in the state file (default
  `/var/lib/readygate/state`) as a single line `ONLINE` or `OFFLINE`. The file
  can be written by hand before boot to choose the startup state.
- At startup the daemon reads the state file. If the file is missing, cannot be
  read, has invalid content, or the read does not finish within
  `startup_state_timeout`, the daemon runs OFFLINE.
- A change request (`readygate online|offline`) does:
  1. Save the target state (write temp file, fsync, rename, fsync directory).
  2. Only if the save succeeded, switch the listener.
  3. Report success only if both steps succeeded.
- If the save fails or is slow, the current listener is left as it is.
- If the save succeeded but the listener could not be opened (for example the
  port is in use), the command reports a MISMATCH and the daemon keeps retrying
  every `rebind_interval`. `readygate status` shows the mismatch until it is
  resolved.
- Stopping the daemon closes the listener but does not change the state file,
  so the next start returns to the last saved state.

## Observation

- Every accepted connection updates the last-seen time of its source address.
- A source is reported **lost** when the listener is open and no connection has
  arrived from it for `monitor_timeout`. It is reported **recovered** at its
  next connection. Lost detection is suspended while OFFLINE, because
  connection attempts cannot be observed when nothing is listening.
- Optional `monitor_sources` lists the expected BIG-IP monitor addresses so
  they are watched even before their first connection.
- Listener changes, save failures, mismatches and lost/recovered events are
  kept in an in-memory history (`readygate events`) and written to the log
  (journald).
- ReadyGate only reports what it can see locally. Closing the listener is shown
  as "closed locally", never as "removed from BIG-IP" or "connections drained".

## Source files

```
src/readygate/
  cli.py        readygate command: argument parsing, control client, output
  daemon.py     Manager (state + listener), control socket server, serve()
  listener.py   monitor listener (the accept loop)
  observer.py   bounded record queue, per-source tracking, event history
  logger.py     bounded asynchronous logger
  state.py      state file read/write
  config.py     configuration file parser
  timefmt.py    time formatting helpers
tests/
  test_unit.py  unit tests
  test_e2e.py   end-to-end tests with the real daemon
tools/rgprobe.py  pseudo BIG-IP monitor
```

Only the Python standard library is used (Python 3.9 or later).
