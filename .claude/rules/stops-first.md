---
paths:
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "src/linuxcnc_grpc/command_scheduler.py"
  - "src/linuxcnc_grpc/call_budget.py"
  - "src/linuxcnc_grpc/server.py"
  - "tests/test_stop_priority.py"
  - "tests/test_command_scheduler.py"
  - "tests/test_call_budget.py"
  - "tests/test_e2e.py"
  - "src/linuxcnc_grpc/command_helper*.py"
  - "tests/test_command_helper.py"
---

**Stops first (`command_scheduler.py`, `_send_stop`, `_send_holding_the_turn(for_a_stop=True)`,
`_wait_out_the_hold`, `call_budget.py`)**. Measured on the LinuxCNC 2.9.4 simulator, task frozen
by `SIGSTOP` where it says so; raw output and scripts are not in the repository. Do not change any rule here without measuring again.
- **Measured facts it rests on.** A command call writes its message to LinuxCNC's FIFO
  command queue (one for all NML clients; the write assigns the serial) and then waits up to
  5.0 s for the task to echo it, returning as soon as the echo arrives. Nothing overtakes the
  queue; a task that does not run acts on nothing. The serial is known only when the call
  returns. With the old RLock a stop waited behind every command that got the lock before it,
  in no order: an E-stop behind three queued commands was written after 5-8 s at random,
  behind ten after about 30 s. A command written after a stop the task has not taken yet runs
  right after that stop when the task runs again (an E-stop, then a queued mode change). A
  healthy task echoes an E-stop in about 150-200 ms, an abort in about 70 ms, a jog stop in
  about 25 ms. A jog stop (any command the task refuses with an operator message) sent in
  E-stop is echoed in 22 ms while LinuxCNC's error queue has room; once 25 messages are
  unread (a headless sim with nobody reading the error channel) the task blocks 5.0 s on the
  next one and takes nothing else meanwhile, then echoes it.
- **Design: a stop is written by its own RPC.** `_send_stop` checks the connection (flags),
  takes its response serial (own lock), checks the index against `BINDING_INDEX_BOUNDS`
  (`_check_stop_before_accepting`; a refusal there accepts nothing and refuses nothing), then
  `take_stop_turn(stop_rank(request))` and sends through `_send_holding_the_turn(...,
  for_a_stop=True)` like any command, on its own gRPC thread in the command pool. After the
  turn has passed it reads `acknowledged` (`_task_has_echoed`), as any command does. Once it
  waits for its turn nothing withdraws it: it is sent with `SERVER_OWNED_SEND` as context
  (client gone and shutdown do not refuse a stop). A client with a shorter deadline gets
  `DEADLINE_EXCEEDED`; the stop is still written and still held (1.0 behaviour). There is no
  stop sender thread, no stop job, no early answer and no collapse of identical stops (each
  RPC writes its own message).
