---
paths:
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "src/linuxcnc_grpc/command_helper*.py"
  - "tests/test_command_helper.py"
  - "tests/helper_stand_in/**"
  - "src/linuxcnc_grpc/__init__.py"
---

**Command helper process (`command_helper.py`, `command_helper_process.py`)**. Measured on
the LinuxCNC 2.9.4 simulator (Debian's `linuxcnc-uspace` 2.9.4 package; CI's e2e job builds LinuxCNC from source instead, see CI/CD) with the task process
`milltask` frozen by `SIGSTOP`. Do not change anything here without measuring again.
- **What LinuxCNC does.** A `linuxcnc.command()` method writes its message to the command
  queue (one FIFO for all clients; the write assigns the serial) and then waits for the task
  to echo the serial, for at most 5.0 s (a compile-time constant), **without releasing the
  GIL**. Then it returns normally. The command stays queued and runs when the task runs again
  (35 ms after `SIGCONT`, in order when several were queued). `SendCommand` answered after
  5.01 s, and `coolant` (two messages) after 10.02 s, `RCS_DONE`, `acknowledged` false. A feed
  override sent 0.5 s after a mode change returned after 9.5 s (its turn, then its own wait),
  both `acknowledged` false. `stat.poll()` returns at once,
  **unless the task was stopped while it held the status buffer's semaphore** (1.5 to 2.0 %
  of stops; see "A task stopped while it holds a buffer"); then the echo wait in the
  helper takes 5.1 s instead of 5 (each of its peeks waits the 0.1 s read timeout), and
  before the private NML file it took 10 to 14 s. The "serial did not move" refusal fires
  only when the queue is full (the write fails), or when the task holds the command
  buffer's semaphore for the whole write timeout (10 s, unchanged: `not_sent` true).
- **What that did to the server.** One send stalled every thread for 5 s (10 s for a
  two-message command): GetStatus, GetServerInfo, health, ListFiles and HAL QueryPins
  answered 4.5 s late and StreamStatus sent nothing for 3 s (`--in-process-commands`, same
  build). With the helper, during the same blocked send: 3 to 16 ms, stream gaps 0.10-0.11 s.
  Healthy cost: medians of 100 within a few ms (mode change 50.4 vs 49.3 ms, feed override
  28.6 vs 24.4 ms; two runs of one build differ by about 2 ms).
- **Design.** By default (`create_server`, `serve`, the CLI) every call on LinuxCNC's command
  channel is made by one long-lived child process, `command_helper_process.py`, which owns a
  `linuxcnc.command()`. Handlers call `HelperCommandChannel`, which has the same methods
  (`__getattr__` forwards `channel.mode(3)`), raises `linuxcnc.error` for one raised in the
  helper (the type is passed in; `command_helper.py` never imports `linuxcnc`) and a builtin
  of the same name for other exceptions, else `RuntimeError`. `stat`, the error channel and
  the constants stay in the server's process. A directly constructed
  `LinuxCNCServiceServicer` sends in-process (`command_helper=False`, the constructor
  default) so unit tests and embedders start nothing; `create_server(command_helper=False)`
  and `--in-process-commands` are the documented 1.0 behaviour.
- **Protocol.** JSON lines. First line from the helper: `{"ready": true, "pid", "serial"}`
  after its own `stat.poll()` and `linuxcnc.command()`, or `{"ready": false, "error"}` and
  exit 1. Request `{"id", "method", "args"}`; reply `{"id", "ok", "serial"}` or `ok: false`
  with `error_type`, `is_linuxcnc_error`, `error`; `serial` is read after the call either way.
  Replies go to a duplicate of the original stdout; descriptor 1 is pointed at stderr before
  `linuxcnc` is imported, so nothing a C library prints can land between replies. A line
  without its newline (the server died mid-write) is not acted on. Methods starting with `_`
  are refused. Arguments must be JSON (real ints, floats, strings, bools; the handlers pass
  nothing else; a `json.dumps` failure is raised before anything is written).
