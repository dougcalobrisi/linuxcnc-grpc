---
paths:
  - "tests/**"
  - "client_test.go"
  - "packages/rust/tests/**"
  - "packages/node/src/__tests__/**"
---

**Tests and servicer threads**: every `LinuxCNCServiceServicer` whose error-channel mode is
not `off` starts the `linuxcnc-error-reader` thread in its constructor. The
`linuxcnc-instance-watch` thread is started only by `create_server` (or a test calling
`start_watching_linuxcnc_instance`), and `close()` joins it. Tests must stop it
(`service.close()`), or the thread-counting tests in `tests/test_connection.py` fail when
they run later in the same session. The fixtures in `test_machine_config.py`,
`test_file_read_resolve.py`, `test_error_broker.py` and `test_connection.py` close what they
build; `test_linuxcnc_service.py`, which constructs servicers inline, has an autouse fixture
that records every `ErrorBroker.start` and stops those brokers after the test. A test that
patches `threading.Thread.start` to silence the gone reporter must use
`without_the_gone_reporter` (test_command_helper.py), which silences only that thread.

**Tests for a stopped task holding a buffer** (`tests/test_status_stall.py`): `LinuxCNCModel`
models the measured binding behaviour (a read with the semaphore held sleeps the fake timeout,
returns with the old data and leaves the object invalid; a new object holds zeros until a read
succeeds; the error channel returns the -1 tuple), so every rule has a test: the timed-out read
not served, two polls before trust, zeros never served, no reconnect and nothing reset, waits
keeping their command, the stream skipping, the rate limit and the semaphore gate, the gone
detection untouched, the fake error dropped, the NML file's `P xemc default`/`P default default` fallback lines and
the private NML file the child processes use. The
service module's timings are patched small there (`FAKE_*`); `test_the_documented_values`
pins the real ones. The e2e side is described under "A task stopped while it holds a
buffer".

**Mock server ports**: `tests/mock_server.py` binds with `grpc.so_reuseport` 0 and prints the
port it bound (`READY:<port>`); `test_integration.py`'s `MockServerFixture` asks for port 0
and reads it. With fixed ports and gRPC's default `SO_REUSEPORT`, two test runs at once
shared a port silently, and a test reached the other run's mock while it was stopping
(measured: `CANCELLED` in 1 of 10 parallel full runs,
`test_a_refused_name_is_refused_before_the_connection_is_looked_at`). The Go
(`client_test.go`), Node (`client.test.ts`) and Rust (`integration_test.rs`) client tests
start the mock with `--port 0` too and dial the port from its `READY:<port>` line; a mock
that ends without that line is a failure in each (Rust used to treat it as success and dial
a fixed port). The mock mirrors the server's stop rules for indexes (a stop is checked
against LinuxCNC's fixed arrays, `LINUXCNC_JOINT_SLOT_COUNT`/`LINUXCNC_SPINDLE_SLOT_COUNT`) and
refuses a stop with a bad index like any refused command: `RCS_ERROR` with its
`command_rejection_message` text, `not_sent` true.

The mock also remembers only the last `MOCK_ISSUED_SERIALS_REMEMBERED` (4096) serials
`SendCommand` issued, in a `deque` with that `maxlen`, like the real server's
`ISSUED_SERIALS_REMEMBERED` (mirrored, since `linuxcnc_service.py` imports `linuxcnc`; keep the
two equal). `MockServerFixture` sends the mock's stderr to a temporary file, not a pipe: the
mock logs every RPC, and an unread pipe filled after about 64 KiB and blocked the mock in the
middle of an RPC (measured: the 4097-command test in `test_integration.py` hung).

