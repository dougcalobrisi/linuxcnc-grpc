---
paths:
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "tests/test_linuxcnc_service.py"
  - "tests/test_command_helper.py"
  - "tests/test_e2e.py"
  - "proto/linuxcnc.proto"
  - "examples/**/mdi_command*"
  - "examples/**/mdi_command/**"
  - "docs/content/api-reference/linuxcnc-service.md"
  - "docs/content/guides/commands.md"
---

**WaitComplete**: waits on the latest command this server dispatched and **ignores
`request.serial`** (legacy semantics, same as 1.0.0; the serial is only echoed back). Do not
make it target a specific serial: that changes results for existing clients (after send A,
send B, a wait on A's serial must report B).
It does not call `linuxcnc.command().wait_complete()` and holds no lock while waiting. It
takes its target once, under the dispatch lock (`_latest_command_to_wait_on`, which never
waits for a status read), then loops: resolve the target under the dispatch lock (rule 1
answers here, before any lock is taken for a read), take the
state lock (bounded by the deadline, `_acquire_lock_until`), `stat.poll()`, read
`echo_serial_number` and `state`, release, decide in `_completion_state`, sleep
`WAIT_COMPLETE_POLL_INTERVAL` (50 ms). An estop sent meanwhile is not blocked.
Because the target is taken once, at the start, a command sent by another client during the
wait is not followed: the wait returns `RCS_DONE` (rule 2) once LinuxCNC has moved past its
target, even if the newer command is still running. In 1.0 the second command queued behind
the wait, so this is a difference in results, and the changelog says so.
The rule in `_completion_state`, checked in this order. Rules 2 to 4 mirror the comparison in
LinuxCNC's own `wait_complete` (`emcWaitCommandComplete` in `emcmodule.cc`). Rule 1 is this
server's own: the native function has no such shortcut, but nothing dispatched through this
server means there is nothing of ours to wait for.
0. (Untargeted waits only, checked before the others.) The target is, in this order: the
   command being sent (`_outstanding_dispatch`, a `_DispatchInProgress` object; a stop being
   sent is one like any other); else the latest command's unknown outcome
   (`_latest_outcome_unknown`, answered `RCS_ERROR` with its text at once); else
   `_latest_dispatch_record`. The wait holds the object itself, not a number: once the command
   is finished it uses the record and unknown text it left; an unknown text answers
   `RCS_ERROR`, a record goes on to rules 1 to 4. Those values are set under the dispatch lock
   in the step that finishes the command, so a wait sees either the unfinished work or exactly
   what it left, however many commands finish after it. While the work is unfinished the wait
   ends only at its timeout (`RCS_EXEC`). This keeps 1.0's meaning (there the wait could not
   take its target before the send was over) without holding a lock. A missing record while
   the stop hold is active can only come from a reconnect (every stop written makes a record;
   one lost sets the unknown text): the target is then the unknown text
   `WAIT_CONNECTION_CHANGED_MESSAGE` ("The connection to LinuxCNC changed; the latest
   command's outcome is not known"), not rule 1.
1. No record at all, nothing outstanding and no hold active (nothing sent since connecting,
   or a reconnect reset it): `RCS_DONE` immediately, whatever `state` is. Decided in the loop
   as soon as the resolved target is `("record", None)`, before the state lock is taken and
   before any poll, so a read that fails (`linuxcnc.error`), a status that cannot be read
   (`StatusUnreadable`) or a state lock held by another RPC cannot turn it into `RCS_ERROR` or
   a timeout. The gone check and the generation check at the top of each pass still come
   first, and the gone flag is checked once more right before the `RCS_DONE`: a holder of
   the turn sets it without any lock the wait takes, so it can be set after the check at the
   top and before the target resolves to no record; then the answer is the gone one
   (`_linuxcnc_gone_during_wait_response`), not `RCS_DONE`
   (`test_nothing_sent_and_found_gone_after_the_loops_check_is_not_done`). Set after that
   last check, it is the residual any answer has. "Nothing outstanding" is what `_latest_command_to_wait_on` already sorts out: a
   command being sent is a `dispatch` target, an unknown outcome is answered, and a missing
   record while the hold is active is the unknown `WAIT_CONNECTION_CHANGED_MESSAGE`.
   `_completion_state` keeps its own `None` branch.
2. Record with a LinuxCNC serial, echo serial **past** it: `RCS_DONE` immediately, whatever
   `state` is. `state` now belongs to a later command, so it says nothing about the awaited
   one, which may still be executing or may have failed.
3. Record with a LinuxCNC serial, echo serial **equal** to it: `state` if it is `RCS_DONE`
   or `RCS_ERROR`; keep waiting while it is `RCS_EXEC`.
4. Record with a LinuxCNC serial, echo serial **behind** it: keep waiting.

Every record has a LinuxCNC serial (the server needs `command.serial`, see "LinuxCNC
version"). "Past", "equal" and "behind" come from `_signed_serial_difference`, a signed 32-bit
modular difference, in rules 2 to 4. LinuxCNC's serial is a C `int` and LinuxCNC compares with
`int serial_diff = echo_serial_number - serial`, so the order stays right across the wrap
from 2147483647 to -2147483648. Do not compare two LinuxCNC serials with `<` or `>`.

**Targeted wait**: if `request.linuxcnc_serial` is set (`HasField`, so 0 counts), the wait
uses a `DispatchRecord` built from that value instead of `_latest_dispatch_record`, and rules
2-4 apply to it. The value must be in `_issued_linuxcnc_serials` (a deque of the last
`ISSUED_SERIALS_REMEMBERED` = 4096 serials `_record_dispatch` returned, emptied by every
`_connect()`); otherwise the wait returns `RCS_ERROR` at once. That is what stops a serial
from before a reconnect being compared with a restarted LinuxCNC's counter. It is a check on
the number only: if the new connection has itself issued the same number, an old request
passes and follows the new command. `CommandResponse.connection_id` now lets a client see
that the connection changed; the request has no such field, so the server's check is still
on the number only (adding one is additive; not done). A generation change during a targeted wait returns `RCS_ERROR` ("Reconnected
to LinuxCNC during the wait…") instead of re-targeting, because a restarted LinuxCNC counts
serials from the start again. This is the additive way to wait on one command's serial; the
untargeted wait keeps the legacy semantics above.

What a targeted wait proves: no more than rule 2 allows. Once any later command has been
echoed (from this server or another client of the same LinuxCNC, for example a feed override
sent during a long MDI move), the answer is `RCS_DONE` although the targeted command may
still be executing or may have failed. It is exact only while nothing else is sent to
LinuxCNC. This is LinuxCNC's own `wait_complete` rule and is kept on purpose; the docs tell
clients to read the status (`task.interp_state`, `trajectory.inpos`,
`trajectory.current_vel`) to know a motion finished. Never document the targeted wait as
proof of one command's outcome. For multi-message commands the serial is the last message
taken, so the wait covers that message. Residual, not fixed: a reconnect between a wait's
last poll and its response is not seen, so the response can still be `RCS_DONE`.

Other behaviour:
- Each poll compares `_connection_generation` with the value seen when the record was
  taken; if it changed, the wait drops its stale record and takes
  `_latest_dispatch_record` again (rule 1 applies if nothing was sent since).
- Timeout (default `DEFAULT_WAIT_COMPLETE_TIMEOUT` = 5 s) or a cancelled RPC returns
  `RCS_EXEC` with an empty message. `linuxcnc.error` returns `RCS_ERROR` with its text.
- `request.timeout` of 0, a negative number or NaN means the default (NaN fails the `> 0`
  test). An infinite timeout is allowed: the wait then ends when the command finishes, the
  client goes away or the server shuts down (the loop checks `_stop_requested`). A gone client
  is noticed between polls and between attempts at the lock (next point), so within about
  `LOCK_ACQUIRE_SLICE` plus one poll.
- `_acquire_lock_until(deadline, context)` takes the lock in slices of at most
  `LOCK_ACQUIRE_SLICE` (0.1 s). After a slice that timed out it gives up if the deadline has
  passed or `context.is_active()` is false, and otherwise tries again. So a cancelled RPC
  gives up its worker thread even while another RPC holds the lock. The slices also keep the
  timeout below `threading.TIMEOUT_MAX`, above which `Lock.acquire` raises `OverflowError`
  (an infinite deadline used to surface as gRPC `UNKNOWN`).
- Every lock acquisition in WaitComplete goes through `_acquire_lock_until`: taking the
  record and each poll. The connection check at the top (the same test as
  `_abort_if_disconnected`) reads its two flags without the lock. A wait answered by rule 1 takes no state lock at all. If another RPC holds the lock past the deadline, or until
  the client has gone, the wait returns `RCS_EXEC` with an empty message, like any timeout, so
  it cannot overrun its timeout behind a slow lock holder. The first slice is always tried, so
  a free lock is still taken at or past the deadline and for an RPC that is already cancelled.