- **Process.** Started with `sys.executable` and the inherited environment (a child without
  `HOME` could not connect), `start_new_session=True`, unbuffered pipes. Its script directory
  is removed from `sys.path`. It ignores `SIGTERM`/`SIGINT` (a signal to the whole group or
  cgroup must not cut a send in half) and ends at EOF on stdin, i.e. when the server closes
  the pipe or dies. **It always ends with `os._exit`** (`_exit_without_destroying_channels`,
  also after a failed start and after any exception, even when printing its traceback fails
  on a broken standard error; the exit is made inside the `except` handler, because the
  traceback keeps `main()`'s frame and its channel objects alive only until the handler
  ends; a `finally` also ends it should `main()` ever return), never through a normal Python exit,
  because destroying its `linuxcnc.command()` can remove the command buffer's semaphore (see
  "LinuxCNC's semaphores" under "Starting without LinuxCNC"). The stand-in logs every
  destroyed command object to `destroyed.log`; `TestChannelsAreNeverDestroyed` checks that it
  stays empty. The server waits for replies with `select.poll()` (not `select()`, which
  fails for a descriptor of 1024 or more), which releases the GIL.
- **Lifecycle.** `_connect()` starts the new helper (with its status check) outside the turn
  and the state lock, one connect at a time (`_connect_serializer`), and ends it again if the
  connect fails; only publishing the new channels holds both, for assignments
  (`_publish_connection`), and a successful connect then closes the previous channel. The
  helper's own `stat.poll()` is its connection check, so "probe before connect" (Starting
  without LinuxCNC) is kept: a helper that cannot connect costs only its own process.
  **Only a stop starts a helper while it holds the turn**, and only in its call, once the
  admission gate has said which helper it may use: `begin_command(for_a_stop=True)` starts
  nothing; `_hand_over` asks the gate (`_decide_process_for_this_message`), then
  `_process_ready_for_a_call` uses the running helper or starts one without the status check
  (a fresh one when LinuxCNC is gone). A command that is not a stop calls
  `restart_if_lost(raise_on_failure=True)` before it waits for the turn
  (`_prepare_before_the_turn`; a start that fails refuses it, `not_sent` true, with the start
  error); with the turn held, `begin_command()` and every call raise `CommandHelperNotRunning`
  instead of starting one, and `_send_command_that_is_not_a_stop` gives the turn back and
  prepares again (see "Stops first", preparation). After `close()` no helper with the status
  check is started at all. At the end of `_send_holding_the_turn`, in a `finally` that runs
  also when giving the turn back raises: after a command that is not a stop, a helper lost
  with it is replaced by `restart_if_lost()`; after a stop, the helper detached for it (below)
  is ended by `reap_detached_helper`. Both happen **after the turn is given back**, so a stop
  queued behind takes its turn at once (and starts its own helper if none runs).
  `restart_if_lost` starts the new process and ends a dead or spare one outside
  `_process_lock`, and keeps the new one only if no call is in flight and no checked helper is
  running by then. Each start reads the new process's own serial, so the baseline is right
  either way. A start takes 14 to 23 ms measured, at most `HELPER_START_TIMEOUT` (5 s) for a
  start that hangs (counted from after `Popen` returns); under the turn only a stop's start,
  without the check, can cost that.
