---
paths:
  - "src/linuxcnc_grpc/*.py"
  - "tests/mock_server.py"
---

**Thread Safety**: `LinuxCNCServiceServicer` has these locks (see "Command helper process"
and "Stops first" in `command-helper.md` and `stops-first.md` for why):
- `_lock`, the state lock (an RLock), guards `_stat`, `_error_channel`, the connection state
  (`_connected` is read lock-free by `_abort_if_disconnected`; it only goes False to True) and
  the replacement state of the status and error channels. It is held across a status read:
  two polls, at most one read timeout (`STATUS_READ_TIMEOUT`, 0.1 s by default, 0.01 to 3600 s
  or `off` with `--status-read-timeout`) when LinuxCNC's task holds the status buffer. Never across a
  send. **Nothing on a stop's way to the writer takes it** (see "Stops first").
- `_dispatch_lock` (an RLock) guards what WaitComplete follows: `_latest_dispatch_record`,
  `_issued_linuxcnc_serials`, `_outstanding_dispatch`, `_latest_outcome_unknown`. Never held
  across a read or a send. `_connection_generation` is incremented inside it (with the state
  lock and the turn held too).
- `_command_lock` is the turn to write to LinuxCNC, given out by a `CommandScheduler`
  (`command_scheduler.py`, see "Stops first"): stops first, other commands in ticket order,
  connects behind stops and ahead of commands. It is held for one whole command (every message
  of it) and, only to publish (assignments, the hold decision, the health listener), by a
  connect, so commands go to
  LinuxCNC one at a time and the command channel (`_command_channel`) is never replaced under a
  command. **No holder of the turn reads the status, takes the state lock or starts a command
  helper**: what a command that is not a stop needs of them it does before it waits for the
  turn (`_prepare_before_the_turn`, see "Stops first").
- `_response_serial_lock` (the response serial counter), `_connect_serializer` (one connect at
  a time), `_gone_lock` (sets `_linuxcnc_gone_reason` once).
- The scheduler's own mutex (a condition) is the innermost lock: `_poll_status` reports the
  echo serial to it with the state lock held, `_send_holding_the_turn` records a stop in the
  hold with the turn held, and nothing under it takes a servicer lock (the give-up callback
  only reads flags and asks `context.is_active()`).
- Order: turn, state lock, dispatch lock, scheduler mutex. A connect needs the turn and the
  state lock together; it takes the state lock first and then only *tries* for the turn
  (`acquire(blocking=False)`), giving the state lock back and waiting
  (`wait_until_turn_may_be_free`) when the turn is taken, so it never waits for the turn
  holding the state lock. A holder of the turn that finds LinuxCNC gone does not wait for the
  state lock either (`_declare_linuxcnc_gone(holding_the_turn=True)` only sets the reason under
  `_gone_lock`; the listener, waking the streams and ending the error delivery are all done by
  the reporting thread under the state lock). Nothing that holds the
  state lock may call `_connect`/`_reconnect` (GetStatus and StreamStatus call `_reconnect`
  after their `with self._lock` block has ended).
- **LinuxCNC's binding holds the interpreter lock while a status read waits** for the status
  buffer, so for that time no thread of the server runs at all, whatever locks it takes.
  Measured with `--status-read-timeout 10` during a natural hit: `GetServerInfo` (no lock)
  took 9.5 s; an E-stop's handler started when the read ended. At the default 0.1 s this is
  the whole cost of a hit to a stop (see "Stops first").
- **LinuxCNC's INI reader holds the interpreter lock too** (`linuxcnc.ini(path)` and `.find`:
  `Ini_init`/`Ini_find` in `emcmodule.cc` call `IniFile::Open`/`Find` with no
  `Py_BEGIN_ALLOW_THREADS`, and `Find` rewinds and rescans the file for every key). Reproduced
  with a stand-in that holds the lock for 2 s: an E-stop answered after 2.02 s instead of
  0.014 s. So **the INI file is read in one place, once per connection, and no read is started while the last status the server has shows the machine in cycle** (see "INI settings"). This is best effort, and the gap is accepted
  by decision: the gate decides from a status already read, so a cycle that starts between
  that status and the read (a GUI jog, a command just handed off, the next of several MDI
  lines) is not excluded, and any read that runs stops the whole process, stops included, for
  as long as the file system takes. We do not parse the INI file's settings ourselves, nor read
  it in a child process, by decision (the one exception is the `NML_FILE` lookup, a minimal
  scan of `[LINUXCNC]`/`[EMC]`, see "INI settings"): a parser of our own must match `IniFile::Find` exactly (first
  match, comments, whitespace, continuation), and a mismatch would report a different machine
  configuration than LinuxCNC runs with. So the server reads rarely and not in cycle, and
  documents the gap (keep the INI on local storage).
- Streaming RPCs (`StreamStatus`, `StreamErrors`) hold the state lock only during poll/map
  operations, releasing it before waiting and `yield` to avoid blocking other threads.

**Streaming waits**: no stream sleeps through its interval. Each stream occupies a worker
thread (32 by default, 10 when this was measured), and a client that asked for a huge interval and went away used to
hold its thread for the whole interval; ten such calls blocked every RPC.
- `LinuxCNCService.StreamStatus` creates a `threading.Event`, registers it with
  `context.add_callback(event.set)` (gRPC runs the callback when the RPC ends for any reason:
  cancel, disconnect, deadline, server stop) and waits with `event.wait(interval)`. If
  `add_callback` returns False the RPC is already over and the handler returns. The event is
  also kept in `_stream_wake_events`, and `close()` sets them all. The stream registers its
  event *before* checking `_stop_requested`, and `close()` sets the flag before the events, so
  a stream starting during `close()` sees one or the other.
- `HalService.StreamStatus` and `WatchValues` use `watch_for_cancellation(context)` in
  `hal_service.py`, the same `add_callback` + `Event.wait` (the HAL servicer has no `close()`).
- `interval_ms` of 0 or less means 100 ms. Anything above 60 s is clamped, not rejected:
  `MAX_STREAM_STATUS_INTERVAL_MS` (60000) in `linuxcnc_service.py`,
  `MAX_STREAM_INTERVAL_SECONDS` (60.0) in `hal_service.py` (`stream_interval_seconds`). Keep the
  two equal. `tests/mock_server.py` mirrors both the clamp and the wait.
- Measured with the single pool of 10 workers the server had before the worker budget: 10
  concurrent streams of any kind (StreamStatus, StreamErrors, the HAL streams, or health
  watchers under grpcio-health-checking's blocking variant) occupied all 10 worker threads,
  and every other RPC then waited until one ended: with 10 StreamStatus streams open, Check
  and GetServerInfo answered `DEADLINE_EXCEEDED` at a 2 s deadline. Since then the streams
  and WaitComplete are capped by `LongLivedCallBudget` (26 at the default 32 workers) and
  health `Watch` by the health servicer (4), which leaves two general threads for short
  calls, and SendCommand has its own pool (see "Stops first", the worker budget, and "Health
  service"). The WebSocket bridge forwards at most half of the server's streams and
  WaitComplete calls (`websocket_call_limits`, see "WebSocket bridge").