- **One writer.** Every command, stops included, is written by the one command helper process
  (or, in-process, the one command object), one message at a time, so the order the scheduler
  gives out turns is the order LinuxCNC takes the messages in. Measured with an earlier
  implementation of the same order rules: a stop written a median of 1 ms (max 69 ms) after the
  call ahead of it returned; 0 inversions in 3000 jog start/stop pairs with the lock free and
  in 3000 with a third client busy; the E-stop behind a blocked command in effect 190-290 ms
  after SIGCONT. With stops first: the E-stop's helper call began within 2 ms of the blocked call's answer in every run (task continued at 2 s and at 8 s, three runs each, also behind coolant's first message); its RPC answered when its own call returned, at 2.2 s and 8.2 s, acknowledged true once the task ran.
  The scenarios in full (task frozen by `SIGSTOP`, three runs each, times from the scenario's
  first command; "before" is the server without stops first, run the same way; written
  before / now, answered before / now): E-stop at 0.2 s behind a mode change blocked from 0,
  task continued at 2 s: 2.06 / 2.05-2.07 s (when the mode change returned), 2.25 / 2.17-2.19
  s; the same, continued at 8 s: 5.01 / 5.02-5.03 s (8.09 s in one run), 8.17 / 8.20-8.22 s;
  E-stop at 1.0 s behind a blocked mode change and two queued commands, continued at 8 s:
  8.11 s (5.01-8.12) / 5.02 s, 8.24 / 8.19-8.26 s; E-stop at 0.5 s while `coolant` waits on its
  first message, continued at 8 s: 8.12 / 5.01-5.02 s (when mist returned, flood not sent),
  8.26 / 8.13-8.23 s; task running with the error queue full (E-stop, six jog stops at 0.3 s,
  5 s each in E-stop, a second E-stop at 1.0 s): second E-stop written 25.35 s (15.33-25.35)
  / 1.005 s, at once, because the server read the error queue (its default without a GUI),
  answered 25.48 / 1.13-1.15 s; `SIGTERM` to the server at 1.2 s, E-stop behind a blocked
  command, continued at 8 s: 5.04 / about 5.03 s (during the shutdown), `UNAVAILABLE` at
  6.36 s / 6.0-6.3 s. Every answer "now" `acknowledged` true, except `UNAVAILABLE`. The
  commands queued behind the blocked one were refused when the E-stop arrived; `coolant`
  sent its first message and not its second.
- **A stop's way to the writer reads no status and waits for no state lock.** Inventory, produced by
  `TestStopsNeedNoStatus` (six stops x helper alive, dead, after `close()`, LinuxCNC gone;
  the state lock held by another thread and every poll blocked; a recording lock and poll
  list every attempt in order up to the hand-over, recorded by wrapping the channel's
  `_forward`): **no state-lock attempt and no status read before any hand-over, in all 24
  cases**, and a second, different stop under the same blocked status is handed over too (the
  first stop's own `acknowledged` read, after its turn, then waits for the lock; that is after
  the hand-over). What makes it so:
  - `_abort_if_disconnected` reads `_connected` and `_linuxcnc_gone_reason` without a lock;
    `_next_serial` has its own lock; `_reason_not_to_send` reads flags.
  - The index of a jog stop or spindle off is checked against `BINDING_INDEX_BOUNDS` (16
    joints, 9 axes, 8 spindles) only, before acceptance and in the handler
    (`_index_bound` with `for_a_stop`). Measured, machine on (sim: 3 joints, XYZ, 1
    spindle): a jog stop for joint 10 or axis W is taken in about 28 ms and changes nothing; a
    spindle off for spindle 5 is taken and LinuxCNC posts "Attempt to stop non-existent spindle
    <5>" (an operator error, which counts towards LinuxCNC's error queue like any).
  - A helper started for a stop (in its call, `_process_ready_for_a_call`; also a call after
    `close()`, also the admission gate's fresh helper once gone) runs
    `command_helper_process.py --without-status-check`: it opens the command channel and is
    ready, no `stat.poll()`. Creating the command channel does not show that LinuxCNC runs.
    Measured: with LinuxCNC shut down the helper was ready in 28 ms, left no shared memory or
    semaphore, and an E-stop returned without error with `command.serial` unchanged, so the
    server answers `RCS_ERROR`, `not_sent` (`COMMAND_NOT_ACCEPTED_MESSAGE`). Such a helper is
    never used by a command that is not a stop (`has_running_helper()`, `restart_if_lost()`,
    `_process_ready_for_a_call()` treat it as not running for them); the stop detaches it
    before its turn passes and ends it afterwards (`detach_helper_started_for_a_stop`,
    `reap_detached_helper`, in `_send_holding_the_turn`'s `finally`). The child is disposable, so a failed connection cannot poison the
    server.
  - No pre-send read: the stop is judged by the newest good read (`_newest_echo`).
    `_status_can_judge(..., may_declare_gone=False)` compares it with the serial; on a stop's
    path it only answers (False: `acknowledged` unset, the serial not accepted by a targeted
    WaitComplete, nothing held) and **declares nothing**.
  - **A stop only reads the gone flag.** It makes no shared memory check of its own; finding
    LinuxCNC gone is the instance watch thread's and the other commands' job. Once the flag is
    set, the admission gate sends the stop through a helper started after it. A declaration
    made by a holder of the turn sets only the reason (`_declare_linuxcnc_gone(
    holding_the_turn=True)`); the reporting thread does the rest under the state lock.
  - **Normal commands prepare before the turn** (`_prepare_before_the_turn`): first they wait
    out the hold (`_wait_out_the_hold`, below); then a dead or unchecked helper is replaced
    with its status check (`restart_if_lost(raise_on_failure=True)`; a start that fails
    refuses the command, `not_sent`), the commands of `COMMANDS_READING_THE_STATUS_FIRST` read
    their bounds (`_read_bounds_before_the_turn`), and program open resolves its path
    (`_validate_nc_path`, used by `_handle_program_cmd` when it holds the turn). The
    `_Preparation` carries the connection generation. With the turn held,
    `_preparation_still_holds` checks only flags (the same generation, `has_running_helper()`);
    if not, the turn is given back and the command prepares again, at most `MAX_TURN_ATTEMPTS`
    (3) times, then it is refused with `PREPARATION_KEPT_FAILING_MESSAGE` (`not_sent`). Under
    the turn a command that is not a stop never starts a helper (`CommandHelperNotRunning`):
    if its helper dies between two messages, the rest is not sent and the helper is replaced
    after the turn. The per-turn fields (`_turn_stops_accepted_at_arrival`,
    `_turn_preparation`) are cleared only while the thread still holds the turn (they belong to
    the next holder afterwards). The `acknowledged` read is made after the turn was given back.
  - A connect holds the turn only to publish (see "Connecting").
  - **What a stop can still wait for**: the binding call of a message already written, until
    LinuxCNC's task echoes it or about 5 s (twice for program open, which the binding sends as
    two messages in one call), the shared memory check of the command holding the turn (two
    small /proc reads), the stops ahead of it, and then LinuxCNC's own wait for its own echo
    before its RPC answers.
  - **What still delays a stop: the interpreter lock.** LinuxCNC's binding holds it while a
    status read waits for a held status buffer, so the whole process stops for up to the read
    timeout. Measured, 5 natural hits each, E-stop with one GetStatus blocked in its read:
    default 0.1 s read timeout, client send to handler 1.0-2.5 ms and handler to hand-over
    1.4-2.6 ms; helper killed first, handler to hand-over 27-32 ms (a helper started for the
    stop without the check, 25-30 ms); 40 GetStatus calls at once, 2.2-3.1 ms and 2.7-3.1 ms.
    With `--status-read-timeout 10`: send to handler 9.49-9.51 s (the rest of the blocked read,
    during which `GetServerInfo` also took 9.5 s), then 2.6-8.5 ms to the hand-over (29-31 ms
    with the helper killed). Keep the default timeout. No end-to-end bound is claimed.
    LinuxCNC's INI reader holds the interpreter lock the same way; it is read once per
    connection and not started while the last status shows the machine in cycle (see "INI
    settings"), so a read delays a stop only when it runs while the machine is idle or a cycle
    starts in the gap before it (not excluded).
- **The scheduler.** One `threading.Condition` (the innermost lock), the turn holder (thread id,
  depth; only connects re-enter), a sorted list of `_WaitingStop`s (one per stop RPC thread), a
  FIFO of connect tickets and one of command tickets. A stop's turn is **handed to its thread**
  under the mutex (`_hand_turn_to_next_stop_locked`, called when a stop arrives, on every
  release, and by each waiting stop every `STOP_TURN_RECHECK_INTERVAL` (50 ms), so a hand-off an
  exception cut short is made by the next look); the chosen stop leaves the queue only once the
  turn is assigned to it, and `take_stop_turn` removes its own entry on every way out. When no
  stop waits: the oldest connect, else the oldest command ticket, and a command only if no hold
  is active. Ticket order is the order handlers reached the scheduler, not exactly RPC arrival.
  `SendCommand` calls `release_if_owned()` once more after `_send_stop`, as a last resort.
- **Stops: rank and the passing limit.** `stop_rank`: state (E-stop, machine off) 0, the rest 1.
  `_choose_next_stop_locked` (it only chooses; the hand-off removes): highest rank then earliest,
  but a stop that an E-stop or machine off has already passed `MAX_TIMES_A_STOP_IS_PASSED` (1)
  times is not passed again, so a stop waits for the stops accepted before it and at most one
  E-stop or machine off accepted after it (plus the message being written).
- **Rule: what a stop overtakes is refused.** The stop counter (`stops_accepted`, incremented by
  `take_stop_turn`) is read as the **first statement of SendCommand**. A command whose counter
  changed is refused `STOP_OVERTOOK_COMMAND_MESSAGE` (`not_sent` true): at once while it waits,
  at the last check before the handler, in `_command` before its first message, and **at the
  helper hand-over** (`_admit_helper_message` compares the counter again, under the channel's
  lock, after the request line is serialized and right before it is written: this narrows the
  gap after `_command`'s check to the write itself, it does not close it; a stop accepted in
  that instant goes next, as the turn is already held);
  between two messages of `coolant`, `set_limit`, `override_config`, `program_options` the rest
  is not sent (`STOP_CUT_COMMAND_MESSAGE`, `not_sent` false, partial dispatch recorded).
  `program_open` is one binding call and is not cut. Why refuse: with stops first and nothing
  refused, a jog start that was waiting when another client's jog stop arrived was written
  after the stop and left the axis moving in 995-1000 of 1000 pairs while a third client kept
  the server busy. Measured: 3.5-6.2 % of one client's back-to-back feed overrides against another client's stop every 50 ms (8 of 198, 13 of 209, 7 of 198), 0.07 % against a jogging client (1 of about 1500, three runs), all overtaken and `not_sent`, none lost; 6000 jog start/stop pairs from two clients 0-2 ms apart (3000 with the lock free, 3000 with a third client streaming feed overrides): 0 inversions, X never left moving, the start refused in 300-319 of 1000 (978-993 with the third client); a burst of 25 commands: 11 refused each time (limit 14).
- **Rule: the hold (written stops only).** After a stop's call returns, `_send_holding_the_turn`
  records it **before the turn passes**: `stop_written(serial, taken=False)` (an `_UntakenStop`
  in write order; `serial` None when the status cannot judge it, which holds nothing), or
  `stop_lost()` (a `_LostStop`) when its helper was lost with it or anything after its message
  may have gone out failed (also in the `finally`, if nothing was recorded and a message had
  begun). Not written: nothing. A stop taken (the echo at or past its serial, signed 32-bit;
  `observe_echo` from every good read, or `taken=True`) clears every untaken entry up to its
  write number and every lost mark with a lower one (`_stop_taken_locked`), so an older stop's
  outcome never clears a newer one's. `stops_not_taken` is a property computed from the two
  lists on every read (no copy that could fall out of step). A command that is not a stop
  waits out the hold **before its turn** in `_wait_out_the_hold`: while held, it reads the
  status itself (`_read_status_for_the_hold`, under the state lock, no turn held) every
  `STOP_TAKEN_POLL_INTERVAL` (50 ms), for at most `STOP_HOLD_WAIT` (1.0 s) from its arrival,
  then is refused (`STOP_NOT_TAKEN_MESSAGE`, or `STOP_LOST_MESSAGE` when a lost stop holds);
  once the oldest untaken stop was written `STOP_HOLD_WAIT` before its arrival, at once, but
  **after one read of its own** (without it a hold the task has long ended would never be seen
  ended while no client reads the status: measured, every command was then refused at once).
  `wait_for_command_turn` refuses on the hold too and does not give the turn while one is
  active. There is no watcher thread. Never a timer. Stops are never held.
- **Reconnects** (`connection_replaced`, from `_swap_in_connection`): the new connection's
  echo serial is compared (signed) with the newest good read taken **before the new channel's
  first poll** (a later one could be the old channel's, read meanwhile). Behind it: a LinuxCNC
  that started again; entries and marks are dropped and the unknown-outcome marker is cleared.
  Otherwise it is taken for the same LinuxCNC seen through a fresh channel: entries and marks
  stay (the stops may still be in its queue) and the new read is reported as evidence. The
  limit: echo order alone cannot prove identity. A LinuxCNC that started again and whose echo
  has already passed the old value looks the same, and its hold then stays until a stop is
  taken. Every reconnect clears the dispatch record and the issued serials; while the hold is
  active an untargeted WaitComplete then answers `RCS_ERROR` `WAIT_CONNECTION_CHANGED_MESSAGE`
  instead of "nothing sent, so done" (`_latest_command_to_wait_on`). Reconnects come from
  GetStatus/StreamStatus (`_reconnect`) as before. Measured: an E-stop written to the frozen task (answered after LinuxCNC's 5 s, `acknowledged` false), then a forced `linuxcnc.error` on the next status read, taken by a GetStatus, which reconnected (a new helper started): `stops_not_taken` stayed 1 and a feed override was refused with the hold's text, 6 of 6; an untargeted WaitComplete after the reconnect answered `RCS_ERROR` `WAIT_CONNECTION_CHANGED_MESSAGE`, 6 of 6; the hold cleared 0.12-0.19 s after `SIGCONT` (reads through the server).
- **WaitComplete and stops.** A stop is an ordinary dispatch: `_begin_outstanding_dispatch`,
  `_record_dispatch`, `_finish_outstanding_dispatch` in `_send_holding_the_turn`, so an
  untargeted wait that arrives while it is being sent follows it like any command. A stop
  lost with its helper sets `_latest_outcome_unknown` (`WAIT_COMMAND_LOST_MESSAGE`).
- **Two clients streaming stops** (what `stops_not_taken` counts):
  Measured, two clients each sending a stop every 20 ms for 3 s to a frozen task, three runs: 258-268 stops, every one written once the task ran and answered `acknowledged` true; the echo reached the last stop 6.8-7.2 s after `SIGCONT` (one write at a time). `stops_not_taken` stayed 0 throughout: it counts only stops whose call has returned with the echo behind, and while the task was frozen no call had returned (the first was in LinuxCNC's wait), and afterwards each was taken by the time its call returned. Stops waiting for their turn are not counted; they are ahead of every command by priority instead.
- **The worker budget** (`call_budget.py`). Two executors. **The command pool**:
  `SendCommand` alone, sent there by `CommandPoolRouter` (the first interceptor: gRPC takes
  the executor from the handler the whole pipeline returns, through the behaviour's
  `experimental_thread_pool` attribute, read by `_select_thread_pool_for_behavior` in
  grpc/_server.py; the behaviour is wrapped in a plain function because a bound method cannot
  carry the attribute). Its threads are named `linuxcnc-command`; the router logs an error once
  if `SendCommand` runs on another thread (a gRPC that ignores the attribute).
  `worker_budget(n)` = (health watchers, long-lived calls, command workers, commands): the pool
  has `max(MIN_COMMAND_WORKERS, n // 2)` threads (4 at least), and commands that are not stops
  may take all but `STOP_WORKERS_RESERVED` (2) of them (`max_concurrent_commands`,
  `TOO_MANY_COMMANDS_MESSAGE`); stops are never counted or refused, and a stop holds a pool
  thread for its whole RPC (LinuxCNC's waits included), so many stops sent to a frozen task can
  fill the pool and its queue. **The general pool** (`n` threads):
  health watchers `min(4, (n - SHORT_CALL_WORKERS_LEFT) // 2)`, streams and WaitComplete the
  rest of `n - SHORT_CALL_WORKERS_LEFT` (2): (0, 0, 4, 2) at 1 worker, (4, 4, 5, 3) at 10,
  (4, 26, 16, 14) at 32. The default of 32 general workers: measured, 32 instead of 10 made no
  difference to the server's idle memory or start-up time (threads start when needed).
  `LongLivedCallBudget`, an interceptor, refuses a stream or WaitComplete
  beyond its share with `RESOURCE_EXHAUSTED` and counts health `Watch` without refusing it (the
  health servicer's own limit answers `UNIMPLEMENTED` first). It counts inside the handler (an
  interceptor runs on gRPC's serving thread before the call has a worker, and can only choose a
  handler) and gives the count back on the handler's end or gRPC's callback, whichever is
  first. Not counted: the other unary RPCs. **What it does not bound**: the router runs before
  the request is read and cannot tell a stop from another `SendCommand`; the pool's queue is
  first come first served; and a command refused over the limit still takes a pool thread for
  the moment its refusal takes. A client that sends `SendCommand` faster than they are refused
  (there is no authentication) fills that queue, and a stop sent then waits behind it before
  its handler runs. And a status read that waits for a held buffer stops the whole process,
  both pools included. Both pools are `ShutdownTolerantExecutor`s (`new_command_pool`,
  `new_general_pool`): `create_server`'s stop wrapper shuts them down only after the
  transport's stop event (at most `SHUTDOWN_WAIT_TIMEOUT`, in a daemon thread so `stop()`
  returns as gRPC's does), and a `submit()` after that returns a cancelled future instead of
  raising into gRPC's serving thread. `TestWorkerBudget` fills the general pool on a real gRPC
  server with 10 workers (4 status streams, 4 watchers, `GetStatus` calls blocked behind the
  state lock and more queued) and every command the limit allows (one blocked in its send, two
  waiting), and requires the E-stop's handler to start within 0.5 s on a command pool thread;
  without the router it fails. Measured on the 2.9.4 sim (32 workers, task frozen holding no
  buffer): the E-stop's handler started 0.4-1.2 ms after it was sent, on a `linuxcnc-command_N` thread, 5 of 5; with the same 14 commands and 64 threads flooding `SendCommand` calls that were refused (about 48,800 per run): 15.6-16.5 ms, 5 of 5. Its RPC answered after about 8.5 s (the blocked command's wait, then its own), `acknowledged` false.
- **Shutdown.** `close()` wakes the waiting commands (`wake_waiters`); they are refused
  (`SERVER_SHUTTING_DOWN_MESSAGE`). A stop already waiting for its turn is still written by its
  own RPC thread; after `close()` the channel starts a helper (without the check) for each stop
  call that still arrives, and **no helper with the status check is started after close()**: a
  command that is not a stop gets `CommandHelperNotRunning` (refused), also for the rest of a
  command under way. No bound is claimed. Test: `test_a_stop_waiting_for_its_turn_at_close_is_written`.
  Measured: `SIGTERM` 1.2 s after an E-stop queued behind a blocked mode change: the E-stop was written when the mode change's call returned (about 5 s), during the shutdown, and was in effect after `SIGCONT`, 3 of 3 (its RPC ended `UNAVAILABLE` as the transport closed); `SIGKILL`: lost, 3 of 3 (it was waiting for its turn in the killed process).
- **Gone.** Stops after "gone" go through a helper started for them (admission gate); the status
  says nothing about them (`_status_can_judge` is false), so they are written and hold nothing,
  and waiting and held commands are refused with the gone text.
- **A stop never waits on a helper that has not started the call ahead.** The helper writes
  `{"id": n, "started": true}` after it has read a request and before it calls into LinuxCNC
  (`command_helper_process.py`). After the hand-over the channel waits at most
  `HELPER_CALL_START_TIMEOUT` (1 s) for that line (`_wait_for_the_start`). When the wait
  ends without it, the pipe is looked at once more without waiting (`line_already_written`):
  a line there is judged like one that came in time, so a helper whose "started" line came as
  the wait ended is **not killed** (it is inside, or about to enter, its call to LinuxCNC) and
  the reply is awaited as for any call. Only if there is still nothing is it killed, and then
  everything it wrote is read (`kill_and_read_the_rest`):
  - the first line is exactly `{"id": n, "started": true}` (`id` an `int`, not a `bool`, equal to
    the request's; `started` the JSON literal true; no other field): the call is under way.
    Compared with types, because `{"id": true, "started": 1}` equals it in Python;
  - dead (killed, or ended by itself) and **nothing at all** after the request: it never
    began the call and, dead, never will, so LinuxCNC was given nothing:
    `CommandHelperDidNotStart`, `not_sent` true (certain), and a stop is sent once more;
  - **anything else is unknown**: a "started" line written between the last look and the kill,
    a partial line, a final reply without its "started" line before it (the call may have
    run), a line for another request, a line that is not JSON, a failed read, a helper that
    could not be ended, or any exception while finding out (`_hand_over` catches it). All of
    these are `CommandHelperLost`, `not_sent` false, `helper_was_lost`, a lost stop holds,
    and a stop is not sent again. The in-flight flag, the helper reference and the loss record
    are cleared or set in a `finally` (`_forget_helper_after_a_failed_start`), so no failure
    leaves the channel "in flight".

  Tests: `TestAFailureWhileLookingAtAKilledHelper` (the drain fails after the kill: "may have
  been sent", channel cleared; a stop holds as lost and is not retried),
  `test_an_unexpected_first_line_leaves_the_outcome_unknown` (final reply, other id, not
  JSON, `{"id": true, "started": 1}` followed by a final reply; a stop is handed over once), `TestAStartLineThatComesAsTheWaitEnds` (not killed, the
  reply awaited).

  **A helper killed inside its call** (the rare race above; also one killed after
  `HELPER_REPLY_TIMEOUT`) could die holding the command or status buffer's semaphore (the
  call writes the command and reads the status while it waits for the echo), which LinuxCNC
  takes without SEM_UNDO: that channel then stays blocked until LinuxCNC is restarted. **The
  server only logs this, by decision.** The channel reports a helper lost after a whole
  request to `on_helper_killed_in_a_call` only once its exit has been collected
  (`exit_status` set; not after a wait that timed out or a kill that failed, when it may
  still be in its call), and `_log_buffers_held_by_a_dead_helper` logs one error line if a
  semaphore reads 0 with that pid as the process of its last operation (`semctl(GETPID)`).
  It never declares LinuxCNC gone, changes health or calls `on_unrecoverable`: a pid can be
  reused and the value can change between the two reads, so one look proves nothing, and a
  false "gone" would stop the server of a healthy machine. A status buffer that really stays
  taken is still found by the status reads' own check (`_check_semaphore_holder`, two
  findings). A blocked command buffer is not detected beyond the log line: commands then
  time out in LinuxCNC's own wait. Not looked at where the semaphore cannot be read (not
  Linux, no NML keys, a container that does not share the PID namespace: GETPID 0). Tests:
  `TestABufferHeldByAHelperThatDiedInItsCall` (exit collected and a buffer held by the dead
  pid: one error line and nothing else, for each buffer; a free semaphore: nothing; exit not
  collected: no look at all). Measured on the
  2.9.4 sim, a helper SIGKILLed right after its "started" line (feed override, the server's
  real helper script): 0 of 3000 left the command buffer's semaphore held (600 rounds with
  delays of 0 or 0-3000 us, 1500 with 0 or 0-300 us, 900 with 0 or 0-30 ms, which spans the
  whole call: 142 of those had returned before the kill), and 0 of 900 the status buffer's.
  In 1709 rounds the killed helper had made the last operation on the command semaphore,
  i.e. had written its message and let go. A child that took the
  semaphore with `semop(-1)` and was killed left value 0 with its own pid as holder, which is
  what the check looks for. With the look before the kill, a helper is only killed after a
  call start that took over a second, so the race needs that stall to end within
  microseconds of the kill.

  What is not certain: whether a helper that did write "started" sent anything. After
  "started" the wait is LinuxCNC's own (the accepted one-writer limit) under
  `HELPER_REPLY_TIMEOUT`. While a request of a command that is not a stop waits for room in the
  pipe, the write gives up as soon as a stop has overtaken it (`give_up_writing`, asked every
  `HELPER_WRITE_LOOK_INTERVAL`, and again right before every write but the first, so a stop
  accepted during a wait or between two partial writes never finds the rest of the line
  written after it: `test_a_write_that_waited_for_room_asks_again_before_it_goes_on`,
  `test_a_write_that_took_part_of_the_line_asks_again_before_the_rest`); the newline never went
  out, so the helper is killed and nothing was sent. A stop whose non-delivery is certain (broken pipe before the write, or no
  "started") is written once more through a new helper (`_forward`); after "started" the
  uncertainty stays. Tests: `TestAHelperThatDoesNotStartTheCall`,
  `test_a_write_into_a_full_pipe_gives_up_when_asked`. Measured on the 2.9.4 sim (5 runs each):
  the helper SIGSTOPped before it read a feed override, an E-stop sent 0.2 s later was written
  0.83-0.85 s after it was sent (about 1.04 s after the hand-over), the feed override answered
  `not_sent`; the helper SIGSTOPped after "started" (inside a call to a frozen task, then the
  task continued): the E-stop was written 29.8-29.9 s after it was sent, at
  `HELPER_REPLY_TIMEOUT`, the command answered "may have been sent". Healthy medians with the
  "started" line, 100 each: E-stop 205 ms, abort 77, jog stop 28.6, mode change 54, feed
  override 31.2 (31.4 without it). Again with the look before the kill
  (5 runs): helper SIGSTOPped before it read, E-stop written 0.82-0.84 s after it was sent;
  medians of two runs of 100 each, E-stop 217 and 215 ms, abort 88 and 81, jog stop 28.4 and
  30.4, mode change 59 and 57, feed override 30.0 and 30.5. Against the previous release (healthy
  sim, 100 commands each, previous release / this one, run one after the other, twice,
  measured before stops were written by their own call): E-stop 121/118 then 122/122 ms (the E-stop
  median moves between about 110 and 200 ms from run to run with either), abort 76/73 then
  74/72, jog stop 27/31, mode change 51/52 then 51/53, feed override 28/29 then 29/30. With
  stops written by their own call, 100 each: E-stop 216 ms (moves between about 110 and 230 ms
  from run to run; the RPC now answers when its call returns), abort 82, jog stop 28.5, mode
  change 57, feed override 31.
- **A stop's `acknowledged` is opportunistic.** After its turn, a stop's RPC only tries the state
  lock (`_task_has_echoed(..., wait_for_the_lock=False)`); taken, `acknowledged` is unset and the
  RPC returns, so a status read holding the lock cannot keep command threads that other stops
  need. The hold is recorded before the turn passes and needs no lock. Normal commands keep the
  blocking read. `TestAStopsAcknowledgementDoesNotWaitForTheStateLock`. Measured (state lock held
  6 s by a measuring hook, 14 jog starts held in their preparation, three E-stops 0.2 s apart,
  3 runs): the E-stops were written 2-57 ms after they were sent and all answered within 0.6 s,
  `acknowledged` unset; the jog starts were refused as overtaken.
  One holder of that lock is the command ahead of the stop: it gives the turn back and then
  makes its own blocking `acknowledged` read, at the moment the stop's call goes out. A test
  that asserts a stop's `acknowledged` true must keep the two reads apart: hold the stop's own
  call until the command ahead has answered (`answer_the_command_ahead_before_the_stop` and
  `BlockingInProcessCommand.pass_the_block_to` in `tests/test_stop_priority.py`), and release
  stops behind each other one at a time. Without that it fails about once in a few hundred runs
  under load, with `acknowledged` unset.
- **A dispatch the status cannot judge has an unknown outcome.** `_record_dispatch` with
  `accept_for_targeted_waits` false (another LinuxCNC's status, or LinuxCNC gone) also sets
  `_latest_outcome_unknown = WAIT_OUTCOME_NOT_JUDGED_MESSAGE`, in the success and the partial
  dispatch paths: an untargeted WaitComplete answers RCS_ERROR instead of comparing that serial
  with the wrong echo. WaitComplete also looks at the gone flag again after its own poll (a
  holder of the turn sets it without the state lock). `TestAWaitOnACommandTheStatusCannotJudge`.
- **A stop's helper is chosen once and leaves with it.** `begin_command(for_a_stop=True)` starts
  nothing; the call starts one if needed, once the admission gate has said which kind
  (`_decide_process_for_this_message`). A helper started for a stop is taken off the channel
  while the stop still holds the turn (`detach_helper_started_for_a_stop`) and ended outside it
  (`reap_detached_helper`), so no later command, a stop included, borrows it.
  `TestAStopsOwnHelper`.
- **A queued command refused at its turn for the hold reads first.** A hold published while a
  command waited for its turn (the stop was accepted before the command arrived, so it is not
  overtaken) makes `wait_for_command_turn` return the hold text with nobody having read the
  status. The command then prepares once more (`_send_command_that_is_not_a_stop`), and the
  preparation reads before it refuses. Every such read waits for the state lock at most
  `HOLD_READ_LOCK_TIMEOUT` (1 s). `TestAQueuedCommandHeldByAStopPublishedWhileItWaited`.
- **`stops_not_taken` changes on reads.** It falls when a good status read shows the echo, so a
  servicer used directly, without `create_server`'s instance watch (which polls every 2 s), keeps
  a stale count while its clients call only GetServerInfo. A held command reads for itself.
- **Tried and removed** (do not rebuild without knowing why they went):
  - **Parallel stop writers** (a pool of stop helper processes writing a stop at once, next to a
    normal command's send). With two writers the write order cannot be known, so neither the
    hold nor WaitComplete can be judged: measured over 616 stops handed over right after a
    normal command, the command reached LinuxCNC after the stop 2 times, and 1-3 of 1000 jog
    start/stop pairs were written in the other order.
  - **A stop sender thread with early answers** (stops accepted by the RPC, written by one
    sender thread, the RPC answered within a second with a progress value). Stops accepted but
    not yet written needed owners, recovery when the sender died, and a final publication of
    each outcome, and repeated fixes could not make that sound: a stop could disappear
    before its hand-over and hold for ever, recovery could report `not_sent` after another
    sender had written the same stop, and a partial recovery could give WaitComplete a false
    `RCS_DONE`.
- Tests: `tests/test_command_scheduler.py` (rewritten for this scheduler: turn order, the
  passing limit, connects, overtaking, the hold, lost stops, a fake clock where time matters),
  `tests/test_stop_priority.py` (the servicer through the helper stand-in, with `StandInTask`
  moving the echo serial unless frozen, `BlockedStatus` holding the state lock and blocking every
  poll, and in-process with a blocking command object), `tests/test_call_budget.py`. Among them:
  `TestAFailureAtAnyStatementOfAStopsTurn` raises, by a line tracer on the stop's RPC thread, an
  `InjectedEnd` (a `BaseException`) and a `RuntimeError` at every statement of the stop's turn in
  the servicer (`_send_stop`, `_send_holding_the_turn`, `_status_can_judge`, `_record_dispatch`,
  the outstanding-dispatch pair, `_nothing_was_written`, `_linuxcnc_took_a_message`,
  `_admit_helper_message`, `_command`) **and in the scheduler** (`take_stop_turn`, the hand-off and
  choice, `stop_written`, `stop_lost`, `_stop_taken_locked`, `_update_hold_locked`,
  `release_if_owned`, `_release_locked`); `try` and `pass` lines are skipped (they run no code,
  and in CPython 3.12 an exception injected at a `try` line escapes an enclosing `with`). 131 of
  the 214 points per kind are reached; each case checks the turn is free, no stop is left
  waiting, the count matches the hold, and a later stop is written with nothing held after.
  `test_a_stop_after_the_last_check_is_still_caught_at_the_hand_over` (a stop accepted in the
  admission gate refuses the message there), `test_waiting_stop_is_sent_although_its_client_went_away`
  (`test_command_helper.py`), `TestNoCheckedHelperAfterClose`, `TestMalformedReplySerial`
  (below), `test_both_pools_are_shut_down_after_the_transport_has_stopped`. The hold wait is
  patched short only in the tests that wait it out; `NEVER` (30 s) elsewhere. A held command is
  detected by its own status reads (`wait_until_held`). The e2e suite has `TestE2EStopsFirst`.
  The frozen-task test runs `frozen_stop_round` up to `FROZEN_STOP_ROUNDS` (3) times, until the
  mode command had its turn before the E-stop (else it is refused as overtaken): the order in
  the server is read from the answers, the pauses only pace it. It checks the E-stop's serial is
  the mode command's plus one, its RPC answered after LinuxCNC's waits (> 5 s) with
  `acknowledged` false, the queued feed override refused (overtaken or held), `stops_not_taken`
  1 and a command refused while frozen. Each round freezes with `stop_task_holding_nothing`,
  thaws on every way out and, only if the E-stop was submitted, waits for that RPC to end. An
  RPC the server answered ended after the stop was written (the hold is recorded before, so
  from then on a count of 0 means taken; a count sampled earlier could be 0 because the stop
  was not written yet); one its client ended (a deadline) may leave the stop still queued, so
  then the round first waits until it has been counted. Then it reads the server (GetStatus)
  until the echo reaches the E-stop's serial (when its answer carried one) or
  `stops_not_taken` is 0, before it puts the machine back on; a round that never submitted
  it does not wait. It fails if that fails (unless the round already failed). The
  two-client test checks that nothing is lost silently, that the final echo reaches the highest
  accepted serial, that jogs were seen moving and the axis never left moving, and that the final
  jog stop was answered and stopped the axis.
