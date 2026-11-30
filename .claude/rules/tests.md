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

**Stop-list vectors** (`tests/fixtures/stop_command_vectors.json`): encoded `LinuxCNCCommand`
requests (hex) with the answer of `only_stops_things` on `LinuxCNCCommand.FromString` of them
(bytes that do not decode: not a stop). A case with `command` (its proto3 JSON) is a typed
request, and its `hex` is linuxcnc_pb2's encoding; a case without it is hand-built bytes (two
oneof members, merged occurrences, unknown fields, bad bytes). Both lists run them:
`tests/test_stop_command_vectors.py` (also checks the JSON against linuxcnc_pb2, and the field
numbers and wire types `stop-commands.ts` hard-codes against the descriptors) and
`packages/node/src/__tests__/websocket-send-and-decode.test.ts` (`encodedCommandOnlyStopsThings`
on every case, and `LinuxCNCCommand.fromJSON(command)` encoding to the same hex). A new case
goes into the JSON only, with the answer `only_stops_things` gives; the Python test fails if
the recorded answer or hex is wrong. The answers were recorded with protobuf's upb
implementation. `only_stops_things` is always the server's answer. Where the browser client
is documented to answer otherwise, the case also has `browser_client_answers` and
`divergence` (why); the TypeScript test expects `browser_client_answers ?? only_stops_things`.
Both suites assert the safety direction: a divergence may only be server false / browser true,
and no case is a stop for the server and not for the browser client, so a change that makes
the browser miss a stop cannot be recorded as a known divergence.

**Per-test timeout** (pytest-timeout, `dev` extra; `timeout = 120` and
`timeout_method = "signal"` in `pyproject.toml`). A test that hangs fails with "Timeout
(>120.0s) from pytest-timeout" and the stacks of all threads, and the session goes on to the
next test, its teardown, the summary and the JUnit file (the e2e job reads one).
- **`signal`, never `thread`.** Measured on macOS with a main thread blocked in
  `Event.wait()`, `SimpleQueue.get()` and `Thread.join()` without timeouts: `signal` failed each
  test and ran the rest; `thread` prints the stacks and ends the process with `os._exit` at the
  first hang: no summary, no later tests, no teardown, no JUnit file. `signal` uses `SIGALRM`
  (`setitimer`); nothing in `tests/` may use `SIGALRM`, `signal.alarm` or `setitimer`. It cannot
  interrupt a C call that never returns to the interpreter; CI's job limit covers that
  (`release-and-ci.md`). It is off under a debugger (`--pdb`).
- 120 s is well above the slowest healthy test on a loaded runner (several 10 s
  `STEP_TIMEOUT_SECONDS` waits in a row) and well below "the job hangs". **A test that may
  legitimately take longer carries its own `@pytest.mark.timeout(...)`** with a comment saying
  why: the health storm (`STORM_HARD_TIMEOUT + 30`; its child's own hard timeout stays the
  mechanism that names the failure), `tests/test_e2e.py` (`pytestmark` 300 s for the module, 600
  s for the two tests that freeze the task once (the status-buffer hunt and the frozen-task
  test), 900 s for `FROZEN_STOP_ROUNDS` frozen rounds). Do not switch it
  off (`timeout(0)`): an e2e hang costs the job's 30 minutes.
- Do not give a helper such as `get_status_through` a default timeout instead: a timeout changes
  what the client does. A call meant to return goes through `outcome_within(STEP_TIMEOUT_SECONDS,
  ...)`; a call the test interrupts stays on the main thread without one.
- **A test that sends itself SIGINT** (`interrupt_the_main_thread` in
  `test_websocket_client.py`) takes the `main_thread_interrupts` fixture and makes the call
  inside `main_thread_interrupts.expected()`. Its handler raises `KeyboardInterrupt` only there;
  a SIGINT anywhere else is counted and fails the test at teardown. Without it, an interrupt
  that lands outside `pytest.raises(KeyboardInterrupt)` reaches pytest, which takes it for the
  user's Ctrl+C and ends the whole session.
- **Interrupt injection** (`keyboard_interrupts_at` in `test_websocket_client.py`) uses
  `sys.monitoring` (Python 3.12+, a free tool id: not the debugger's, nor coverage.py's),
  not `sys.settrace`: a trace function that raises is removed for its thread, so a second
  injection never fires (the earlier sweep of a second interrupt fired only the first).
  Below 3.12 it falls back to a line tracer for one point, and tests that inject two are
  skipped (`needs_monitoring`). Every helper that uses it asserts exactly the points
  expected fired; a sweep names the branches that do not run. A multi-line `if (` is
  injected at its condition's line, the first with code. Keep every `sys.monitoring`
  reference inside functions (collection runs on 3.10).
- Without the plugin (an environment without the `dev` extra) pytest warns about the unknown
  option and mark and no timeout applies; every CI job that runs pytest installs `dev`.
