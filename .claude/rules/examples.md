---
paths:
  - "examples/**"
  - "docs/content/guides/examples.md"
---

**`examples/`** - Client examples in all supported languages:

Each language directory contains equivalent implementations:
- `get_status` - Basic status polling
- `stream_status` - Real-time status streaming
- `jog_axis` - Continuous and incremental jogging
- `mdi_command` - MDI G-code execution with interactive mode
- `hal_query` - HAL pin/signal/parameter querying
- `upload_file` - Upload, list, and delete G-code files

The two motion examples (`jog_axis`, `mdi_command`) require a machine that is already on and
homed. They do not reset E-stop, power the machine on or home it, and they stop with a message
otherwise. Keep it that way: an example must not take a machine out of E-stop. `jog_axis`
sends its jog stop on every exit path (Ctrl+C, SIGTERM, an error). Every unary RPC in the
examples has a deadline; the streams run until interrupted.

More rules for the motion examples, the same in all four languages:
- **`jog_axis` checks readiness on a fresh status right before every jog start**
  (`ready_status_for_jog` / `readyStatusForJog`: on, homed, both axes present, not busy),
  not only at startup. The call sits outside the code that sends the stop, so a failed
  check sends nothing, and it only returns an error, never prints. A jog stop is never gated
  by it.
- **`mdi_command` does not take `RCS_DONE` from a targeted `WaitComplete` as completion.**
  The server answers it as soon as a later serial is echoed. `confirm_mdi_finished` /
  `confirmMDIFinished` then polls `GetStatus` until `machine_is_busy` is false,
  up to the deadline taken before the wait (plus at most one `GetStatus` deadline), and the
  example reports "Not confirmed" (non-zero exit) otherwise. Idle and in position show the
  command is no longer running, not that an overtaken command succeeded.
- **"Busy" is one helper, `machine_is_busy` / `machineIsBusy`, in both motion examples:**
  interpreter not idle, or `trajectory.inpos` false, or `trajectory.current_vel` not below
  `STOPPED_VELOCITY` (1e-6). Measured on the 2.9 sim: during an MDI move
  `task.interp_state` read `INTERP_IDLE` for the whole move in 7 of 71 six-second moves (no
  trigger found) and `task.exec_state` read `EXEC_DONE` mid-move; `trajectory.inpos` was false
  in every mid-move sample and true at the end. With a guard on the interpreter state alone,
  `mdi_command` sent a second command during a move and `jog_axis` sent a manual-mode change
  that stopped an MDI move part-way. A jog keeps `inpos` true, hence the velocity term. Do
  not reduce the rule to the interpreter state.
- **`jog_axis` checks `task_state` on every poll of its wait for motion to end**
  (`require_machine_on` / `requireMachineOn` in `wait_for_motion_to_end`). Measured on the 2.9
  sim: after an E-stop during a jog the axis stops at once but `trajectory.current_vel` stays
  at its last non-zero value until the machine is turned on again, so a wait on velocity
  alone ran into its 10 s timeout ("X was still moving"). The jog stop on the way out is
  still sent; LinuxCNC refuses it, which is harmless.
