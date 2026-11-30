---
title: "End-to-End Testing"
weight: 60
---

The e2e test suite (`tests/test_e2e.py`) runs against a real LinuxCNC simulator
instance, validating that the gRPC server works correctly with actual LinuxCNC
state, commands, HAL data, and file management.

## What E2E Tests Cover

The suite has about 70 tests organized into these areas:

- **Status** — version, joints, INI filename, positions, task state
- **State transitions** — estop/recovery, on/off, mode changes
- **Commands** — homing, MDI G-code, feedrate/spindle overrides
- **WaitComplete** — blocking until commands finish, timeout behavior, waiting on one command by its `linuxcnc_serial`
- **G-code execution** — upload/open/run, pause/resume, abort, single-step
- **Jogging** — incremental and continuous jog with stop, what `inpos` and velocity show during a jog, a joint jog refused in teleop
- **Errors** — fan-out of one message to two streams, `status.errors`, replay of buffered messages, a real MDI rejection
- **Errors on a machine without a GUI** — 30 refused MDI lines (`M999`) with no `StreamErrors` client, each of which must complete well within the 5 seconds LinuxCNC stalls for when nobody reads its full error queue, and must show up in `status.errors`. It needs the server in its default mode on a configuration without a listed GUI (CI's `DISPLAY = headless`), and is skipped when `GetServerInfo` reports any error-channel mode but `always`
- **Machine configuration** — `GetMachineConfig` against the simulator's INI file and status
- **Server information** — `GetServerInfo` reports the package version, the connection and LinuxCNC's version
- **Coolant** — mist and flood on/off
- **Rapid rate & max velocity** — override scales
- **Override config** — feed/spindle override enable/disable
- **Program options** — optional stop, block delete
- **Negative paths** — empty MDI, wrong mode, invalid axis, path traversal, duplicate upload
- **Streaming** — StreamStatus, StreamErrors
- **HAL** — GetSystemStatus, QueryPins/Signals/Components/Params, GetValue, StreamStatus, SendCommand, WatchValues
- **File management** — upload/list/delete cycle, reading a file back whole and in chunks, resolving the loaded program
- **A task that does not respond** — the test freezes LinuxCNC's task process (`milltask`) with `SIGSTOP` for about 5 seconds and always continues it afterwards. It checks that a command sent meanwhile returns with `acknowledged` false after about 5 seconds, that `GetServerInfo`, `GetStatus` and the health check, made at the same time while the command waits, all answer before it returns (each has a 3-second deadline), and that the command takes effect once the task runs again. It signals only the process named by `E2E_LINUXCNC_TASK_PID` and `E2E_LINUXCNC_TASK_START_TIME`, which whoever started the simulator sets (CI does), only through a pidfd, and only with an `E2E_GRPC_TARGET` that is exactly one loopback endpoint (`localhost`, `127.x.x.x` or `[::1]`, with a port); that process must also be the only `milltask` on the host, be called `milltask` and run the INI file the server reports, and the tests must run as the same user as LinuxCNC. Otherwise it is skipped (see [Freezing the task](#freezing-the-task)). Against a server started with `--in-process-commands` it fails, as it should
- **Stops first** — with the task frozen (at a moment it holds none of LinuxCNC's buffers), an E-stop is sent behind a blocked mode command, with a feed override sent behind that command. The E-stop is written next (its serial is the mode command's plus one); the feed override is refused with `not_sent` (overtaken or held by the stop) and never reaches LinuxCNC; the E-stop's RPC answers after LinuxCNC's waits (more than 5 s) with `acknowledged` false; while the task stays frozen `GetServerInfo` counts the stop as not taken and a command is refused. After the task runs again the server is read until the count is 0, the blocked command has taken effect before the E-stop, and a command is accepted. The order inside the server is read from its answers, not inferred from the pauses between the sends: a round in which the E-stop arrived before the mode command had its turn (the mode command is then refused as overtaken) is run again, up to three rounds. Every round continues the task on every way out, reads the server until the E-stop has been taken, then puts the machine back on and fails if that fails. A second test has one client stream feed overrides while another sends 30 jog start and jog stop pairs: every command is either sent or refused with `not_sent`, every accepted command is taken (the final echo reaches the highest accepted serial), most jogs are seen moving, the axis stops after every jog stop and after the final one, and an error in the streaming client fails the test. The first freezes the task the same way as the test above, under the same conditions, and is skipped otherwise.
- **WebSocket bridge** — GetStatus over WebSocket against GetStatus over gRPC, StreamStatus and its cancel, a HAL call, error statuses passing through (`NOT_FOUND`, `INVALID_ARGUMENT`), and an E-stop answered promptly while a StreamStatus and a long WaitComplete run on the same WebSocket connection. Before that E-stop, a short probe wait on the same dwell, sent after the long wait on the same connection, must time out (`RCS_EXEC`), which shows the long wait was forwarded while the dwell still ran; afterwards the long wait must answer after the E-stop, with a command status rather than its timeout. The server's handler for the long wait starting is not observed directly

These tests catch issues that mock-based tests cannot:

- Real state machine transitions (estop, on/off, mode changes)
- Actual command execution (homing, MDI G-code, overrides)
- Real HAL pin/signal/component data from the motion controller
- File upload/list/delete against a real filesystem
- Streaming RPCs with live-updating data
- Thread safety under real concurrent access patterns

## CI Workflow

The e2e tests run in `.github/workflows/e2e.yml` on every PR and push to main.

The workflow:
1. Builds LinuxCNC from source in RIP (run-in-place) mode on Ubuntu 24.04
2. Launches Xvfb (virtual framebuffer) for any X11 needs
3. Creates a `headless` display script (a no-op process that sleeps forever) —
   the `linuxcnc` launcher waits for the DISPLAY program to exit and shuts
   everything down when it does, so a persistent headless script keeps components alive
4. Patches `sim/axis/axis.ini` to use `DISPLAY = headless` instead of `axis`
5. Starts LinuxCNC with the patched simulator config
6. Waits for LinuxCNC readiness via `scripts/wait-for-linuxcnc.py`, then
   records the pid of its `milltask` in `E2E_LINUXCNC_TASK_PID` and that
   process's start time in `E2E_LINUXCNC_TASK_START_TIME`
7. Starts the real gRPC server connected to the simulator, with the
   [WebSocket bridge](websocket.md) on port 8080 (`--websocket-port`), and
   waits until both ports accept connections
8. Runs `pytest tests/test_e2e.py -m e2e`

The tests reach the server at these addresses, which can be changed with
environment variables:

| Variable | Default | Used for |
|----------|---------|----------|
| `E2E_GRPC_TARGET` | `localhost:50051` | Every test (gRPC) |
| `E2E_WEBSOCKET_URL` | `ws://localhost:8080` | `TestE2EWebSocketBridge` |
| `E2E_LINUXCNC_TASK_PID` | unset (the tests that freeze the task skip) | `TestE2EUnresponsiveTask`, `TestE2EStatusBufferHeldByStoppedTask` and the frozen-task test of `TestE2EStopsFirst` |
| `E2E_LINUXCNC_TASK_START_TIME` | unset (the tests that freeze the task skip) | The same three tests |

A local run without the two `E2E_LINUXCNC_TASK_*` variables skips all three
tests that freeze the task (see [Freezing the task](#freezing-the-task)).

**Set `E2E_GRPC_TARGET` and `E2E_WEBSOCKET_URL` together, to the gRPC port
and the WebSocket bridge of one server, or leave both unset.** The WebSocket
tests set the machine up and recover it over gRPC and command it (a dwell, an
E-stop) over WebSocket, so the two must reach one machine. Two checks make
sure of that:

- **At the start of the session**, if any WebSocket test is selected and only
  one of the two variables is set, the whole run fails, every test with the
  same message, before anything has been changed (the other default would
  point at whatever runs on localhost).
- **For each WebSocket test, on the connection the test then uses**, before
  the machine is set up: `StreamErrors` is opened over that WebSocket
  connection, an operator message with random text is sent over gRPC, and it
  must arrive on the stream within 10 seconds. LinuxCNC has one error
  channel, so only a server attached to the same LinuxCNC can deliver it. A
  shared NC files directory or the same version prove nothing of the kind.
  The check needs the server's error channel on (`auto`, the default and
  what CI uses, `on-demand` or `always`): with `--error-channel off` the
  WebSocket tests fail and say why.
- LinuxCNC gives each error message to one reader only. **On a simulator
  with a GUI that reads the error queue (AXIS, for example) the GUI can take
  the message first, and the check then fails** although both addresses
  reach the same machine. CI's simulator is headless (`DISPLAY = headless`),
  so the server is the only reader there. Locally, run the WebSocket tests
  against a headless configuration, or leave them out
  (`-k "not WebSocket"`).

Runs without WebSocket tests (`-k "not WebSocket"`) make neither check and
need neither the bridge nor `E2E_WEBSOCKET_URL`.

Without a reachable gRPC server every test skips ("gRPC server not
available"). With the gRPC server up but no bridge at `E2E_WEBSOCKET_URL`,
or without the `websockets` package, the WebSocket tests **fail** rather
than skip, so CI cannot pass with the bridge missing. Start the server with
`--websocket-port 8080`, or deselect them with `-k "not WebSocket"`.

### Freezing the task

`TestE2EUnresponsiveTask`, `TestE2EStatusBufferHeldByStoppedTask` and the
frozen-task test of `TestE2EStopsFirst` send `SIGSTOP` to LinuxCNC's task
process. Nothing
the server reports ties it to a process: a process name and an INI path are
the same on another machine or in another container, and a `localhost`
target can be an SSH tunnel to another machine. So the test does not look for
the process by itself. It signals only the process given by
`E2E_LINUXCNC_TASK_PID` and `E2E_LINUXCNC_TASK_START_TIME` (field 22 of
`/proc/<pid>/stat`), set by whoever started the simulator for this run and
nobody else, and only when `E2E_GRPC_TARGET` is exactly one loopback endpoint:
`localhost`, `127.x.x.x` or `[::1]` with a port, optionally behind `dns:///`,
`ipv4:` or `ipv6:` (names are not looked up, and an address list does not
count). It opens a pidfd for the process and, through it, checks that the
start time is still the one given (so a process that has since taken over the
pid is not signalled), that it is the only `milltask` on the host, still
called `milltask`, and runs the INI file the server reports. It skips if any
of that fails, and also where a pidfd cannot be opened (Linux before 5.3), since
a plain `kill` could reach a process that reused the pid. CI sets both
variables after starting the simulator and fails the job if one of these tests skips.
Locally, set them only for a simulator you started yourself:

```bash
export E2E_LINUXCNC_TASK_PID=$(pgrep -x milltask)
export E2E_LINUXCNC_TASK_START_TIME=$(sed 's/.*) //' /proc/$E2E_LINUXCNC_TASK_PID/stat | awk '{print $20}')
```

## Running Locally

Prerequisites: LinuxCNC simulator installed (`linuxcnc-uspace` package on Debian/Ubuntu).

```bash
# 1. Start LinuxCNC with a sim config
linuxcnc /usr/share/linuxcnc/configs/sim/axis/axis.ini &

# 2. Wait for it to initialize
python3 scripts/wait-for-linuxcnc.py

# 3. Start the gRPC server, with the WebSocket bridge (needs the websocket
#    extra, which `make setup` installs as part of dev)
uv run python -m linuxcnc_grpc.server --nc-files /tmp/e2e-nc-files \
  --websocket-port 8080 &

# 4. Run e2e tests (with the two E2E_LINUXCNC_TASK_* variables of
#    "Freezing the task" exported, or the three tests that freeze the task
#    skip; with AXIS reading the error queue, the WebSocket tests' identity
#    check can fail, see above)
uv run pytest tests/test_e2e.py -v -m e2e
```

Note: On a non-LinuxCNC machine, you need a virtual display:
```bash
Xvfb :99 -screen 0 1024x768x24 &
export DISPLAY=:99
```

The server can be started before LinuxCNC (it waits), and
`scripts/wait-for-linuxcnc.py` can be started before LinuxCNC too. Its
`--timeout` covers the whole run, including the first check that the
`linuxcnc` module can be imported.

### In Docker (macOS, Windows, or any machine without LinuxCNC)

Debian 13 packages the LinuxCNC simulator (`linuxcnc-uspace`, 2.9.4, also for
arm64), so the suite can run in a container. From the repository root:

```dockerfile
# Dockerfile.sim
FROM debian:trixie
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    linuxcnc-uspace python3 python3-venv python3-pip xvfb netcat-openbsd procps sudo \
    && rm -rf /var/lib/apt/lists/*
RUN useradd -m cnc && echo 'cnc ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/cnc
USER cnc
RUN python3 -m venv --system-site-packages /home/cnc/venv \
    && /home/cnc/venv/bin/pip install grpcio grpcio-health-checking protobuf pytest websockets
```

```bash
docker build -t linuxcnc-sim -f Dockerfile.sim .
docker run -d --init --name linuxcnc-sim \
  --cap-add IPC_OWNER --cap-add SYS_NICE --cap-add IPC_LOCK \
  -v "$PWD":/repo:ro linuxcnc-sim sleep infinity
```

Then, inside the container (`docker exec -it linuxcnc-sim bash`), follow the
same steps as the CI workflow: copy the `sim/axis` sample configuration from
`/usr/share/doc/linuxcnc/examples/sample-configs/sim/axis`, create the
`headless` display script, set `DISPLAY = headless` in the copied `axis.ini`,
start `Xvfb`, start `linuxcnc`, and run the server and the tests with
`PYTHONPATH=/repo/src:/repo/packages/python` and the venv's Python.

Three things the container needs:

- `--cap-add IPC_OWNER`: LinuxCNC's realtime helper (`rtapi_app`) runs as
  root and must open shared memory created by the `cnc` user. Docker drops
  that capability by default, and LinuxCNC then fails with
  `rtapi_shmem_new failed due to shmget(...): Permission denied`.
- `--init`: so that stopped LinuxCNC processes are reaped. Without it they
  stay as zombies, and anything that checks whether LinuxCNC is still running
  by looking for its processes is fooled.
- A normal user rather than root, as on a real machine.

## Adding New E2E Tests

1. Add tests to `tests/test_e2e.py`
2. Decorate with `@pytest.mark.e2e`
3. Use the `linuxcnc_stub` or `hal_stub` fixtures for gRPC access
4. Use `wait_for_condition()` instead of fixed `time.sleep()` to avoid flakiness
5. Use `ensure_machine_on()` or the `machine_on` fixture to reset state between tests
6. Use `home_all(stub)` to home joints before tests that require motion
7. Use `wait_complete(stub)` instead of polling when waiting for a command to finish
8. Use `upload_test_file()` / `delete_test_file()` for file management in tests
9. Always restore state (overrides, modes) at the end of tests to avoid affecting later tests

## Mock Tests vs E2E Tests

| Aspect | Mock tests (`test_integration.py`) | E2E tests (`test_e2e.py`) |
|--------|-----------------------------------|--------------------------|
| Server | `tests/mock_server.py` | Real `linuxcnc_grpc.server` |
| LinuxCNC | Not needed | Real simulator instance |
| Speed | Fast (~seconds) | Slower (~minutes) |
| Determinism | Fully deterministic | Timing-dependent |
| Coverage | API shape, serialization | Real behavior, state machines |
