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
- **A task that does not respond** — the test freezes LinuxCNC's task process (`milltask`) with `SIGSTOP` for about 5 seconds and always continues it afterwards. It checks that a command sent meanwhile returns with `acknowledged` false after about 5 seconds, that `GetServerInfo`, `GetStatus` and the health check, made at the same time while the command waits, all answer before it returns (each has a 3-second deadline), and that the command takes effect once the task runs again. It needs the tests to run on the same host and as the same user as LinuxCNC (as in CI), and is skipped otherwise. Against a server started with `--in-process-commands` it fails, as it should
- **Stops first** — with the task frozen (at a moment it holds none of LinuxCNC's buffers), an E-stop is sent behind a blocked mode command, with a feed override sent behind that command. The E-stop is written next (its serial is the mode command's plus one); the feed override is refused with `not_sent` (overtaken or held by the stop) and never reaches LinuxCNC; the E-stop's RPC answers after LinuxCNC's waits (more than 5 s) with `acknowledged` false; while the task stays frozen `GetServerInfo` counts the stop as not taken and a command is refused. After the task runs again the server is read until the count is 0, the blocked command has taken effect before the E-stop, and a command is accepted. The order inside the server is read from its answers, not inferred from the pauses between the sends: a round in which the E-stop arrived before the mode command had its turn (the mode command is then refused as overtaken) is run again, up to three rounds. Every round continues the task on every way out, reads the server until the E-stop has been taken, then puts the machine back on and fails if that fails. A second test has one client stream feed overrides while another sends 30 jog start and jog stop pairs: every command is either sent or refused with `not_sent`, every accepted command is taken (the final echo reaches the highest accepted serial), most jogs are seen moving, the axis stops after every jog stop and after the final one, and an error in the streaming client fails the test. The first needs the same host and user as LinuxCNC, like the test above.

## Only against a simulator

The suite connects to whatever gRPC server answers on `localhost:50051`, and
most of its tests change the machine behind it: they take it out of E-stop,
power it on, home it, jog, run MDI commands and programs, upload and delete
files, and freeze LinuxCNC's task process. Two checks keep them off a real
machine:

- **Opt-in.** Those tests run only when the environment variable
  `LINUXCNC_GRPC_E2E_SIM=1` is set. Without it they are skipped ("changes the
  machine; set LINUXCNC_GRPC_E2E_SIM=1 ..."), and only the read-only tests run:
  status fields, server information, machine configuration, the HAL queries
  and streams, and a refused path. These do not power the machine on first.
- **A simulator configuration.** With the variable set, the suite first reads
  the INI file the server's LinuxCNC runs (`status.task.ini_filename`; nothing
  is sent before this). Its path must have a `sim` directory right below
  `configs` or `sample-configs`, as in LinuxCNC's own layout:
  `~/linuxcnc/configs/sim/axis/axis.ini` in a source tree,
  `/usr/share/doc/linuxcnc/examples/sample-configs/sim/axis/axis.ini` from the
  Debian package. If it does not, the whole run stops with an error and sends
  no command. Keep a copied simulator configuration under such a path (CI
  copies it to `/tmp/linuxcnc-sim/configs/sim/axis/`). The path is read
  again, on a fresh status, before every test that changes the machine, so
  a different server started on the same port during the run is checked
  before it is sent anything.

The guard is a check against mistakes, based on the INI file's path. It is
not proof that the machine is a simulator: a real machine's configuration
kept under a `configs/sim/` directory would pass it. Never point the e2e
suite at a machine with hardware.

A test that changes nothing can be marked `@reads_only` (a decorator in
`tests/test_e2e.py`, on a test or a whole class). Every test not marked counts
as changing the machine.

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
4. Copies the `sim/axis` configuration to `/tmp/linuxcnc-sim/configs/sim/axis/`
   and patches its `axis.ini` to use `DISPLAY = headless` instead of `axis`