- **A helper started for a stop is used for that stop only.** It skips the status check
  (`--without-status-check`, `started_without_status_check`), so it may have opened its
  channel while LinuxCNC was only partly up. `has_running_helper()`, `restart_if_lost()` and
  `_process_ready_for_a_call()` treat it as not running for a command that is not a stop
  (which then prepares a checked one). The stop's RPC takes it off the channel while it still
  holds the turn (`detach_helper_started_for_a_stop`, if idle), so no later command, a stop
  included, is given it, and ends it after the turn has passed (`reap_detached_helper`, in a
  daemon thread). `TestAStopsOwnHelper`, `TestAStopsHelperWhenTheTurnReleaseFails` (the
  release raises after clearing the holder; the detached helper is still ended).
  A helper that ends before it writes anything (`CommandHelperEndedSilently`: killed or crashed
  while starting) is started once more (`HELPER_START_ATTEMPTS` = 2), with its exit status in
  the log; one that answers `ready: false` or does not answer in time is not. Seen only on
  macOS, about once in ten parallel full test runs, always next to gRPC's "Other
  threads are currently calling into gRPC, skipping fork() handlers" (subprocess forks there);
  the cause is not known. Not seen on Linux: 500 helper starts in a row on the 2.9
  simulator, none ended silently (median 9.9 ms, max 14.8 ms). `TestHelperThatEndsWhileStarting`.
  **gRPC fork support is off** (`linuxcnc_grpc/__init__.py` sets `GRPC_ENABLE_FORK_SUPPORT=false`
  by default, before anything imports grpc). With it on (grpcio's default), a child forked by a
  process running a gRPC server starts about 17 gRPC threads in gRPC's fork handlers before it can
  exec (measured, grpcio 1.76 and 1.85, Linux and macOS). One such child was seen stuck on an absl
  spin lock there, never reaching exec, with the parent blocked in `subprocess.Popen` for good.
  The helper and the reachability check exec at once and use no gRPC.
  Limits: the variable is set in the process's environment, so an embedding program sees it, and
  gRPC reads it when grpc is imported, so it has no effect if grpc was imported before this
  package (set it there yourself). `python -m linuxcnc_grpc.server` imports the package before
  anything imports grpc. `HELPER_START_TIMEOUT` starts after `Popen` returns, so it does not
  bound a stall before exec. `TestNoGrpcForkHandlersInChildren` (package import and CLI path).
- **Shutdown of the pools.** `create_server`'s stop waits for the transport's stop event at most
  `SHUTDOWN_WAIT_TIMEOUT` (15 s) in a thread of its own and then shuts both pools down, also if
  the event is still unset; a call handed to a pool after that gets a cancelled future and its
  handler does not run.
  At construction with `require_linuxcnc=False`, a failed helper start after a passing probe
  leaves the servicer disconnected for the waiting thread (only the child tried); with
  `require_linuxcnc=True` it raises. The waiting thread gives up after
  `MAX_HELPER_START_FAILURES_AFTER_GOOD_PROBE` (10) consecutive helper failures with passing
  probes (a failing probe resets the count) and reports through `on_unrecoverable`, naming
  the helper. It goes through the same `_report_unrecoverable`, so the same caveat holds: the
  stop flag is read right before the call, the call can cross with `close()` (arrive while it
  runs or just after it returned), and callers must ignore it once they have decided to stop. If anything after `_connect()` fails in the constructor (the error reader's
  thread start), the constructor calls `close()`, which ends the helper, and re-raises:
  `create_server` has no servicer object to close.
  `HelperCommandChannel.close()` ends an idle helper (pipe closed, 0.5 s to exit, then kill);
  one in a call is left to finish and is ended by the thread waiting for its reply. After
  `close()` only a stop's call starts a helper of its own (without the status check, ended
  after the call); a command that is not a stop starts none (`CommandHelperNotRunning`), so
  the rest of a command under way when `close()` came is not sent (`RCS_ERROR`, `not_sent`
  false, the part that went out recorded): no helper with the status check is started after
  shutdown began. Measured (when the rest of a command was still sent through a new helper):
  `SIGTERM` 1 s into a blocked single-message send, server exit 4.04 s later (gRPC's grace
  waited for the RPC), no helper left.
- **Helper lost.** If the helper dies, the pipe breaks or no reply comes within
  `HELPER_REPLY_TIMEOUT` (30 s) after the request was written, the call raises
  `CommandHelperLost` with `COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE` (never "not sent": the helper
  writes to LinuxCNC before it answers; measured, a helper killed 1 s into a blocked mode
  change, and the mode change ran after `SIGCONT`). Any exception while waiting counts as a
  loss. `SendCommand` answers `RCS_ERROR`, `not_sent` false, no `linuxcnc_serial`. If the
  loss came during the command's first message it makes no dispatch record; an untargeted
  WaitComplete then answers `RCS_ERROR` `WAIT_COMMAND_LOST_MESSAGE` (see WaitComplete,
  "outcome unknown"), never `RCS_DONE` about the command before. If an earlier message of the command had
  been answered (coolant: mist answered, helper lost during flood), the channel's `serial` is
  that message's (it is updated only from a reply, and the replacement helper is started
  after the bookkeeping), so the partial-dispatch branch records it and adds it to
  `_issued_linuxcnc_serials`, as for any part-sent command.
- **Every helper process stays referenced until it is ended.** A loss handler forgets only
  the process it was using (identity check under `_process_lock`); `restart_if_lost()` does
  nothing while a call is in flight (the call handles its own loss); a failure of any kind
  during the readiness wait ends the child before the exception, unchanged, is raised (a
  `CommandHelperLost` there becomes `CommandNotHandedOver`, anything else, an interrupt
  included, stays what it was). Health
  stays `SERVING` (the connection to LinuxCNC is unchanged), also when no helper can be
  started; commands then get `RCS_ERROR` with `not_sent` true. A failed write of the request
  is `CommandNotHandedOver` (nothing sent). The request pipe is non-blocking and
  `write_request` gives up after `HELPER_WRITE_TIMEOUT` (5 s), polling for writability and
  checking the deadline before every write but the first, also after one that made progress
  (a helper that takes a little at a time cannot stretch it); once the whole line is written
  the request is handed over, whatever the clock says: a
  request larger than the pipe buffer (an operator message has no size limit below the
  11 MiB receive limit) to a helper that has stopped reading used to block for ever under the
  command lock, stops included. os.write reports exactly what it wrote and the newline is the
  line's last byte, so a write that gives up has never delivered the newline: it is always
  "not handed over" (`not_sent` true), and the helper, which may hold part of the line, is
  killed and replaced, so the line is never completed. Measured live by stopping the helper
  with `SIGSTOP` and sending a 4 MiB operator message (see below).