**E2E simulator guard** (`tests/test_e2e.py`, "Simulator guard"): the suite talks to whatever
answers on `localhost:50051`. Every test not marked `@reads_only` (a plain decorator setting
`e2e_reads_only` on the test or class, not a pytest marker) changes the machine and runs only
with `LINUXCNC_GRPC_E2E_SIM=1`; without it the `machine_on` fixture skips it, before any
command. With it, the session fixture `simulator_guard_skip_reason` reads
`status.task.ini_filename` (no command) and stops the whole run (`pytest.exit`) unless the path
has a `sim` directory right below `configs` or `sample-configs`. The per-test `machine_on`
fixture checks again on one fresh status read (`simulator_guard_check`) before it changes
anything, so a server replaced on the same port during the run is not trusted from the
session's first answer (checked against a stub that answered a sim INI and then a non-sim
one: the second read stopped the run, no command sent). `task_of_this_linuxcnc`
checks the same again before any process is frozen. The guard is a check against mistakes
based on the INI path, not proof of a simulator: never point the e2e suite at a machine
with hardware. CI's e2e job sets the variable and copies
the sim config to `/tmp/linuxcnc-sim/configs/sim/axis/`; its "really ran" step must not
tolerate the guard's skip reason. `test_get_status_task_state_is_on` and
`test_stream_status_yields_updates` assert `STATE_ON`, so they are not read-only. Tests that
start motion do it inside a `try` whose `finally` calls `stop_axis_jog_quietly` or
`abort_quietly` (bounded by `CLEANUP_RPC_TIMEOUT`, logging instead of raising). The cleanup
is skipped only after a fresh status showed the motion stopped, never because a stop or
abort was sent: `test_wait_complete_timeout` sets `stop_verified` only after
`wait_for_motion_stopped` (interpreter idle, in position, velocity below
`MOTION_STOPPED_VELOCITY`) and clears it again before the return-to-origin move, so a failed
normal abort and a failed return move both end in the cleanup abort. `test_jog_increment`
sends no stop once the increment is seen complete (X within `JOG_INCREMENT_TOLERANCE` of
its target and the axis velocity near zero): a stop during the increment would cut it
short. `test_jog_continuous_and_stop` waits, bounded, for the axis velocity to drop after
its stop. Motion RPCs in these tests have a deadline (`MOTION_RPC_TIMEOUT`).
Every unary RPC in `test_e2e.py` has a deadline: the channels come from `e2e_channel()`, whose `DefaultDeadlineInterceptor` gives a call without one `DEFAULT_UNARY_RPC_TIMEOUT`, or for `WaitComplete` its requested timeout plus `MOTION_RPC_TIMEOUT`. The simulator check refuses an INI path with a `..` component.

`test_program_step` sends steps one at a time, each asserted `RCS_DONE`, until X reaches the
first line's target (`STEP_FIRST_TARGET_X`, within `STEP_POSITION_TOLERANCE`) from a start at
least 1 unit away, at most `STEP_MAX_STEPS_TO_FIRST_TARGET` steps: measured on the 2.9.3
simulator, from idle the first step only starts the program (paused), the second reads line 1
and the third moves X. It then checks for `STEP_HOLD_SECONDS` that X stays there: refused or
ignored steps and a step that runs on into the second line both fail. The frozen-task E-stop
test waits, after the E-stop's echo, until the task's `state` is no longer `RCS_EXEC` before it
checks `task_state`: the task echoes a command when it takes it, and a status with the E-stop's
echo was measured still executing it (`task_state` `STATE_ESTOP_RESET`). `WatchValues` reads each name's
first value without sending a batch and sends no headers before the first batch, so a client
cannot see when that read happened; `test_watch_values_receives_updates` therefore watches
`iocontrol.0.coolant-flood` next to `motion.in-position` and toggles flood (up to
`WATCH_MAX_TOGGLES`, `WATCH_TOGGLE_WAIT_SECONDS` apart) until a batch shows it, and only
then starts the move. Before this, a move that ended before the first read gave no batch and
the test timed out. Its cleanup turns flood off.

**Tests and helper processes**: an autouse fixture in `tests/conftest.py` (`helper_stand_in`)
puts `tests/helper_stand_in/` first on `PYTHONPATH` for every test, so any helper a test starts
imports the stand-in `linuxcnc` module, never a real one. The stand-in is steered through
files in a temporary directory (`behaviour.json`: `block`, `write_fails`,
`raise_linuxcnc_error`, `raise_value_error`, `print_to_stdout`, `no_serial`) and logs every
call, and the `nmlfile` every `stat` and `command` was created with (`nml_files.log`, so tests
can see that the helper and the probe use the private NML file); `block` waits on a FIFO, which is how tests order threads and processes without sleeps.
`make_channel`/`make_service` in `test_command_helper.py` close what they start. Requests are
JSON, so the `service_module` fixture there gives every `linuxcnc` constant a handler passes
on a real int (the shared mock module has MagicMocks for most of them).
