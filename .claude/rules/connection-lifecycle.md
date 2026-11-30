---
paths:
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "src/linuxcnc_grpc/stop_commands.py"
  - "src/linuxcnc_grpc/server.py"
  - "src/linuxcnc_grpc/linuxcnc_instance.py"
  - "src/linuxcnc_grpc/command_helper*.py"
  - "src/linuxcnc_grpc/hal_service.py"
  - "tests/test_connection.py"
  - "tests/test_linuxcnc_instance.py"
  - "tests/test_server_options.py"
  - "tests/test_command_helper.py"
  - "scripts/wait-for-linuxcnc.py"
  - "docs/content/server.md"
---

**Starting without LinuxCNC** (all measured on the 2.9 sim; do not "simplify" or extend any
of this without re-measuring):
- **A failed in-process connection attempt poisons the process.** If `linuxcnc.stat().poll()`
  is tried while LinuxCNC is down, every later attempt in that process fails with "error return
  without exception set", even after LinuxCNC is up. A fresh process connects fine.
  **Cause** (read in `emcmodule.cc`, 2.9 built without `TOOL_NML`, as Debian's package is):
  `poll()` has a function-static `mmap_available`; the first poll in a process calls
  `tool_mmap_user()` to open LinuxCNC's tool table memory, and if that fails it sets the flag
  to 0, and every later poll in the process returns NULL without an exception (Python:
  `SystemError: error return without exception set`). The first poll itself goes on and
  succeeds if the status buffer is valid. So a process whose first poll comes while LinuxCNC
  is starting (status buffer up, tool table memory not yet: the log shows "tool_mmap_user():
  tool mmap not available") passes that poll and is broken for good. Measured: that is the
  "broken status" server below, also with a 2 s restart delay (2 of the first 4 normal
  stop+start runs, before the second poll). Hence **every reachability probe and every
  in-process connect polls twice** (`REACHABILITY_PROBE_CODE`, `_connect`); only the second
  poll shows the broken state. A connect whose second poll fails raises like any failed
  connect (counted by the waiting thread, `MAX_CONNECT_ATTEMPTS_AFTER_GOOD_PROBE`). The helper
  process polls once (it never polls again, and its commands do not use the tool memory).
- Therefore reachability is checked by `_linuxcnc_is_reachable()` in a **child process**
  (`sys.executable -c REACHABILITY_PROBE_CODE`, judged by exit code; 7 ms with LinuxCNC up,
  15 ms with it down, on the sim under Python 3.13; not measured on real controller hardware),
  and `_connect()` is only called in-process right after a child reported success.
- **The waiting thread gives up after `MAX_CONNECT_ATTEMPTS_AFTER_GOOD_PROBE` (3) failed
  connects.** If the probe passes and the in-process `_connect()` then raises (LinuxCNC went
  away in between), the process is poisoned as above, while the child probes pass again once
  LinuxCNC is back. Retrying for ever would keep the server up and `NOT_SERVING` where no
  supervisor restarts it. It is three attempts and not one in case the failure was something
  else. A failed start of the command helper (`CommandNotHandedOver` from `_connect`, which
  starts the helper before it tries anything in-process) is not counted: only the helper's
  own process tried to connect, so this one is not poisoned; the thread logs a warning and
  probes again. The thread then logs an error, calls `on_unrecoverable(error_text)` (a constructor
  argument; called once, from the waiting thread, without the lock) and ends; the servicer
  stays disconnected. `_report_unrecoverable` reads the stop flag right before the call and
  logs only after it, so it says nothing once it has seen `close()`. Nothing makes `close()`
  wait for the callback (a lock there would let a slow callback hold up shutdown), so the
  call can still arrive while `close()` runs or just after it returned: callers must ignore
  it once they have decided to stop. `create_server` has the same
  parameter and passes it through. `serve()` passes a callback that only appends to a list
  (the same rule as its signal handler); its polling loop sees the entry, the `finally` stops
  the server, and `serve()` then raises `UnrecoverableConnectionError`, which `main()` logs
  and turns into exit status 1. `_reconnect()` has no such limit.
- `LinuxCNCServiceServicer(require_linuxcnc=True)` (the constructor default, 1.0 behaviour)
  connects directly and raises if it can't. `require_linuxcnc=False` probes first and starts
  disconnected if LinuxCNC is down. `create_server`/`serve`/the CLI default to **not**
  requiring it; `--require-linuxcnc` restores fail-fast.
- `start_waiting_for_linuxcnc()` (called by `create_server`, not by the constructor, so
  directly constructed servicers and unit tests have no extra thread) does nothing if already
  connected. Otherwise it runs the thread `linuxcnc-connection-waiter`: probe at once, then
  after 1, 2, 4 s, then every `MAX_WAIT_FOR_LINUXCNC_INTERVAL` (5 s); connect when the probe
  passes; then **the thread ends**.
- **No background thread reconnects, by decision; the instance watch only stops.**
  `_connected` only ever goes from False to True. The one reconnect is 1.0's RPC-side
  `_reconnect` (below): GetStatus and StreamStatus call it when a status read raises
  `linuxcnc.error` other than the read timeout (a timed-out read is `StatusUnreadable` and
  replaces the status object instead). It is rare, and it gives up once LinuxCNC has been
  declared gone; if no gone check has fired it can reach a LinuxCNC that started again
  (`connection_replaced(new_linuxcnc)`). A watcher that reconnects (probe every 2 s,
  declare the connection lost after two failures, reconnect when the echo serial went
  backwards) is deliberately not part of the server: changing the connection from a
  background thread while RPC threads use it is hard to get right (a late probe result that
  replaces a newer connection clears `_latest_dispatch_record`, and a WaitComplete in
  progress then reports a false `RCS_DONE`), and in this process the linuxcnc module's
  channels were made against segments that no longer exist, while a failed in-process
  attempt poisons the process (above). What the server does instead is notice that the
  LinuxCNC it is attached to is gone and stop, so a supervisor starts a fresh process. What
  happens to a server when LinuxCNC stops (measured on the 2.9.4 sim):
  - Normal shutdown: LinuxCNC runs `halcmd unload all`, which signals the server (it owns HAL
    component `grpc-hal-service`) and stops it. Surviving across LinuxCNC sessions needs a
    supervisor (`Restart=always`). `hal.component()` works before LinuxCNC starts and sees its
    pins later; a server started before LinuxCNC keeps the HAL segments it created (same
    shmids after LinuxCNC came up), so the segment check does not fire there.
  - Crash (`kill -9` of `milltask`, also with `linuxcncsvr`): the NML shared memory stays, so
    both a held `stat.poll()` and a fresh one in a child keep succeeding with stale data.
    Python's `stat` exposes no heartbeat. A command sent then blocks ~5 s and returns without
    error, and the echo serial never advances. Not detectable without sending something, and
    not a reason to stop: measured, 30 s after the crash and 30 s of a task frozen with
    `SIGSTOP`, the server was still running, `SERVING`, with no segment removed.
  - Start after a crash, and any start after a shutdown: the new `linuxcnc` cleans up HAL
    first, which stops the server, **unless the supervisor restarts the server too fast**.
    A server started while the old LinuxCNC is still going away can attach to it. The
    measured outcomes (a stand-in supervisor that starts the stock server again a fixed delay
    after every exit; normal stop + start, and crash + restart answering "yes"):

    | Restart delay | Without the double poll and the gone check | With both |
    |---|---|---|
    | 0, 0.05, 0.1 s | 15 of 19 runs left a wrong server; at 0 s alone 6 of 10 (5 broken status, 1 stale) | 24 of 24 ended with a fresh server answering correctly; in 6 a stale survivor found removed (HAL) segments and exited 1 first (at connect, or within 3 s); at most 3 starts per run |
    | 0.5, 1, 2 s | 0 of 12; but at 2 s, with the gone check and a single poll, 2 of 4 stop+start runs connected during the LinuxCNC start and got a broken status (caught by trigger 2) | 2 s: 10 of 10 clean, no exit other than 0 |

    Every run of the right-hand column also required, after the restart: all five NML
    semaphores present, a command through the final server `RCS_DONE` with `acknowledged`
    true, a fresh client's command taken, an error-channel round trip, at least one HAL pin,
    no removed segment attached, and the next normal stop ending the server. 33 of 34
    passed; in one (crash, 0.1 s) a healthy fresh server (current segments, 846 HAL pins)
    was still running 1 s after the next normal stop, and the log copy was taken before the
    stop, so it is not known whether it stopped later. With up to 15 s allowed for the stop
    and the log kept, 12 more crash runs at 0 and 0.1 s all stopped within 0.5 s.

    "Broken status": every `stat.poll()` in the server raises `SystemError` ("returned NULL
    without setting an exception") for good, although all its segments are the current ones;
    health stayed `SERVING`, GetServerInfo said connected, commands went through the helper
    with `acknowledged` unset. "Stale": the server attached HAL (and sometimes the status) of
    the LinuxCNC that was going away; those segments were removed (key 0, `SHM_DEST`), it
    reported 0 HAL pins, and the next normal stop did not stop it (its HAL component lives in
    the removed segment); across the next restart it kept the old status (echo frozen) while
    a replaced helper attached to the new LinuxCNC.
- **LinuxCNC's semaphores. The rule: no NML channel object this software creates is ever
  destroyed; a process that holds one ends with `os._exit` or keeps it pinned.**
  LinuxCNC's clean-up (`ipcrm` in the launcher) removes the NML shared memory but not the
  System V semaphores, and the next LinuxCNC uses the same ones (same keys 0x3e9 command,
  0x3ea status, 0x3eb error, same semids across a restart; 0x3ec/0x3ed were recreated). A
  process that destroys a channel object while it is the last one attached to the old,
  removed segment makes the NML library remove the semaphore too. Measured with a process
  that held channels across a crash + restart: one holding the old `command()` that ended
  normally removed 0x3e9 (no client could send the restarted LinuxCNC a command, "No such
  file or directory"), `stat()` removed 0x3ea (no client could read the status, "status
  buffer invalid"), `error_channel()` removed 0x3eb; with `os._exit`, `SIGKILL`, or one
  extra reference to each object (ctypes `Py_IncRef`) and a normal exit, all five stayed and
  everything worked. A helper ended by closing its pipe, if it exits normally, removes 0x3e9
  for everyone (measured: no client could send a command after the server closed its old
  helper). Where the rule is applied:
  - The server process: `_connect` pins (`_never_destroy`) every `stat`, `error_channel` and
    in-process `command` right after creating it, so also those of a connect that fails
    half-way (a failed second poll), those a reconnect replaces, and those of a server that
    stops normally without having noticed that its LinuxCNC is gone. Cost, measured on the
    sim (50 objects of each kind): about 56 KiB resident per `stat`, 16 KiB per
    `error_channel`, 42 KiB per in-process `command` (with the helper the server holds no
    `command`), and each keeps its segment attached (one SysV mapping per `stat` and
    `error_channel`, two per `command`) until the process ends, so a removed segment's
    memory is freed only then. A connect makes one of each; a reconnect makes more, and so
    does replacing a status or error channel that a stopped task made unreadable (bounded;
    see "A task stopped while it holds a buffer").
  - The command helper ends with `os._exit` (`_exit_without_destroying_channels`), also after
    a failed start and after any exception, and keeps its connection-check `stat` for its
    whole life.
  - The reachability probe child ends with `os._exit` too (`REACHABILITY_PROBE_CODE`), also
    when a poll raised.
  - `_never_destroy` takes one extra reference through ctypes, so not even the interpreter's
    shutdown frees the object. `test_a_pinned_object_is_not_destroyed_at_interpreter_exit`
    checks that in a child interpreter; CI runs the suite on Python 3.10, 3.12, 3.13 and 3.14. The
    stand-in logs every destroyed `stat` and `command` to `destroyed.log`, and the helper and
    probe tests check that it stays empty.
  - HAL is not affected: a process holding a `hal.component` of the old LinuxCNC (it ignored
    the restart's signals, as a survivor does) that ended normally left the restarted
    LinuxCNC's HAL (846 pins), shared memory and semaphores intact (measured; HAL has no
    System V semaphores). The HAL component is therefore left as it was.
  Measured after the rule: an embedding server holding the old channels that stopped
  normally (server.stop, normal exit), once with LinuxCNC found gone and once without, left
  all five semaphores, and fresh clients could command the restarted LinuxCNC and read its
  errors; the probe run every 20 ms through three crash + restarts and three stop + starts
  removed nothing. A normal LinuxCNC shutdown is not affected anyway: the server ends while
  LinuxCNC is still attached. Not covered: other programs (a GUI that outlives LinuxCNC has
  the same effect).
- **Three triggers declare LinuxCNC gone** (`_declare_linuxcnc_gone`, once, never cleared):
  1. The status check after a send (`_status_can_judge`, see "Command helper process").
  2. `MAX_CONSECUTIVE_STATUS_POLL_FAILURES` (5) consecutive failures of `stat.poll()` itself
     with anything but `linuxcnc.error`, spanning at least `MIN_STATUS_POLL_FAILURE_SPAN`
     (2 s). Every poll of `self._stat` goes through `_poll_status`, which counts (a success
     resets the count); `_poll_and_map_status` polls first and maps after, so a mapper failure
     does not count. Count and span: in the broken state every poll fails forever, and a
     single odd failure (none was ever seen) must not stop the server; one SendCommand can
     poll three times. `linuxcnc.error` keeps its old meaning (the RPC reconnects), except
     `STATUS_READ_TIMED_OUT_ERROR`, which leads to a replacement, not a reconnect.
     `StatusUnreadable` neither counts nor resets the count; a poll of a replacement channel
     that fails with anything but `linuxcnc.error` counts like any other, so a broken-status
     server still stops (a stopped task gives only `linuxcnc.error`, so it never counts).
  3. A removed segment (`linuxcnc_instance.py`, pure functions of file paths, tested with
     made-up `/proc`). `/proc/self/maps` lists every attached System V segment as
     `/SYSV<key hex>` with the shmid as inode (every such line says "(deleted)"; that means
     nothing). `/proc/sysvipc/shm` lists every segment that exists; one removed while
     attached keeps its line with key 0 and `SHM_DEST` (01000) in perms. Gone = any attached
     **LinuxCNC** segment that is removed, or the status buffer's segment no longer being the
     one its key names. LinuxCNC's segments are known by key (`linuxcnc_segment_keys`): every
     `B <name> SHMEM ... <key>` line of the NML file (`linuxcnc.nmlfile`, else the INI's
     `[LINUXCNC]`/`[EMC]` `NML_FILE`, else `/usr/share/linuxcnc/linuxcnc.nml`, else the
     stock keys 1001-1005), plus HAL's `HAL_KEY` 0x48414c32 and RTAPI's `RTAPI_KEY`
     0x48484c34 (fixed in LinuxCNC's sources; the tool table memory is an mmap'd file, not
     System V). Any other segment is ignored: an embedding program's library may attach and
     remove a keyed segment of its own (and X11's MIT-SHM removes its private ones right
     after attaching). Keys rather than "the segments that appeared during the connect": the
     HAL component is created by the other servicer and can be attached long before the
     connect (a measured survivor form attached the old HAL first), and a library can attach
     at any time. A segment the table does not list is not counted (an attached segment
     cannot vanish, so such a table is not this process's view), also not by the
     replacement check of the status segment. A table that lists none of the process's
     attached segments describes another IPC namespace (a container sharing /proc but not
     IPC): the check is skipped (logged once at warning level). **Keys read or guessed**:
     when no NML file can be read the stock keys are a guess; a removed segment matching only
     a guessed key is logged once at warning level and does not declare LinuxCNC gone (HAL's
     and RTAPI's keys are fixed, so certain; the other two triggers still work). The connect
     logs which (`Watching LinuxCNC's shared memory keys read from <file>`, or a warning).
     The NML reader (`nml_file.config_lines`, the one parser of NML files; `linuxcnc_instance`
     uses it) follows LinuxCNC's own (`cms_cfg.cc`): lines shorter than 3 characters, longer
     than 255 (`separate_words` refuses them), starting with white space or `#`, or with fewer
     than 4 words are skipped; the first `B` line for a buffer and the first `P` line for a
     process and buffer are the ones used; names are compared with case, the buffer type
     without; it joins a line with the next only when the last character it read is a
     backslash, which `fgets` (it keeps the newline) makes a backslash before a line break not
     do, so no continuation is parsed. The keys are read from LinuxCNC's file
     (`nml_file.source_nml_file_path`), not from the private copy (same keys, but the log line
     names the file). No
     `/proc` (not Linux): check skipped, triggers 1 and 2 still work. Checked right after
     every connect (`_connect`), before every command that is not a stop (inside the command
     lock, before the last `_reason_not_to_send`; a stop only reads the gone flag, see "Stops
     first"), and by the instance watch.
- **The instance watch** (`start_watching_linuxcnc_instance`, thread
  `linuxcnc-instance-watch`, started by `create_server` after the waiting thread, never by
  the constructor): every `LINUXCNC_INSTANCE_CHECK_INTERVAL` (2 s), once connected, the
  segment check and one `_poll_status()` under the state lock. It never connects and changes
  nothing but the gone state; it ends at `close()` (which joins it) or once LinuxCNC is gone.
  It is what makes an idle server (no RPCs, a health-only monitor) notice: a removed segment
  within 2 s, a broken status within about 10 s. Measured: the broken-status survivors have
  *no* removed segment, so the poll in the watch is needed.
- **What "gone" does.** Under the state lock: record the reason, log an error, call
  `on_connection_change(False)` (create_server turns `""`, `linuxcnc.LinuxCNCService` and
  `hal.HalService` `NOT_SERVING`; False is reported only for this). Then a thread
  (`linuxcnc-gone-reporter`) closes the command helper channel (safe: the helper ends with
  `os._exit`) and calls
  `_report_unrecoverable` (once across all conditions, `_unrecoverable_report_lock`), so the
  listener never runs with a lock held; `serve()` then stops and raises
  `UnrecoverableConnectionError` (exit status 1). From then on: `_abort_if_disconnected` and
  WaitComplete's inline check abort `UNAVAILABLE` with `linuxcnc-gone`; a WaitComplete in
  progress answers `RCS_ERROR` on its next pass (it must not compare a stale echo with
  anything); `_connect` refuses in the same lock hold as the stop flag, `_reconnect` gives
  up; the error reader reads nothing; GetServerInfo reports `linuxcnc_connected` false (two
  attribute reads, still no lock); open StreamStatus streams are woken and end `UNAVAILABLE`
  with the reason, the error broker stops (`end_delivery`, no join), which wakes every
  StreamErrors call, and that ends the same way without sending messages read before the
  transition; the HAL servicer is told (`declare_linuxcnc_gone`, from create_server's
  listener, or right after it is built if the servicer was found gone while connecting):
  every HAL RPC answers `UNAVAILABLE` with the reason and its open streams end that way
  (`hal_service` repeats the text and the reason, which it cannot import; a test keeps them
  equal).
- **Status RPCs check "gone" in the lock hold of their poll** (GetStatus, StreamStatus,
  ResolveFile, GetMachineConfig), not only at the top: LinuxCNC can be found gone between
  the two, and a status read then must not be returned as a success. The abort happens
  after the `try` (GetMachineConfig leaves its `try` with the private `_LinuxCNCFoundGone`),
  never inside an `except Exception`.
- **One admission point, at the hand-over.** Whether a message goes out once LinuxCNC may
  be gone, and through which helper, is decided in exactly one place: the helper channel's
  `admission_gate` (the servicer's `_admit_helper_message`), asked inside `_forward` under
  the channel's `_process_lock`: once before the helper is made ready and again once it is
  ready, immediately before the write (`_process_admitted_for_this_message`), because making
  a helper ready can mean starting one (up to 5 s), and LinuxCNC can be found gone meanwhile.
  If the second answer differs it is acted on: a refusal refuses; a stop whose helper was
  prepared under the earlier answer gets another round (`MAX_ADMISSION_ROUNDS`, 3; the answer
  changes at most once, so two suffice). A refusal on a closed channel also ends the idle
  helper it may have prepared: `close()` can have given up on `_process_lock` during the
  start, and nothing else would end that helper (no reply is awaited, `restart_if_lost()`
  does nothing on a closed channel).
  Answers: not gone → `ADMIT_THROUGH_CURRENT_HELPER`; gone and the command only stops
  things (`_sending_only_a_stop`, set under the command lock in `_send_holding_the_turn`) →
  `ADMIT_THROUGH_FRESH_HELPER`: a helper that predates the decision is ended (commands go
  one at a time, so it is idle; it exits without destroying its channels) and one started
  for it is used (`started_for_fresh_messages`); gone otherwise → `REFUSE`, nothing handed
  over (`not_sent` true if no earlier message of the command went out, partial dispatch
  otherwise). The gone flag is one assignment, under the state lock, never cleared, so the
  gate sees the transition as soon as it is declared, whether or not the reporting thread
  has run. Everything before the hand-over (the `self._command` property, which refuses a
  non-stop early once gone; the pre-send checks) is only an early refusal; correctness rests
  on the gate. Reproduced before it existed and now tests: an mdi waiting for the channel's
  lock when LinuxCNC was found gone and the channel closed started a new helper and was
  sent; a jog stop whose own validation poll was the fifth failure went through the old,
  still open helper; a coolant's flood went out through a new helper after its mist was in
  flight. In-process there is no hand-over: the property is the check, and the command
  object belongs to the LinuxCNC that is gone anyway.
- **Stops**: with the helper, a command that only stops things is still sent, through a
  helper started after the transition, which attaches to the LinuxCNC running now
  (measured: E-stops sent after the server had declared LinuxCNC gone reached the restarted
  LinuxCNC, serials 1, 2, 3 of its counter), or fails `not_sent` when none is. Its serial is
  not accepted for targeted waits and `acknowledged` stays unset. Through the old helper it
  would have been written into the removed queue (measured: 5 s, `acknowledged` false, never
  carried out). In-process every command, stops too, is refused: the only command channel
  is the gone LinuxCNC's. **A stop's index check depends neither on a status read nor on the
  old machine's counts**: a jog stop or spindle off is always checked against the binding's
  fixed array sizes (`BINDING_INDEX_BOUNDS`: 16 joints, 9 axes, 8 spindles; see "Stops
  first"), which also covers a restarted LinuxCNC with more joints or spindles than the old
  one. Negative indices are always refused (-1 means "all joints" only for home and unhome,
  which are not stops). Anything that is not a stop reads its bounds before the turn and is
  refused if that read fails.
- **Nothing read before the transition is published after it.** `_task_has_echoed` checks
  "gone" in the lock hold of its read (and after the poll), and leaves `acknowledged` unset
  once gone. The status RPCs check in the lock hold of their poll; StreamStatus also checks
  after the read and before yielding. The HAL unary RPCs are wrapped
  (`_not_answered_once_linuxcnc_is_gone`) to check before reading and again before
  returning; HAL `StreamStatus` and `WatchValues` check after reading and before yielding.
  Their own aborts (a read that failed: "Cannot read HAL", "Cannot watch '<name>'") go
  through `_ContextReportingGoneFirst`, so a read that fails as LinuxCNC is found gone is
  answered `UNAVAILABLE` with `linuxcnc-gone`, not `INTERNAL` or `INVALID_ARGUMENT`.
- Other measured facts worth keeping: LinuxCNC's command serial is one counter for all
  clients (two channels in a process and a second process: strictly increasing), and a
  process that never failed in-process can reconnect after a LinuxCNC restart.
- `_connect_if_unchanged_since(snapshot)` is how the waiting thread and `_reconnect()`
  connect: the probe runs without the lock, so each takes `_connection_snapshot()`
  (`_connected`, `_connection_generation`) first. The snapshot and the stop flag are
  compared under the state lock before anything is built, and again in `_publish_connection`
  with the state lock held and the turn taken; connects run one at a time
  (`_connect_serializer`). Publishing waits for a command in progress to give back the turn
  (seconds with a task that does not answer); that wait gives up when `close()` is called.
- `_reconnect(failed_connection)` is 1.0's RPC-side reconnect (GetStatus/StreamStatus call it
  when a held `poll()` raises `linuxcnc.error` other than the read timeout, which per the
  above rarely if ever happens).
  It keeps its backoff loop but asks the probe before every connect. The callers take the
  snapshot in the lock hold of the poll that failed, so a reconnect for an old failure
  cannot replace a connection another RPC made since. Failing leaves `_connected` as it was.
- `_set_connected` calls `on_connection_change` **with the lock held**, so the listener runs
  before any RPC can use the new connection. `create_server` uses it to set the health status
  of `""` and `linuxcnc.LinuxCNCService` (`NOT_SERVING` until connected). `hal.HalService` is
  `SERVING` from the start and turns `NOT_SERVING` only with the others when LinuxCNC is
  declared gone (the listener is called with False only then; `create_server` skips setting
  HAL `SERVING` if the servicer was already found gone while connecting). The listener must not call `close()`, and the health `set()` it calls
  must never block (see "Health service").
- `_abort_if_disconnected(context)` at the top of an RPC is the only connection check an RPC
  needs (`UNAVAILABLE` while waiting for LinuxCNC, with the trailing metadata
  `linuxcnc-grpc-reason: not-connected`, see "Command helper process"): once it has passed,
  the channels exist and are only ever replaced by newer ones. RPCs covered: GetStatus, SendCommand,
  WaitComplete, StreamStatus, StreamErrors, ResolveFile, GetMachineConfig.
  Upload/List/Read/Delete and GetServerInfo need no LinuxCNC. Two RPCs check something else
  first: StreamErrors answers `FAILED_PRECONDITION` in `off` mode, and ResolveFile validates
  the name (`INVALID_ARGUMENT`) before it looks at the connection. WaitComplete makes the
  check under the lock and answers `RCS_EXEC` if it cannot get the lock by its deadline.
- **`StatusUnreadable` is caught before every catch-all.** It is not a `linuxcnc.error` (that
  one reconnects) and must not fall into an `except Exception` (that one says `INTERNAL`, or
  `RCS_ERROR` in WaitComplete, which would lose the awaited command): GetStatus records it in
  both its `try`s and aborts after them; GetMachineConfig likewise; ResolveFile aborts in the
  inner `try`'s clause (the outer `try` catches only `ValueError` and `OSError`); StreamStatus
  skips the update and stays open; WaitComplete keeps polling. Everything else that polls
  (the pre-send sample, the index bound, `_task_has_echoed`, the instance watch) already
  catches `Exception` and takes its "status could not be read" path.
- **Every RPC that polls turns an unexpected exception into a deliberate status, and never
  catches its own abort.** A poll can fail with something other than `linuxcnc.error`: some
  builds return NULL from `stat.poll()` without setting an exception, which Python raises as
  `SystemError`, and the mapper can raise on a value it does not expect. Left alone that
  reaches the client as gRPC `UNKNOWN`. GetStatus, StreamStatus, ResolveFile and
  GetMachineConfig abort with `INTERNAL` ("<RPC> failed: <type>: <text>", from
  `_unexpected_failure_details`, which also logs the traceback); WaitComplete returns
  `RCS_ERROR` with the same text; SendCommand already answered `RCS_ERROR` for any exception.
  None of these reconnects: only `linuxcnc.error` does. GetStatus polls a second time after a
  successful reconnect, and that poll follows the same rule: an unexpected exception from it
  is `INTERNAL` with its own type and text (recorded in the inner `try`, aborted after it),
  and only a second `linuxcnc.error` is `UNAVAILABLE` with the first error's text.
  StreamStatus has no second poll: after a reconnect its loop polls again in the same inner
  `try`. With real gRPC `context.abort` raises
  a bare `Exception`, so an `except Exception` may only sit on a `try` whose body contains no
  abort (direct or through `_abort_if_disconnected`): WaitComplete and GetMachineConfig have
  it on their one `try`, GetStatus on both of its `try`s (the outer one and the inner one
  around the poll after a reconnect; neither body contains an abort); ResolveFile has it on the inner `try` around
  the poll only (the outer one contains aborts and keeps catching just `ValueError` and
  `OSError`), with `except OSError: raise` before it so an `OSError` keeps its old message
  (StreamStatus's inner `try` has the same clause); StreamStatus records the failure in the inner `try`, breaks, and aborts after
  the `finally`, as the HAL streams do, and its `yield` is outside the inner `try`.
  `TestUnexpectedPollErrors` uses a context whose `abort` raises and checks that each RPC
  aborted exactly once with the original code. The file RPCs and StreamErrors do not poll
  (the error broker's reader thread does, and catches every exception itself); their `try`
  bodies contain aborts, so do not add a catch-all there without moving the aborts out.
- `create_server` wraps `server.stop`. Stopping does three things, in this order: every
  health service turns `NOT_SERVING` (`enter_graceful_shutdown`), the gRPC server's own
  `stop(grace)` is called (it returns its event at once), and `servicer.close()` runs. Each
  of the three runs whatever the others did, and the first failure is raised at the end. The
  servicer comes last because `close()` takes up to about 8.5 s (the bounds below). The
  transport's shutdown and grace period must not start late because of that.
- **With the WebSocket bridge (`--websocket-port`), `serve()` closes the bridge before it
  calls that `server.stop` (by decision), so the three steps above start late by as long as
  `WebSocketBridge.close()` takes.** `serve()`'s stop order is then: `websocket_bridge.close()`,
  `server.stop(grace)` (health `NOT_SERVING`, transport, `servicer.close()`), the wait for
  the stop event. Why first: the bridge is a gRPC client of this server, and the calls it
  has handed on need the server to answer them; stopped first, the server would cancel a
  stop of the bridge's that still waits for a command thread, and a stop cancelled there is
  lost (`websocket-bridge.md`, "A stop is never cancelled because its connection ended").
  **The window this leaves:** until `close()` has returned, the server is as it was before
  the signal. Health says `SERVING`, the gRPC port accepts new calls from native clients,
  and the servicer's stop flag is not set, so a command that starts motion (a jog start, an
  MDI line) sent by a native client in that time is written to LinuxCNC by a server that
  has been told to stop. Without the bridge the same signal gives `NOT_SERVING`, the
  transport stop and `close()` within `SHUTDOWN_POLL_INTERVAL` (0.2 s), and commands that
  are not stops are refused from then on (`SERVER_SHUTTING_DOWN_MESSAGE`). New WebSocket
  calls are not part of the window: `close()` first stops accepting connections and ends
  every connection, after which no frame starts a call (short calls already waiting in the
  bridge for a place are still handed on during the 5 s below). How long the window is:
  - **Milliseconds** when the bridge's connections have nothing in flight, or only streams
    and WaitComplete calls, which `close()` cancels at once. Measured (macOS, a backend
    built like the real server, 3 runs each): `close()` 0.001 s with no call, 0.001 s with
    a stream open, 0.001 to 0.002 s with a WaitComplete pending. Until WaitComplete was
    cancelled with the streams, one pending WaitComplete with a long `timeout` made it the
    full 5.00 s, which was the common case of a page waiting on a move.
  - **Up to 3 s** (`CONNECTION_CLOSE_TIMEOUT_SECONDS` + 1, from the code) while a WebSocket
    client does not answer the closing handshake; the review of the bridge measured 2.01 s
    with 12 stalled streams.
  - **Up to 5 s** (`PEER_END_UNARY_GRACE_SECONDS`) while a short unary call or a command
    that is not a stop, handed on by the bridge, is unanswered: measured 5.01 s with a
    GetStatus whose handler did not return. In that time a command of a WebSocket client
    that still waits for its turn is sent too, as it would be after the page had gone
    (`websocket-bridge.md`, "Disconnecting does not stop motion").
  - **Up to 12 s** (`STOP_ANSWER_WAIT_SECONDS`, counted from the start of `close()`, so it
    includes the times above) while a stop sent through the bridge is unanswered. This one
    bounds how late the server stops, not how long motion can be started (from the rules
    of "Stops first", not measured in this arrangement): a stop that waits for its turn or
    is being written is ahead of every command that is not a stop, so for as long as the
    bridge waits for it no such command of a native client is written before it; the wait
    ends when the stop's RPC is answered, and if the task had not taken the stop by then,
    the stop hold refuses those commands from there on (`STOP_NOT_TAKEN_MESSAGE`). A
    command queued behind a stop that the task does take is written right after it, as at
    any other time.
  - **No total bound is claimed.** `close()` has joins without a timeout (the accepting
    thread, the dispatcher, the stream pool, each connection's writer), each of which ends
    once the sockets are shut and the channel is closed; if one hung, `server.stop` would
    never be called. None was produced (the review: 0.00 s after 240 abrupt disconnects).
  A failure of `close()` (an interrupt included) does not skip `server.stop`
  (`websocket-bridge.md`, "Order in `serve()`"). Do not move `server.stop` ahead of the
  bridge's `close()`. Not built: a way to tell the servicer that shutdown has begun before
  the bridge is closed, which would refuse native commands in the window. The only such
  signal today is `servicer.close()`, and after it a command the bridge handed on that is
  not a stop and still waits for its turn is refused unsent, which is what the grace time
  is there to avoid; a separate "refuse new native commands" state would be a new rule in
  the servicer and was left for a decision of its own.
- `close()` waits for nothing without a limit (the limits below are its own waits; a status
  read that holds the interpreter lock stretches every one of them, so no total is claimed).
  It sets the stop flag first, without the lock; a connect checks the
  flag and publishes its channels in one lock hold, so no connect starts after that. Then it
  sets every stream wake event (they have their own lock), so status streams end even when
  the servicer lock is stuck; the flag has to be set before that, because a stream registers
  its event and then checks the flag. Then it passes through the servicer lock, which waits
  out a connect that had just checked the flag, for at most `CLOSE_LOCK_TIMEOUT` (1 s). Then
  it closes the command helper channel (0.5 s for the channel's own lock, 0.5 s for an idle
  helper to end after its pipe is closed, 0.5 s after a kill), stops
  the error reader and joins the waiting thread and the instance watch (at most 2 s each).
  It never takes the
  command lock: a command in progress can hold that for as long as the task does not answer.
  What holds when it returns:
  - If it got the lock: nothing connects afterwards.
  - If it did not: a connect that was already under way in the lock hold that blocked it can
    still finish (its health report is ignored after `enter_graceful_shutdown`). No other
    connect can.
  - Either thread can still be alive: the waiting thread during a probe (up to 10 s) and
    both threads while the lock is held. The waiting thread then ends without connecting,
    and the error reader ends without reading (`_poll_error_channel` returns nothing once
    the flag is set).
  - `close()` may be called again.
  - A command is not sent afterwards, unless it only stops things. `SendCommand` asks
    `_reason_not_to_send(request, context)` while it waits for its turn (on every look of
    the scheduler, at least every `LOCK_ACQUIRE_SLICE`; `close()` wakes the waiters through
    `wake_waiters()`) and once more with the turn held as the last step before the
    handler, after `begin_command()` (which starts no helper for it) and the serial read:
    with the stop flag set, or with `context.is_active()` false (the client went away while
    the command waited), the answer is `RCS_ERROR` with `not_sent` true and nothing is sent or
    recorded. Keep the check inside the command lock and right before the first thing that
    talks to LinuxCNC.
  - A helper that is in a send when `close()` comes is left to finish it; the thread waiting
    for its reply ends it afterwards. A stop that still arrives after `close()` gets a helper
    of its own, which is ended after the call (`HelperCommandChannel.close()` docstring).
  - **A client must always be able to stop**: sending a stop late is safe, dropping it is
    not. `_only_stops_things(request)` names the commands that are never refused there:
    state `STATE_ESTOP` and `STATE_OFF`, program `abort` and `pause`, jog `JOG_STOP`,
    spindle `SPINDLE_CMD_OFF`. Keep the list short and explicit. Brake engage is not on it
    (braking a turning spindle is not plainly harmless), nor are overrides set to zero. It
    is the same principle as never refusing a stop over a field the stop does not use.
- **`create_server` binds the port last and never starts anything.** Its order: health
  service, LinuxCNC servicer, HAL servicer, the two registrations, the waiting thread, and
  only then `add_insecure_port`. A gRPC server that was never started cannot give its port
  back: `stop()` does nothing on it and the port stays bound until the process exits or the
  object is collected (measured with grpcio 1.76 on macOS). So the port is taken only when
  nothing else can fail: the stop wrapper is installed and the last log line written
  before it, so the bind is the last statement that can raise. Any failure (`BaseException`,
  so Ctrl+C too) turns health to graceful shutdown and closes the LinuxCNC servicer if it
  was built, and re-raises with no port bound. A cleanup step that fails is logged
  (`logger.exception`) and never replaces the failure that caused the cleanup; `serve()`'s
  `finally` follows the same rule when a failure is already propagating
  (`failure_is_propagating`). The stop wrapper called on its own runs all three steps and
  then raises the first failure, logging any later one. Do not start the server on a
  failure path to free a port: a half-built server could serve the machine RPCs.
  - What a failure leaves: no port, no transport, no LinuxCNC servicer thread once `close()`
    has done its work (see the bounds above). The HAL servicer has no `close()`, so a HAL
    component already created stays until the process exits.
  - A bad address or a port in use is now found after the servicers exist. In `always` mode
    (and `auto` when it chose `always`) with LinuxCNC running, the error reader runs from the servicer's construction until that
    `close()` (HAL construction and the registrations, milliseconds) and can take a message
    from LinuxCNC's queue in that time; that message is lost to the GUI. The same was already
    true of a HAL failure. In `on-demand` and `off` mode nothing is read. No address check
    before the servicers was added: it would have to copy gRPC's address parsing and still
    could not promise that the real bind succeeds.
  - Clients see no difference: nobody can connect before the bind, and health starts as
    before.
  - A server that `create_server` returned and that is never started keeps its port after
    `stop()`, for the same reason. Start it or let the process end.
  - **`serve()` binds the WebSocket bridge's port next, before `server.start()`**, by the
    same rule: after `create_server` has returned (the bridge's target and limits come from
    the server that was built), `WebSocketBridge.bind()` takes the port without accepting,
    then `server.start()`, then the bridge's `start()`. A WebSocket port that cannot be
    bound raises out of `serve()` with the gRPC server never started; the `finally` closes
    the bridge and calls `server.stop`, whose wrapper closes the servicer, and whose event
    on a never-started server is already set (measured, grpcio 1.76), so nothing waits for
    `SHUTDOWN_WAIT_TIMEOUT`. What that failure leaves is what a gRPC port in use leaves,
    plus the gRPC port itself, bound until the process exits (it exits 1). Bound after
    `server.start()`, as it first was, a busy WebSocket port let the server answer calls
    for a moment on every restart a supervisor made.
    `test_busy_websocket_port_never_starts_the_grpc_server` (`tests/test_server_options.py`).
- **`serve()`'s signal handler only appends to a list**; the main thread polls it every
  `SHUTDOWN_POLL_INTERVAL` (0.2 s) and then stops the server in a `finally`, which also
  covers a failed `server.start()`. The handlers are installed before `create_server` is
  called (it can take as long as a probe), so a signal during startup is recorded: the
  server is created, started, and stopped on the loop's first pass (with the WebSocket
  bridge: bound, the server started, the bridge started, then the bridge closed and the
  server stopped). If `create_server`
  raises there is no server to stop and only the handlers are restored. The stop is
  `stop(grace=SHUTDOWN_GRACE_PERIOD)` (5 s) and its event is waited on for at most
  `SHUTDOWN_WAIT_TIMEOUT` (15 s), then an error is logged and `serve()` goes on: gRPC starts
  its native server before its serving thread, and if that thread cannot start, the event of
  a later stop is never set. A handler runs in
  the main thread in the middle of whatever it was doing, so anything that takes a lock
  there can deadlock against the interrupted code: stopping the server, logging, and also
  `threading.Event.set()` (its condition lock is not reentrant, and `Event.wait()` holds it
  briefly). `serve()` puts the previous `SIGINT`/`SIGTERM` handlers back in that `finally`,
  after the server has stopped, whether it returns or fails. A previous handler of `None`
  (one not set from Python) cannot be put back; `serve()` installs `signal.SIG_DFL` instead,
  the closest there is, because leaving its own handler would swallow every later signal.
- Known and left as in 1.0: `_reconnect()`'s backoff sleeps (up to 16 s) are not interrupted
  by shutdown, so a process stopping while an RPC is in one can exit later than the grace
  period. StreamStatus's wait between updates is interrupted (see Streaming waits).

**Connecting**: `_connect(expected_snapshot=None)` runs one at a time (`_connect_serializer`)
and builds everything **outside the turn and the state lock**: with the helper it first starts
a new `HelperCommandChannel` (the helper's own `stat.poll()` is its connection check, so a
LinuxCNC that is down fails the child, not this process), then creates the new `stat`, command
channel (the helper channel, or `linuxcnc.command()` without the helper; either must have an
int `serial`, else `LinuxCNCNotSupported`, before anything is polled, see "LinuxCNC version")
and `error_channel` in locals and polls the new `stat` twice. Only then `_publish_connection` takes the state lock,
checks the stop flag, the gone reason and (from `_connect_if_unchanged_since`) the snapshot, and
tries for the turn without waiting (see Thread Safety); with both held, `_swap_in_connection`
only assigns: the three channels, `_latest_dispatch_record = None`, an empty
`_issued_linuxcnc_serials`, the hold decision (`connection_replaced`, see "Stops first": a new
echo serial behind the newest good read taken *before the new channel's first poll* means a
LinuxCNC that started again; compared with a later one it could look backwards only because
the old channel read on, `test_a_read_on_the_old_channel_during_the_connect_does_not_end_the_hold`),
the newest good read, the INI settings read beforehand (`_read_ini_for_a_connect`, through `_admitted_ini_read`
and `_read_ini_values`, outside every lock, or None when the new status shows the machine in cycle) and the auto error mode decided
from them (`_auto_error_mode_for`), `_connection_generation += 1`, and the health listener
(`_set_connected`). A stop waits for a connect only for that. A failed attempt changes nothing and ends the helper it started; a successful one
ends the previous helper. A connect that cannot publish (closed, gone, snapshot changed) ends
its helper.