- **Serial baseline.** `HelperCommandChannel.serial` behaves like `linuxcnc.command().serial`:
  it moves when LinuxCNC took a write and stays when the write failed. Each helper process
  has its own `command.serial`, starting at 0, so the channel compares each reply with the
  serial that same process reported before (`_HelperProcess.command_serial`) and only then
  updates its own and counts the message in `messages_taken`. Replacing a helper therefore
  resets the baseline to the new process; the channel's value stays that of the last message
  LinuxCNC took. The servicer decides "taken or not" from `messages_taken`, never from the
  channel's serial before and after (see "A command LinuxCNC did not take"). It is `None`
  only before the first helper has started.
- **Locks.** See Thread Safety. A blocked send holds only the command lock. A command that
  is not a stop first prepares (`_prepare_before_the_turn`), then waits for its turn in
  `CommandScheduler.wait_for_command_turn` (one ticket, looked at again at least every
  `LOCK_ACQUIRE_SLICE`) and gives up (`not_sent`) when `_reason_not_to_send` says so or a stop
  refuses it; a stop's turn is taken by its own RPC thread (`take_stop_turn`). Everything after the turn is
  taken sits in a `try/finally` ending in `release_if_owned()`. With the turn held:
  `_preparation_still_holds`, then `_send_holding_the_turn` does `begin_command()` (starts
  nothing), the cached echo (`_newest_echo`), the serial read, the shared memory check (two
  small /proc reads; not for a stop), `_reason_not_to_send` and the stop counter as the last step, the
  handler, then `_linuxcnc_took_a_message` and `_record_dispatch`; the turn is given back and then
  `_task_has_echoed` reads the status. Handler validation uses the bounds read before the turn
  (`_turn_preparation`), so the only checks that wait for the turn are the ones that need no
  read. Every waiting command holds a command pool thread (see "Stops first", workers).
