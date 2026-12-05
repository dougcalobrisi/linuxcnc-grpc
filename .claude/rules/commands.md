---
paths:
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "src/linuxcnc_grpc/command_helper*.py"
  - "proto/linuxcnc.proto"
  - "tests/test_linuxcnc_service.py"
  - "tests/test_command_helper.py"
  - "tests/mock_server.py"
  - "docs/content/api-reference/linuxcnc-service.md"
  - "docs/content/guides/commands.md"
---

**Command Dispatch**: `SendCommand` uses an explicit `_command_handlers` dict mapping
command type strings to handler methods (no dynamic `getattr` dispatch).

**Spindle commands**: `linuxcnc.command.spindle` takes different arguments per operation, and
the handler must keep these call shapes (taken from the binding source and exercised live on
the 2.9 simulator: forward, increase, decrease, constant, reverse and off all behaved as the
source says):
- Forward/reverse: `spindle(direction, speed, spindle)` or, only when `wait_for_at_speed` is
  true, `spindle(direction, speed, spindle, True)`. Leaving the fourth argument out means
  "don't wait".
- Off, increase, decrease, constant: `spindle(linuxcnc.SPINDLE_OFF, spindle)` and likewise
  `SPINDLE_INCREASE`, `SPINDLE_DECREASE`, `SPINDLE_CONSTANT`. The spindle number is the
  *second* argument. Writing `spindle(SPINDLE_OFF, 0, spindle)` (as 1.0 did) makes every one
  of them act on spindle 0.
- LinuxCNC multiplies the speed by the direction, so a negative speed turns the spindle the
  other way. Forward/reverse therefore reject a negative speed.
- `SPINDLE_CMD_CONSTANT` is implemented (`linuxcnc.SPINDLE_CONSTANT`).
- The brake handler names both states. Anything other than `BRAKE_ENGAGE` or `BRAKE_RELEASE`
  raises; an `else: release` branch would release the brake on an unknown value.

**No mode or teleop switching (by decision)**: handlers pass commands straight to LinuxCNC.
An opt-in `ensure_mode` was considered and not built: switching modes server-side means
waiting for the switch inside or between lock holds, and a motion command that silently
changes mode is a safety-relevant surprise for other clients and the operator. Instead
`api-reference.md` ("Modes and teleop: what to send first") documents the sequencing, all
measured on the 2.9 sim: home/unhome and joint jogs need teleop off, axis jogs need teleop
on, homing all joints turns teleop on by itself, a refused jog/home still gives `RCS_DONE`
from both SendCommand and WaitComplete (the refusal is only an operator error message), and
`trajectory.inpos` stays true during an axis jog (velocity shows motion). Two e2e tests pin
the last two facts.

**Deprecated `AutoCommand`**: the `AutoCommand` message and `AutoCommandType` enum carry
`option deprecated = true`. They are not in the `LinuxCNCCommand` oneof and never were;
program control goes through `ProgramCommand`. Keep them until 2.0 (removing a message is
a breaking change) and do not wire them in.

**Command Response Semantics**: `SendCommand` returns `RCS_DONE` as soon as the handler
has dispatched the command; that means "dispatched", not "finished". A stop is answered the
same way, once its own call has returned (see "Stops first"). `CommandResponse.serial`
is `request.serial` or, when that is 0, the servicer's own counter (`_next_serial`). It is
never LinuxCNC's serial and must not be compared with `echo_serial_number`. Changing either
of these is a breaking change. The counter wraps to 1 after `MAX_RESPONSE_SERIAL`
(2147483647, the field is an int32). `HalServiceServicer._next_serial` does the same with its
own `MAX_RESPONSE_SERIAL` (defined in `hal_service.py`, because importing
`linuxcnc_service` needs the `linuxcnc` module) and its own small lock.