- **`jog_axis` does not take a dispatched jog stop as a stopped axis.** After a stop sent on
  a failure or an interrupt (start or hold failed, Ctrl+C, the incremental wait failed), and
  when the wait after the normal continuous stop fails (status read fails, Ctrl+C, still
  moving), `axis_is_confirmed_stopped` / `axisIsConfirmedStopped` reads fresh status for
  `STOP_CONFIRM_TIMEOUT` (2 s, plus at most one `GetStatus` deadline). Stopped means
  `STOP_CONFIRM_READINGS` (3) readings in a row with the machine on and velocity below
  `STOPPED_VELOCITY`, or the machine explicitly in `STATE_ESTOP`, `STATE_ESTOP_RESET` or
  `STATE_OFF` (velocity sticks after an E-stop, see below; `MACHINE_NOT_ON_STATES` /
  `machineIsExplicitlyNotOn` / `machine_is_explicitly_not_on`). A still reading counts only
  if it was made after LinuxCNC took the stop (`status_is_after_stop` / `statusIsAfterStop`):
  the stop's answer has `linuxcnc_serial` and a `connection_id`, the status has the same
  `connection_id`, and its `echo_serial_number` has reached that serial (compared as int32,
  wrapping). A task frozen before it takes the jog keeps returning its old idle reading
  while the jog and the stop wait, and that reading must not confirm anything. Without the
  serial or the connection id (a server older than 1.1) only the E-stop/off shortcut
  confirms. A failed read counts as
  not confirmed and is retried, and so does a reading with `TASK_STATE_UNSPECIFIED` (or any
  other state), no `task` or no `trajectory`: such a reading shows nothing and resets the
  count. Do not go back to "not `STATE_ON` means stopped": a status missing its task
  would then confirm a stop. It sleeps with a plain sleep, never the interruptible
  `pause`, which would fail at once after Ctrl+C. Confirmed: the earlier error and its exit
  code stand (130 stays 130). Not confirmed: "the outcome is unknown. The axis may still be
  moving: use the E-stop. Earlier error: ...", exit 1 (Go `stopNotConfirmedError`, Node
  `StopNotConfirmedError`, Python `ExampleError`, Rust a plain error, none of which is an
  interrupt). The check never gates the stop; panic paths and stop-failed paths are
  unchanged. Run against a stub gRPC server in all four languages (Ctrl+C with the axis
  stopping: 130; Ctrl+C with velocity stuck: 1; status reads failing after the stop: 1;
  a refused jog after the stop: the original error, 1; normal run: 0; after the stop the
  status has no task, so `TASK_STATE_UNSPECIFIED`: 1; no trajectory: 1; `STATE_ESTOP` with
  the velocity stuck: 130), not on the simulator.
- **Node's local timing uses `performance.now()`** (the `pause` hold, the mode-change
  confirmation deadline, the motion wait), so a wall-clock step cannot stretch the jog hold
  before its stop. gRPC deadlines stay `Date`-based (the API takes a `Date`), and
  `cmd.timestamp` is a wire timestamp. Python, Go and Rust already use monotonic clocks.
- **`upload_file` leaves the uploaded file on the machine by default** and prints how to
  delete it. `--cleanup` stays opt-in and prints a warning first: `DeleteFile` deletes by
  name, so a file another client put under the same name after the upload is the one
  deleted. Do not turn deletion on by default. With `--cleanup` the delete runs even when
  the listing failed, and when both fail all four languages report both errors.
- **`mdi_command`'s confirmation also requires `task_state == STATE_ON`** (`machine_is_on` /
  `machineIsOn`, checked on every poll before the busy test). Measured on the 2.9 sim in all
  four languages: an E-stop from a second client 1 unit into `G1 X-2 F60` ended the targeted
  wait with `RCS_DONE` within 10 ms, and the status read interpreter idle, in position,
  velocity 0 (`task_state` `STATE_ESTOP_RESET` for 30-50 ms, then `STATE_ESTOP`), so the
  example printed `Done.` and exited 0. It now reports "The machine is no longer on (state
  ...). The command was stopped and did not finish." and exits 1.
- **Known limit, documented and not worked around:** an abort from another client
  (`program.abort`) also ends the wait with `RCS_DONE` and leaves the machine on, idle and in
  position. Measured in Python on the sim: `Done.`, exit 0, with X at 0.95 of a move to
  -2.09, and nothing in `status.errors` (the server was not reading the error channel). The
  examples do not parse a target position out of the G-code; do not add that.
- Ctrl+C in `mdi_command` ends the program at once and sends no abort (an example must not
  decide to abort what a machine is doing). Python catches `KeyboardInterrupt`; Go and Rust
  install no handler and are ended by the signal; Node needs a `SIGINT` listener on the
  readline interface and on `process`, because readline in a terminal otherwise only closes
  itself and an awaited call keeps waiting.

What was run where: the fresh readiness check, the MDI confirmation and Ctrl+C were run on
the 2.9 simulator in all four languages. The busy rule and the machine-state check in the
wait were run on the simulator in Python and Go (E-stop during the incremental jog: exit
within 0.1 s; the examples started during long MDI moves: refused every time and nothing
sent, also in moves where the interpreter read idle; an overtaken MDI wait; SIGINT during
the continuous jog) and against a stub gRPC server in Node and Rust.

Measured on the 2.9 simulator: a continuous jog at velocity 1 moved 0.53 units in 0.5 s, so
**jog velocity is in machine units per second** (the examples once used 100 and 50, labelled
units per minute). The examples use 1.