- **`acknowledged`** (`optional bool`, field 5; for a stop see "Stops first"): after a
  successful dispatch, one `stat.poll()` under the state lock, made after the turn has been
  given back (`_task_has_echoed(serial, dispatch_generation)`, called by
  `_send_command_that_is_not_a_stop`), and `_signed_serial_difference(echo, serial) >= 0`. A
  failed poll leaves it unset and does not fail the command, and so does a connection that
  changed since the send (the generation is compared in the lock hold of the read: another
  connection's echo says nothing about the command). False logs a warning. For a
  multi-message command it is the last message. Measured: false after 5.01 s, true for healthy
  commands, true for `M999`.
- **The status check (`_status_can_judge`).** Every command is checked against the newest
  good status read before its handler (`_newest_echo`: the cached `_newest_good_read`, no read
  of its own). On one LinuxCNC any echo serial read before a send is behind
  the serial the send gets: serials come from one counter for all clients (`cms->write`;
  measured strictly increasing across channels and processes), the task echoes
  them in the order they were written, and a command another client sends in between gets a
  serial between the two. If `_signed_serial_difference(echo_before, serial) >= 0` the status
  is not that of the LinuxCNC that took the command: `acknowledged` stays unset, an error
  names both numbers, the serial is recorded but not added to `_issued_linuxcnc_serials`
  (`accept_for_targeted_waits=False`), and LinuxCNC is declared gone (trigger 1 in `connection-lifecycle.md`).
  Measured with an embedding server across a restart: stale status echo 9, the new helper got
  serials 1, 2, 3 from the new LinuxCNC; before the check `acknowledged` was true and a
  targeted WaitComplete answered `RCS_DONE` at once. An older read only makes the check weaker,
  never gives a false result on one instance; no good read yet means no check. Declaring
  LinuxCNC gone here only sets the reason (`holding_the_turn=True`). Test fixtures
  must therefore give an echo serial below the first serial a channel hands out
  (`FakeLinuxCNCCommand` sets `first_serial - 1`; the `service_module` fixture in
  `test_command_helper.py` sets 100), make a good read with `read_status_once` where a test
  needs "the status had already echoed N", and move it with
  `echo_serials_on_successive_polls` for the read after the send.
- **`not_sent`** (`bool`, field 6) is true exactly when nothing was written: unknown command
  type; refused while preparing, waiting or at the last check (shutdown, client gone, no helper
  could be started, `PREPARATION_KEPT_FAILING_MESSAGE`); `begin_command()` failed; the handler
  raised before reading `self._command` (the
  property sets `_handler_reached_command_channel`; that is how validation refusals are told
  apart); the helper got no request (`requests_handed_over == 0`, e.g. the write failed); the
  serial did not move (single or multi-message, raised or returned). False: a loss, a partial
  multi-message dispatch (also one whose helper died between two messages: the rest is not
  sent, `CommandHelperNotRunning`), any other exception. `tests/test_command_helper.py::TestNotSent` has one test per
  case.
- **WaitComplete during a send (rule 0).** `_send_holding_the_turn` marks the command outstanding
  under the dispatch lock right before the handler (`_begin_outstanding_dispatch`, a
  `_DispatchInProgress` object) and finishes it after the record is made, on every path
  (`_finish_outstanding_dispatch`: success in the same lock hold as `_record_dispatch`, the
  not-taken refusal, a failed handler after the partial-dispatch record, and once more in
  the `finally`). An untargeted WaitComplete that finds the mark keeps polling, without
  reading the status, until the mark is gone, then takes the record that command left.
  Policy for a command lost with its helper: the mark is cleared and the record is not
  replaced (if an earlier message of it is known to have gone out, that message is recorded:
  Latest Dispatch Tracking). Its outcome is unknown, so `_latest_outcome_unknown` is set
  (`WAIT_COMMAND_LOST_MESSAGE`) and copied into the finished `_DispatchInProgress`: a wait
  that had bound the command answers `RCS_ERROR` with that text, and so does a wait that starts
  while the marker is set and nothing is outstanding. The marker ends only when a later command
  is dispatched and recorded (`_record_dispatch`) or on a reconnect to a LinuxCNC that started
  again; a later stop refused or not written leaves it. A stop lost with its helper sets it
  too, like any command. So does a helper reply whose serial is not a signed 32-bit int
  (`_int32_or_none`): after the hand-over the reply is the only evidence, so a missing or
  malformed serial is `CommandHelperLost` (`COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE`, `not_sent`
  false), never "not sent" and never `None` in the bookkeeping (`TestMalformedReplySerial`).
  This replaced the rule "the wait reports on the command before": that answered
  `RCS_DONE` about a jog start after the E-stop behind it was lost. Targeted waits are
  unchanged and never retarget by serial. Targeted waits ignore the mark. Measured: a 2 s untargeted wait
  during a blocked send answered `RCS_EXEC` after 2.0 s (1.0 / `--in-process-commands`:
  `RCS_EXEC` after 6.5 s, because the wait could not start before the send returned). The
  mark is set before the handler's validation, so a command refused there holds a wait for
  milliseconds only.
- **Stops go first** (see "Stops first"). `_only_stops_things` is the one list of stop
  commands. `_reason_not_to_send` is the one place a command is refused for shutdown, a gone
  client or a gone LinuxCNC; the refusals because of a stop are the scheduler's (waiting) and
  the counter checks in `_send_holding_the_turn` and `_command`; keep it that way.
- **Trailing metadata on not-connected.** `_abort_not_connected` sets
  `REASON_METADATA_KEY` / `REASON_NOT_CONNECTED` (`linuxcnc-grpc-reason: not-connected`)
  with `context.set_trailing_metadata` *before* `context.abort` (abort sends what the context
  holds at that moment) and aborts with `LINUXCNC_UNAVAILABLE_MESSAGE`, whose text must not
  change. WaitComplete's inline check calls the same function. `TestNotConnectedReason` checks
  it through a real in-process gRPC server; the mock's `--disconnected` mirrors it.
  `_abort_linuxcnc_gone` does the same with `REASON_LINUXCNC_GONE` (`linuxcnc-gone`) and
  `LINUXCNC_GONE_MESSAGE` once LinuxCNC has been declared gone (`TestLinuxCNCGoneReason`). A
  distinct value, not `not-connected`, because the server will not connect again: it is
  stopping. The mock server has no gone state. `_abort_status_unreadable` does the same with
  `REASON_STATUS_UNREADABLE` (`status-unreadable`) and `STATUS_UNREADABLE_MESSAGE` while the
  status cannot be read (see "A task stopped while it holds a buffer"); the mock server has
  no such state either.