5. Starts LinuxCNC with the patched simulator config
6. Waits for LinuxCNC readiness via `scripts/wait-for-linuxcnc.py`
7. Starts the real gRPC server connected to the simulator
8. Runs `pytest tests/test_e2e.py -m e2e` with `LINUXCNC_GRPC_E2E_SIM=1`

## Running Locally

Prerequisites: LinuxCNC simulator installed (`linuxcnc-uspace` package on Debian/Ubuntu).

```bash
# 1. Start LinuxCNC with a sim config
linuxcnc /usr/share/linuxcnc/configs/sim/axis/axis.ini &

# 2. Wait for it to initialize
python3 scripts/wait-for-linuxcnc.py

# 3. Start the gRPC server
uv run python -m linuxcnc_grpc.server --nc-files /tmp/e2e-nc-files &

# 4. Run e2e tests (the variable lets them change the simulated machine)
LINUXCNC_GRPC_E2E_SIM=1 uv run pytest tests/test_e2e.py -v -m e2e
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
    && /home/cnc/venv/bin/pip install grpcio grpcio-health-checking protobuf pytest
```

```bash
docker build -t linuxcnc-sim -f Dockerfile.sim .
docker run -d --init --name linuxcnc-sim \
  --cap-add IPC_OWNER --cap-add SYS_NICE --cap-add IPC_LOCK \
  -v "$PWD":/repo:ro linuxcnc-sim sleep infinity
```

Then, inside the container (`docker exec -it linuxcnc-sim bash`), follow the
same steps as the CI workflow: copy the `sim/axis` sample configuration from
`/usr/share/doc/linuxcnc/examples/sample-configs/sim/axis` to a path the
simulator check accepts, for example `~/linuxcnc/configs/sim/axis`, create the
`headless` display script, set `DISPLAY = headless` in the copied `axis.ini`,
start `Xvfb`, start `linuxcnc`, and run the server and the tests with
`PYTHONPATH=/repo/src:/repo/packages/python`, `LINUXCNC_GRPC_E2E_SIM=1` and the
venv's Python.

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
2. Decorate with `@pytest.mark.e2e`, and with `@reads_only` only if the test
   changes nothing on the machine (no command, upload or delete)
3. Use the `linuxcnc_stub` or `hal_stub` fixtures for gRPC access
4. Use `wait_for_condition()` instead of fixed `time.sleep()` to avoid flakiness
5. Use `ensure_machine_on()` or the `machine_on` fixture to reset state between tests
6. Use `home_all(stub)` to home joints before tests that require motion
7. Use `wait_complete(stub)` instead of polling when waiting for a command to finish
8. Use `upload_test_file()` / `delete_test_file()` for file management in tests
9. Always restore state (overrides, modes) at the end of tests to avoid affecting later tests
10. Start motion (a jog, an MDI move, a program) inside a `try` whose `finally`
    stops it with `stop_axis_jog_quietly()` or `abort_quietly()`: bounded, and
    they log rather than raise, so a failing test never leaves the simulator
    moving and the test's own failure is the one reported. Skip that cleanup
    only once a fresh status has shown the motion stopped (for example
    `wait_for_motion_stopped()` after an abort or a move), not when a stop or
    abort was merely sent; and send no stop in the `finally` of a move that
    completed and was seen stopped, since a stop during an incremental jog
    cuts it short. Give the motion RPCs a deadline (`MOTION_RPC_TIMEOUT`)

## Mock Tests vs E2E Tests

| Aspect | Mock tests (`test_integration.py`) | E2E tests (`test_e2e.py`) |
|--------|-----------------------------------|--------------------------|
| Server | `tests/mock_server.py` | Real `linuxcnc_grpc.server` |
| LinuxCNC | Not needed | Real simulator instance |
| Speed | Fast (~seconds) | Slower (~minutes) |
| Determinism | Fully deterministic | Timing-dependent |
| Coverage | API shape, serialization | Real behavior, state machines |