**Command Identification (`linuxcnc_serial`)**: `CommandResponse.linuxcnc_serial`
(`optional int32`, field 4) carries LinuxCNC's real serial for the command, the value
`_record_dispatch` returns. It is set only on a successful dispatch; rejected commands leave
it unset (check with `HasField`). The server requires `command.serial` (see "LinuxCNC
version"). It identifies the command LinuxCNC was given; it does not prove the task received
it. `command.serial` is read after the handler returns. LinuxCNC's send normally blocks until
the task echoes the serial, but if the task does not answer it gives up after about 5 seconds
without raising, and the serial is still returned. One status read made after the send
returned says which of the two happened (`CommandResponse.acknowledged`, see "Command helper
process"; it is made after the turn has been given back, for a stop too);
completion is confirmed with WaitComplete or the status. Multi-message handlers (coolant,
set_limit, override_config, program_options, and program open, which the binding sends as a
close followed by the open) report the serial of the last message LinuxCNC took.
Measured on the 2.9.3/2.9.4 sims (documented in `api-reference.md`, "What LinuxCNC's serial
tells you"): the serial advances by 1 for most commands, 2 for coolant, set_limit,
program_options and program open, 4 for override_config; an echo that reached the serial
means the task read the command, not that its effect is visible yet; with two clients
writing within 1-2 ms a soft-limit refusal (a motion-planner error) can be attributed to the
neighbouring command's serial, so a targeted WaitComplete can answer `RCS_ERROR` for a good
command or `RCS_DONE` for the refused one, while interpreter errors were never misattributed
(0 of 220).

`CommandResponse.connection_id` (field 7) is set with `linuxcnc_serial` when the status
can judge the serial (see "GetServerInfo", Identity, in `status-and-config.md`).

**A command LinuxCNC did not take**: when the write to the command channel fails,
`emcSendCommand` returns before it updates the channel's serial, and the Python wrappers
(`mdi`, `state`, ...) ignore its return value and come back normally. `command.serial` is
then still the previous command's. `_linuxcnc_took_a_message` decides whether LinuxCNC took
anything; if the handler returned normally and it took nothing, `SendCommand` answers
`RCS_ERROR` (`COMMAND_NOT_ACCEPTED_MESSAGE`) with `not_sent` true, sets no
`linuxcnc_serial`, records no dispatch and adds nothing to `_issued_linuxcnc_serials`. Keep
this check after the handler and before `_record_dispatch`.
- **Messages taken are counted, not compared with a baseline.** Through the helper,
  `HelperCommandChannel.messages_taken` is reset by `begin_command()` and goes up by one
  whenever a reply's serial moved compared with what *that helper process* reported before.
  "Nothing taken" is `messages_taken == 0`, "part-sent" is `> 0` (the partial-dispatch
  decision uses the same function). Comparing the channel's serial before and after was
  wrong: a helper started during the command (between its messages, or one replacing a
  helper that died) attached to a restarted LinuxCNC counts from the start again, and its
  serial can equal the old value. Measured with an embedding server that lived across a
  LinuxCNC restart: the new LinuxCNC carried the command out and the server answered "not
  accepted" with `not_sent` true. Resetting a baseline from the helper's ready message is not
  enough, because a helper can be started inside a call after the "before" value was read.
  In-process (`--in-process-commands`) there is one command object for the whole connection,
  so before and after are still compared there.
- The 5 second give-up above is a different case: the write succeeded, so the serial changed,
  and the command counts as dispatched.
- First command after connecting: `_connect` makes a new `linuxcnc.command()`, whose `serial`
  starts at 0 (the object is zero-filled and `Command_init` does not set it). LinuxCNC's
  serials come from the command buffer's write counter (`cms->write`), which is past 0 after the first write of a LinuxCNC session, so a failed first
  write is refused and a successful one is not. In-process a false refusal needs a new serial
  equal to the previous one, which within one LinuxCNC session needs the 32-bit counter to
  wrap exactly onto it. Through the helper there is no such case any more (see the counting
  rule above); before the counting it took no more than a LinuxCNC restart.
- What is detected is only "no message was taken at all". For the multi-message handlers
  (coolant, set_limit, override_config, program_options) and for `program_open` (the binding
  sends `EMC_TASK_PLAN_CLOSE`, then `EMC_TASK_PLAN_OPEN`), one message silently dropped while
  another is taken is answered `RCS_DONE`, with the serial of the last message taken.
  `messages_taken` would tell them apart (it would be below the number of messages sent);
  not used for that.

**Latest Dispatch Tracking**: after a handler succeeds, in the same hold of the turn and
under the dispatch lock, `SendCommand` (for a stop too) calls `_record_dispatch`, which stores a `DispatchRecord` in
`_latest_dispatch_record`. Only the latest dispatch is kept; there is no per-serial map.
- The record holds LinuxCNC's real serial, read from `linuxcnc.command().serial` (a
  read-only member; checked at connect, see "LinuxCNC version"). There is no other kind of
  record.
- A dispatch that failed before sending anything does not replace the record. A handler that
  fails *after* sending a message (the multi-message handlers: coolant, set_limit,
  override_config, program_options, program open) does: `SendCommand` asks
  `_linuxcnc_took_a_message` (through the helper `messages_taken > 0`, in-process
  `command.serial` before and after) and records the message that went out, because LinuxCNC
  is now working on it.

**LinuxCNC version**: the server needs LinuxCNC 2.9 or newer.
- What refuses 2.8: the HAL service. `HalServiceServicer()` raises `RuntimeError(
  HAL_NOT_SUPPORTED_MESSAGE)` at construction when the `hal` module lacks `get_info_pins`,
  `get_info_signals` or `get_info_params` (2.8's has none of them), and `create_server` always
  builds it, so the server does not start on 2.8. 1.0 needed them too (its constructor raised
  "Failed to access HAL: module 'hal' has no attribute 'get_info_pins'").
- `command.serial` is required as well, and checked where a command channel is made: a helper
  whose ready message has no int `serial` is ended and raises `LinuxCNCNotSupported`
  (`LINUXCNC_NOT_SUPPORTED_MESSAGE`), and `_connect` raises the same, before this process polls
  anything, for an in-process `linuxcnc.command()` without one. With `require_linuxcnc` it is
  raised at construction; otherwise `_connect_at_construction` and the waiting thread report it
  through `_report_unrecoverable` (`serve()` then exits 1) and the servicer stays disconnected.
  This is not what identifies 2.8: 2.8's bindings have `command.serial` (`Command_members` in
  its `emcmodule.cc`). It guards against a module without a usable serial, which every
  command-tracking rule here depends on.
- The status mapper still reads a few attributes with `getattr` defaults (see "Status
  mapper"); that is tolerance, not support.
