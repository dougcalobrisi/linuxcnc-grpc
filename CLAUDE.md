# LinuxCNC gRPC - Development Notes

## Project Setup

Repository: `dougcalobrisi/linuxcnc-grpc`

## Project Structure

```
/                              # Go module at repo root
├── go.mod                     # module github.com/dougcalobrisi/linuxcnc-grpc
├── CHANGELOG.md               # Release notes (see Changelog below)
├── proto/                     # Proto source files (canonical location)
│   ├── linuxcnc.proto
│   ├── hal.proto
│   └── websocket.proto        # WebSocket bridge frames (Python and Node only)
├── src/linuxcnc_grpc/         # Python package (PyPI: linuxcnc-grpc)
│   ├── _generated/            # Re-exports from linuxcnc_pb (backwards compatibility)
│   ├── server.py              # CLI, create_server, health wiring
│   ├── linuxcnc_service.py    # LinuxCNCService RPCs, waiting for LinuxCNC
│   ├── linuxcnc_mapper.py     # linuxcnc.stat() -> LinuxCNCStatus
│   ├── machine_config.py      # GetMachineConfig builder (status + INI)
│   ├── error_broker.py        # Single reader and fan-out of the error channel
│   ├── health_service.py      # grpc.health.v1 servicer (Check, capped Watch)
│   ├── command_helper.py      # HelperCommandChannel: commands sent by a child process
│   ├── command_helper_process.py  # The child process (run as a script, owns linuxcnc.command())
│   ├── command_scheduler.py   # Whose message goes to LinuxCNC next: stops first, the hold after a stop
│   ├── call_budget.py         # SendCommand's own thread pool, the command limit, the stream cap
│   ├── linuxcnc_instance.py   # /proc readers: is the LinuxCNC this process attached to still there?
│   ├── nml_file.py            # The one NML file parser; the private copy with short read timeouts
│   ├── stop_commands.py       # only_stops_things: the one list of stop commands (no linuxcnc import)
│   ├── websocket_bridge.py    # Optional WebSocket bridge (proxy to the gRPC port)
│   ├── websocket_client.py    # Python client for the bridge
│   └── hal_service.py, hal_mapper.py  # HalService
├── packages/
│   ├── go/                    # Generated Go code (*.pb.go, package pb)
│   ├── python/linuxcnc_pb/    # Python generated protobuf code
│   ├── node/                  # npm package (linuxcnc-grpc)
│   │   ├── package.json
│   │   ├── src/*.ts           # Generated TypeScript
│   │   └── src/browser/       # Message-only codegen + WebSocket client (`linuxcnc-grpc/browser`)
│   └── rust/                  # Rust crate (linuxcnc-grpc)
│       ├── Cargo.toml
│       ├── proto/             # Proto files (copied for crate packaging)
│       └── src/               # Rust source (uses tonic for codegen)
├── client.go                  # Go gRPC client wrapper
├── client_test.go             # Go client tests
├── scripts/                   # Build, publish, and utility scripts
│   ├── generate-protos.sh     # Generate proto code for all languages
│   ├── build-*.sh             # Build scripts per language
│   ├── publish-*.sh           # Publish scripts per registry
│   ├── sync-versions.sh       # Version management
│   └── wait-for-linuxcnc.py   # Poll LinuxCNC readiness (e2e CI)
├── tests/                     # Python test suite
│   ├── test_e2e.py            # E2E tests against real LinuxCNC simulator
│   ├── test_integration.py    # Integration tests with mock server
│   ├── test_*_mapper.py       # Unit tests for proto mappers
│   ├── test_*_service.py      # Unit tests for gRPC services
│   ├── test_connection.py     # Start without LinuxCNC, reconnect, health
│   ├── test_wait_for_linuxcnc.py  # scripts/wait-for-linuxcnc.py
│   ├── test_error_broker.py   # Error fan-out, StreamErrors, status.errors
│   ├── test_health_service.py # Health Check/Watch, watcher cap, the Watch storm
│   ├── health_watch_storm.py  # Child process for the storm test (not collected)
│   ├── test_command_helper.py # Command helper, the two locks, acknowledged, not_sent, reason metadata, LinuxCNC gone
│   ├── test_stop_priority.py  # Stops first in the servicer: refusals, the hold, answers, no status read on a stop's way
│   ├── test_command_scheduler.py  # The command scheduler on its own
│   ├── test_call_budget.py    # The worker budget, the long-lived call cap, the command pool router
│   ├── test_linuxcnc_instance.py  # The /proc readers, with made-up /proc content
│   ├── test_status_stall.py   # Status/error buffer held by a stopped task: NML copy, replacement, RPCs
│   ├── fixtures/linuxcnc_stock.nml  # LinuxCNC 2.9.4's stock NML file, unchanged
│   ├── helper_stand_in/       # Stand-in linuxcnc module for the helper processes tests start
│   ├── test_file_read_resolve.py  # ReadFile, ResolveFile
│   ├── test_machine_config.py # GetMachineConfig
│   ├── test_ini_settings.py   # The one INI read per connection, not started in cycle
│   ├── test_websocket_bridge.py  # WebSocket bridge, driven by the Python client
│   ├── test_websocket_client.py  # Python WebSocket client against a scripted server
│   ├── test_server_options.py # CLI flags, bridge wiring and shutdown order
│   ├── mock_server.py         # Mock gRPC server for integration tests
│   └── conftest.py            # Shared fixtures
├── docs/                      # Hugo documentation site
│   ├── hugo.toml              # Hugo configuration
│   ├── README.md              # Docs development guide
│   ├── content/               # Markdown documentation pages
│   │   ├── _index.md          # Documentation index
│   │   ├── getting-started.md # Installation and quickstart
│   │   ├── server-setup.md    # Install and start the server
│   │   ├── server.md          # Server configuration
│   │   ├── api-reference.md   # Complete API documentation
│   │   ├── examples.md        # Examples guide
│   │   ├── tutorial.md        # Step-by-step tutorial
│   │   ├── e2e-testing.md     # E2E testing guide
│   │   ├── websocket.md       # WebSocket bridge: flags, frames, clients, security
│   │   └── using-with-claude.md  # The linuxcnc-mcp server built on this API
│   └── static/                # Static assets
└── examples/                  # Multi-language client examples
    ├── python/                # Python examples
    ├── go/                    # Go examples (in cmd/ subdirectories)
    ├── node/                  # Node.js/TypeScript examples
    └── rust/                  # Rust examples (cargo binaries)
```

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

Python and Node also have `websocket_status`: one GetStatus and a few StreamStatus updates
through the WebSocket bridge, read-only. The stream has a deadline (`--updates` x
`--interval` + 5 s), and the example exits 1 if the stream ends or times out before all the
updates arrived, so CI's smoke run cannot pass on a missing stream. Node gives up each call
(GetStatus too) locally 1 s after its deadline, since its client has no timer, and refuses
`--updates` x `--interval` above what `setTimeout` can wait (2^31-1 ms less the margins).
Ctrl+C exits 0 at any point, also while connecting or closing (Python catches
`KeyboardInterrupt` in `main`). It takes `--url`, which is required because the bridge has no
default port. The Node one uses `linuxcnc-grpc/browser` and needs Node 22 for the global `WebSocket`.
`examples/node` depends on `file:../../packages/node`, and no released version of the package
has the `./browser` export, so `packages/node` must be built (`npm run build`) before the
examples install, run or type-check (`npx tsc --noEmit` in `examples/node`). Run against the mock:
`tests/mock_server.py --websocket-port 0` (any `--port`, 0 included), then
`--url ws://127.0.0.1:<port>` from the `WEBSOCKET_READY:<port>` line. CI runs both in
`examples-python` and `examples-node`, against `tests/mock_server.py --websocket-port 50052`.

Run examples:
```bash
# Python
cd examples/python && python get_status.py

# Go
cd examples/go && go run ./cmd/get_status

# Node.js/TypeScript
cd examples/node && npm install && npx tsx get_status.ts

# Rust
cd examples/rust && cargo run --bin get_status
```

## Package Names

All packages use consistent naming across registries:

| Registry  | Package Name                                |
|-----------|---------------------------------------------|
| PyPI      | `linuxcnc-grpc`                             |
| npm       | `linuxcnc-grpc`                             |
| crates.io | `linuxcnc-grpc`                             |
| Go        | `github.com/dougcalobrisi/linuxcnc-grpc`    |

## Server Architecture Notes

**Thread Safety**: `LinuxCNCServiceServicer` has these locks (see "Command helper process"
and "Stops first" below for why):
- `_lock`, the state lock (an RLock), guards `_stat`, `_error_channel`, the connection state
  (`_connected` is read lock-free by `_abort_if_disconnected`; it only goes False to True) and
  the replacement state of the status and error channels. It is held across a status read:
  two polls, at most one read timeout (`STATUS_READ_TIMEOUT`, 0.1 s by default, up to 60 s
  with `--status-read-timeout`) when LinuxCNC's task holds the status buffer. Never across a
  send. **Nothing on a stop's way to the writer takes it** (see "Stops first").
- `_dispatch_lock` (an RLock) guards what WaitComplete follows: `_latest_dispatch_record`,
  `_issued_linuxcnc_serials`, `_outstanding_dispatch`, `_latest_outcome_unknown`. Never held
  across a read or a send. `_connection_generation` is incremented inside it (with the state
  lock and the turn held too).
- `_command_lock` is the turn to write to LinuxCNC, given out by a `CommandScheduler`
  (`command_scheduler.py`, see "Stops first"): stops first, other commands in ticket order,
  connects behind stops and ahead of commands. It is held for one whole command (every message
  of it) and, only to publish (assignments, the hold decision, the health listener), by a
  connect, so commands go to
  LinuxCNC one at a time and the command channel (`_command_channel`) is never replaced under a
  command. **No holder of the turn reads the status, takes the state lock or starts a command
  helper**: what a command that is not a stop needs of them it does before it waits for the
  turn (`_prepare_before_the_turn`, see "Stops first").
- `_response_serial_lock` (the response serial counter), `_connect_serializer` (one connect at
  a time), `_gone_lock` (sets `_linuxcnc_gone_reason` once).
- The scheduler's own mutex (a condition) is the innermost lock: `_poll_status` reports the
  echo serial to it with the state lock held, `_send_holding_the_turn` records a stop in the
  hold with the turn held, and nothing under it takes a servicer lock (the give-up callback
  only reads flags and asks `context.is_active()`).
- Order: turn, state lock, dispatch lock, scheduler mutex. A connect needs the turn and the
  state lock together; it takes the state lock first and then only *tries* for the turn
  (`acquire(blocking=False)`), giving the state lock back and waiting
  (`wait_until_turn_may_be_free`) when the turn is taken, so it never waits for the turn
  holding the state lock. A holder of the turn that finds LinuxCNC gone does not wait for the
  state lock either (`_declare_linuxcnc_gone(holding_the_turn=True)` only sets the reason under
  `_gone_lock`; the listener, waking the streams and ending the error delivery are all done by
  the reporting thread under the state lock). Nothing that holds the
  state lock may call `_connect`/`_reconnect` (GetStatus and StreamStatus call `_reconnect`
  after their `with self._lock` block has ended).
- **LinuxCNC's binding holds the interpreter lock while a status read waits** for the status
  buffer, so for that time no thread of the server runs at all, whatever locks it takes.
  Measured with `--status-read-timeout 10` during a natural hit: `GetServerInfo` (no lock)
  took 9.5 s; an E-stop's handler started when the read ended. At the default 0.1 s this is
  the whole cost of a hit to a stop (see "Stops first").
- **LinuxCNC's INI reader holds the interpreter lock too** (`linuxcnc.ini(path)` and `.find`:
  `Ini_init`/`Ini_find` in `emcmodule.cc` call `IniFile::Open`/`Find` with no
  `Py_BEGIN_ALLOW_THREADS`, and `Find` rewinds and rescans the file for every key). Reproduced
  with a stand-in that holds the lock for 2 s: an E-stop answered after 2.02 s instead of
  0.014 s. So **the INI file is read in one place, once per connection, and no read is started while the last status the server has shows the machine in cycle** (see "INI settings"). This is best effort, and the gap is accepted
  by decision: the gate decides from a status already read, so a cycle that starts between
  that status and the read (a GUI jog, a command just handed off, the next of several MDI
  lines) is not excluded, and any read that runs stops the whole process, stops included, for
  as long as the file system takes. We do not parse the INI file ourselves, nor read it in a
  child process, by decision: a parser of our own must match `IniFile::Find` exactly (first
  match, comments, whitespace, continuation), and a mismatch would report a different machine
  configuration than LinuxCNC runs with; the owner chose reading rarely and not in cycle, and
  documenting the gap (keep the INI on local storage).
- Streaming RPCs (`StreamStatus`, `StreamErrors`) hold the state lock only during poll/map
  operations, releasing it before waiting and `yield` to avoid blocking other threads.

**Streaming waits**: no stream sleeps through its interval. Each stream occupies a worker
thread (32 by default, 10 when this was measured), and a client that asked for a huge interval and went away used to
hold its thread for the whole interval; ten such calls blocked every RPC.
- `LinuxCNCService.StreamStatus` creates a `threading.Event`, registers it with
  `context.add_callback(event.set)` (gRPC runs the callback when the RPC ends for any reason:
  cancel, disconnect, deadline, server stop) and waits with `event.wait(interval)`. If
  `add_callback` returns False the RPC is already over and the handler returns. The event is
  also kept in `_stream_wake_events`, and `close()` sets them all. The stream registers its
  event *before* checking `_stop_requested`, and `close()` sets the flag before the events, so
  a stream starting during `close()` sees one or the other.
- `HalService.StreamStatus` and `WatchValues` use `watch_for_cancellation(context)` in
  `hal_service.py`, the same `add_callback` + `Event.wait` (the HAL servicer has no `close()`).
- `interval_ms` of 0 or less means 100 ms. Anything above 60 s is clamped, not rejected:
  `MAX_STREAM_STATUS_INTERVAL_MS` (60000) in `linuxcnc_service.py`,
  `MAX_STREAM_INTERVAL_SECONDS` (60.0) in `hal_service.py` (`stream_interval_seconds`). Keep the
  two equal. `tests/mock_server.py` mirrors both the clamp and the wait.
- Measured: 10 concurrent streams of any kind (StreamStatus, StreamErrors, the HAL streams,
  or health watchers under grpcio-health-checking's blocking variant) occupy all 10 worker
  threads, and every other RPC then waits until one ends: with 10 StreamStatus streams open,
  Check and GetServerInfo answered `DEADLINE_EXCEEDED` at a 2 s deadline. Nothing caps these
  streams except health `Watch` (see "Health service").

**Health service (`health_service.py`)**: `create_server` uses the project's own
`HealthServicer`, not grpcio-health-checking's `health.HealthServicer` (only its generated
`health_pb2`/`health_pb2_grpc` and `add_HealthServicer_to_server`; the dependency stays).
- Why not upstream's (checked in grpcio-health-checking 1.76.0 and 1.85.4): its default
  non-blocking `Watch` sends the first answer while holding the servicer's lock and waits
  there for gRPC's event thread, while that thread, ending another Watch, runs the close
  callback, which needs the same lock. Measured: 8 threads starting and cancelling Watch froze
  the server in 5 of 5 runs within the first 50-150 attempts (bare server and the real
  `create_server` wiring alike): every RPC timed out and `server.stop` hung. `set()` with
  watchers open (it sends to each under the lock) froze it too, 5 of 5, with no client
  cancelling. Once frozen, the connection listener (called with the servicer's state lock
  held) blocked in `set()` for good, and the stop wrapper in `enter_graceful_shutdown()`.
  Upstream also keeps a registration for every Watch whose call ended before the handler
  ran (it ignores `add_callback` returning False); its blocking variant does not freeze but
  holds a worker thread per watcher, and 10 watchers took all 10.
- The rules: **never send and never wait while holding `_lock`.** `Check` reads the dict
  under it; `Watch` is a plain generator like the other streams (Event registered with
  `context.add_callback`, return at once and register nothing if that returns False; clear
  the event, read the status under the lock, check `context.is_active()`, yield with no lock
  held, `Event.wait`). The wait is bounded by `WATCH_ACTIVITY_CHECK_INTERVAL` (5 s), only so
  that a watcher whose end-of-call wake-up was lost still notices; gRPC normally wakes it at
  once. The `is_active()` check on every pass is needed because `clear()` can
  erase the one wake-up gRPC gives when the call ends. `set()` and `enter_graceful_shutdown()`
  only change the dict and set events, so they are safe with the LinuxCNC servicer's state
  lock held and never block.
- Semantics kept from upstream: `""` starts `SERVING`; unknown service is `NOT_FOUND` on
  Check and `SERVICE_UNKNOWN` as Watch's first message; after `enter_graceful_shutdown()`
  every known service is `NOT_SERVING` and later `set` calls are ignored. Changed: after
  `enter_graceful_shutdown()` each Watch sends its last status (`NOT_SERVING`) and returns,
  so the call ends with OK and gives its worker back; without that a watcher that never
  cancels held its worker until gRPC cancelled it at the end of the grace period. An A17
  client takes the end of the stream as a failure and retries with backoff, which suits a
  server going away. Changed too: Watch
  sends the status when it differs from the last one it sent, so an unchanged status is not
  sent again, changes faster than the watcher looks arrive as the newest one, and a change
  undone before it looks is not sent at all.
- Watcher cap: `create_server` gives the health servicer `worker_budget(max_workers).health_watchers`
  = `min(4, (max_workers - 2) // 2)` (4 from 10 workers on, 1 with 4, 0 with 3 or fewer; see
  "Stops first", the worker budget); `health_watcher_limit(max_workers)` (`min(4,
  max_workers // 2)`) is only the default of a `HealthServicer` built directly. Each watcher
  holds a worker thread and workers must stay free: with one worker a single watcher
  would hold it, and Check, every machine RPC and any further Watch (which would never reach
  the cap check) would queue behind it. A limit of 0 refuses every Watch; negative is a
  `ValueError`. Over the cap Watch ends at once with **`UNIMPLEMENTED`** ("...limit ...
  reached; use ... Check", or with limit 0 "not available ... use ... Check").
- Why `UNIMPLEMENTED` and what it costs: per gRPC's client-side health checking (proposal
  A17) a client whose Watch fails with `UNIMPLEMENTED` treats the server as healthy and stops
  health checking for that connection; it does not start again when a slot frees, so it will
  not see a later `NOT_SERVING`. The alternative, a retryable code such as
  `RESOURCE_EXHAUSTED`, would put that client's channel into TRANSIENT_FAILURE (A17: any other
  status), so a fifth client could not use the server at all while four others watch. Do
  not change it. A slot is free as soon as the `finally` of the ended Watch has run.
- Measured with the same loads: no freeze in 30 runs, no registration left over, Check and
  GetServerInfo answered in about 1 ms with 12 watchers attempted at cap 4. The storm child
  at 3000 attempts (`health_watch_storm.py 3000`, 8 cancelling threads plus status flips)
  passed 30 of 30 runs, about 4.5 s each, with no watcher left. Delivery of
  `NOT_SERVING` to watchers at `stop(0)` is a race (it arrived 5 of 5 times); `serve()`
  stops with a 5 s grace period, which gives it time.
- `tests/test_health_service.py` runs the storm in a child (`tests/health_watch_storm.py`)
  with a hard timeout (60 s), so a regression fails the test instead of hanging the suite;
  the child has its own watchdog (`faulthandler.dump_traceback_later`, 50 s). Its deadlines
  are 10 s, generous for a loaded runner. It reports thread exceptions, attempts done,
  Checks answered and Watch handlers run, and the test fails if the storm did nothing. With
  upstream's servicer swapped into the child it fails at the first Check (attempt 50).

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
  override_config, program_options, program open) does: `SendCommand` compares `command.serial` before and
  after, and records the message that went out, because LinuxCNC is now working on it.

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

**Command helper process (`command_helper.py`, `command_helper_process.py`)**. Measured on
the LinuxCNC 2.9.4 simulator (the local container runs Debian's `linuxcnc-uspace` 2.9.4
package; CI's e2e job builds LinuxCNC from source instead, see CI/CD) with the task process
`milltask` frozen by `SIGSTOP`. Do not change anything here without measuring again.
- **What LinuxCNC does.** A `linuxcnc.command()` method writes its message to the command
  queue (one FIFO for all clients; the write assigns the serial) and then waits for the task
  to echo the serial, for at most 5.0 s (a compile-time constant), **without releasing the
  GIL**. Then it returns normally. The command stays queued and runs when the task runs again
  (35 ms after `SIGCONT`, in order when several were queued). `stat.poll()` returns at once,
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
  also after a failed start and after any exception), never through a normal Python exit,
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
  the log; one that answers `ready: false` or does not answer in time is not. Seen only on the
  macOS test machine, about once in ten parallel full test runs, always next to gRPC's "Other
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
  small /proc reads), `_reason_not_to_send` and the stop counter as the last step, the
  handler, then the serial comparison and `_record_dispatch`; the turn is given back and then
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
  (`accept_for_targeted_waits=False`), and LinuxCNC is declared gone (trigger 1 below).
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
  the counter checks in `_send_holding_the_turn` and `_command`; keep it that way. The list
  lives in `stop_commands.py` (`only_stops_things`, which depends only on the proto and
  imports no `linuxcnc`), imported by the servicer as `_only_stops_things` and by the
  WebSocket bridge, which uses it to exempt stops from its per-connection command cap.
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

**A task stopped while it holds a buffer** (`nml_file.py`, `_poll_status`,
`_replace_status_channel`, `_poll_error_channel`, `_replace_error_channel`). Measured on the
LinuxCNC 2.9.4 simulator (Debian's package; the files below are the same in 2.9.3). Do not
change anything here without measuring again.
- **The mechanism.** Every NML buffer is shared memory guarded by a System V semaphore with
  the buffer's key (`shmem.cc:281`), and readers take it too (`SHMEM::main_access`,
  `shmem.cc:501-510`, `OS_SEM_MUTEX`). The wait is `semtimedop` with the timeout of the
  process's `P` line, field 8 (`cms.cc:484-489`; `INF` is -1, and 0 or a negative value
  means 1 s, `_sem.c:193`); the linuxcnc module opens its channels as process `xemc`
  (`emcmodule.cc:263`, `822`, `828`, `1552`), which the stock file gives 10.0. A wait that
  fails (`rcs_sem_wait` returns -1 on a timeout, never the -2 `main_access` checks for)
  records `CMS_MISC_ERROR`; `NML::valid()` maps that to `NML_INTERNAL_CMS_ERROR`, err=5
  (`nml.cc:997-1000`). `stat.poll()` asks `valid()` before every read (`check_stat`,
  `emcmodule.cc:278-284`, `305`) and `error_channel.poll()` likewise (`emcmodule.cc:1563`),
  so such an object fails every later poll, for good, while `CMS::peek()`/`write()` reset
  the status first (`cms.cc:1029-1044`), so a command object's write and its echo peeks
  recover by themselves (measured: sends of 38 to 48 ms right after). The module holds the
  interpreter lock during the wait.
- **What was measured.** A stop of `milltask` lands while it holds the status semaphore in
  1.5 to 2.0 % of `SIGSTOP`s (idle, jogging, MDI, a program); the command semaphore about as
  often; the error semaphore never (0 in every run). Nothing else was ever seen to hold one:
  10 minutes of polling at about 500 reads a second, also under a CPU hog, took at most 36
  ms. With the stock file: the read that timed out returns normally after 10.0 s with the
  data of the read before; the next poll raises `emcStatusBuffer invalid err=5`, also after
  `SIGCONT`; a new `linuxcnc.stat()` reads normally, but if its first read times out it is
  all zero (echo 0, `task_state` 0) without an error. The error channel returns `(-1,
  'unrecognized error -1')` after the timeout and raises `Error buffer invalid` afterwards. A
  command sent while the status semaphore is held goes out and its echo wait (peeks of the
  status) took 10 to 14 s in the helper, `acknowledged` unset; with the command semaphore
  held the write times out after 10 s, `RCS_ERROR` with `not_sent` true. What 1.1 before
  this did with it: the whole server stood still 10 s per read; then `err=5` was taken for a
  lost connection and `_reconnect` reset the dispatch records and issued serials and
  restarted the helper: a WaitComplete in progress answered `RCS_ERROR` with that text while
  the move went on, a targeted wait started afterwards was refused, an untargeted one
  answered a false `RCS_DONE` mid-move; the fake error message reached StreamErrors and
  `status.errors`. Reader settings (a private file through `linuxcnc.nmlfile`): timeout 0.05
  gives a first poll of 0.051 s, then err=5; 0 or `INF` gives 1.0 s; `mutex=none` waits not
  at all but allows torn reads, so it is not used.
- **Rule 1: the private NML file** (`nml_file.use_private_nml_file`, called first thing in
  the servicer's constructor, before the probe or any channel; `status_read_timeout`,
  `--status-read-timeout`, default `DEFAULT_STATUS_READ_TIMEOUT` 0.1 s, accepted from
  `MIN_STATUS_READ_TIMEOUT` 0.01 to `MAX_STATUS_READ_TIMEOUT` 3600 s by
  `checked_status_read_timeout` in the CLI, `create_server`, `serve` and the servicer,
  before anything is built: LinuxCNC splits it into a C `long` of seconds and a fraction
  for `semtimedop`, so a huge value overflows and a tiny one is no wait; `off`/None makes no
  copy, the 1.0 behaviour with its 10 s stalls). Which file: the NML file named by the INI in
  `INI_FILE_NAME` (LinuxCNC's launcher exports it to everything it starts, `export
  INI_FILE_NAME="$INIFILE"` in `scripts/linuxcnc`, line 818 of the 2.9.4 package; resolved as
  the launcher and axis.py do: `[LINUXCNC]` then `[EMC]` `NML_FILE`, relative to the INI's
  directory) when it exists, else `linuxcnc.nmlfile` (the binding's default or what an
  embedding program set). After the first connect `_compare_nml_file_with_ini` warns once,
  saying what to do, if the INI the status names names another file; it never switches files
  on its own. The copy: field 8 of the line LinuxCNC uses for `xemc` and each of `emcStatus`
  and `emcError` (`resolved_process_line`, `cms_cfg.cc:365-405`: the process's own line,
  else `P xemc default`, else `P default default`) set to the timeout, every other byte
  unchanged; for a buffer reached only through a fallback an explicit `P xemc <buffer>` line
  made from it is appended (LinuxCNC searches the whole file for the process's own line
  before it falls back, so position does not matter); only a `LOCAL` line is changed (for
  REMOTE and AUTO the field is a network timeout; such a buffer is logged as unprotected,
  and an unprotected status buffer means no copy). 0.1 s: about three times the 36 ms
  healthy maximum measured on the simulator (not on controller hardware: the docs tell
  operators to raise it if `status-unreadable` appears with the task running), and the
  longest single stall a stopped task can now cause (measured 0.10 s). `emcCommand` keeps
  10 s by decision: only the helper waits there, and a stop sent while the task holds the
  command buffer for a moment still goes out once it lets go (measured: 10.0 s, `not_sent`
  true). Where: `tempfile.mkdtemp(dir=$XDG_RUNTIME_DIR)` when that is a directory owned by
  this user with no access for others, else the temporary directory; the file is created
  with `O_EXCL|O_NOFOLLOW`, 0600. **A name is never reused**: `ensure_present(path)`, called
  before every channel and child start, returns the path to use; if the copy or its
  directory is missing or `lstat` shows another owner, any access for group or others, or a
  link, it writes a fresh copy in a new `mkdtemp` directory, points `linuxcnc.nmlfile` at it
  if that named the old one, and maps the old path to the new one (a recreated directory
  with a foreign file was accepted before; an NML file decides which buffers, keys and even
  remote hosts are used). The helper gets the path as `--nml-file` (its argv is built at each
  start), the probe as `argv[1]`, both from the servicer's own `_nml_file_path`
  (`_linuxcnc_is_reachable(self=None)`: called on the class it uses the process's newest
  copy); neither derives its own. Copies are kept per path and timeout for the process's
  life and removed by `atexit` (only if still safe); a `SIGKILL` leaves the directory. If
  the file cannot be read or protected, or no copy can be written: one warning,
  `linuxcnc.nmlfile` untouched. Setting `linuxcnc.nmlfile` affects an embedding program's
  own channels made afterwards.
- **Rule 2: replace, never reconnect.** Every read in `_poll_status` is two polls: the
  read that could not get the semaphore returns normally with old data, and only the next
  poll raises. Not "poll again only if the first took long": a semaphore wait cut short by
  a signal (`EINTR`; `semtimedop` is never restarted) ends at once without data, and the
  second poll is exact however long the first took. Do not reduce it to one poll or to a
  timed second one. A healthy second poll costs about a microsecond and normally finds nothing new; if
  the second is the one that times out, the data are the first's, a real read. Tests that
  sequence `stat.poll` side effects count two polls per read
  (`echo_serials_on_successive_polls` advances every second poll). Only the exact text
  `STATUS_READ_TIMED_OUT_ERROR` (`emcStatusBuffer invalid err=5`) leads to a
  replacement; any other `linuxcnc.error` keeps its reconnect path. Then: `StatusUnreadable`
  (not a `linuxcnc.error`) until `_replace_status_channel` has made a new `stat()`, pinned it
  (`_never_destroy`, as the old one stays pinned) and polled it twice without an error; only
  then is it published as `_stat`. A `linuxcnc.error` from a new object's *first* poll means
  the buffer cannot be opened at all: raised as it is, so GetStatus/StreamStatus take the
  reconnect path (the only way a replacement leads to a reconnect). Nothing else changes:
  dispatch records, issued serials, connection generation, the helper, health, the gone
  state; `_connect` resets the replacement state.
- **Rule 3: nothing read from a status that could not be read is served.** RPCs answer
  `UNAVAILABLE` with `status-unreadable` (GetStatus, GetMachineConfig, ResolveFile);
  StreamStatus stays open and sends nothing; WaitComplete keeps its command and polls on,
  `RCS_EXEC` at its timeout; the pre-send sample, the echo-before-send check (trigger 1) and
  `acknowledged` treat it as a failed read (no sample, no check, unset); a stop's index check
  uses the fixed bounds, and every other command with an index check (jog, home, unhome,
  spindle, spindle override, brake, set_limit, override_config) is refused, `RCS_ERROR`
  with `not_sent` true and the unreadable message (`_index_bound` re-raises; tested in
  `test_a_command_whose_index_needs_the_status_is_refused_unsent`). Home and unhome of all
  joints (-1 skips the validator) are refused the same way by decision
  (`_refuse_while_status_unreadable`; not stops, and nobody can see the machine meanwhile;
  any other read failure still lets them go out, as before). Health stays `SERVING` and GetServerInfo `linuxcnc_connected` true,
  by decision: LinuxCNC is not gone and commands go out (measured: a feed override during a
  hit answered after about 5 s, `RCS_DONE`, `acknowledged` unset, carried out on `SIGCONT`).
- **Rule 4: bounded replacements, and a stall that cannot end ends.** `_ChannelReplacement`
  (one for the status, one for the error channel) with `_replacement_attempt_allowed`:
  - Semaphore reads free (`linuxcnc_instance.semaphore_value`, `semget` + `semctl(GETVAL)`
    through ctypes, Linux only, keys from the NML file at connect, `_buffer_keys`): attempt
    now, also right when the stall is found (`_poll_status` calls `_replace_status_channel`
    after `begin`, the error channel likewise), so a hold already over costs only the read
    that timed out (tested: `test_a_short_hold_costs_no_new_attempt_delay`). These attempts
    have their own spacing, `free_attempt_interval`: from 0.1 s, doubling after each one
    that still times out, to 600 s. A holder that takes the semaphore again in the instant
    after each look made a new object every 0.1 s before that spacing grew, and reached the
    cap within seconds when they counted towards it: they do not count
    (`test_a_holder_that_takes_it_again_after_every_look_does_not_reach_the_cap`).
  - Semaphore cannot be read: a backoff from 0.1 s doubling to `CHANNEL_REPLACEMENT_MAX_INTERVAL`
    (600 s): 13 attempts in the first 14 minutes, 17 in the first hour, then 6 an hour.
  - Semaphore reads held: the same backoff, and no closer together than
    `MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD` (60 s): 16 in the first hour, then 6 an hour;
    only in case the value was misread. The value is only a hint; trust still comes from
    the two polls.
  - The holder: while the value reads 0, every `SEMAPHORE_HOLDER_CHECK_INTERVAL` (1 s)
    `semctl(GETPID)` gives the process of the last operation, which is the one that took
    it; `process_has_ended` (`kill(pid, 0)` says ESRCH, the `/proc/<pid>/stat` start time,
    field 22, recorded when it was first seen, differs (a reused pid), or field 3 is `Z`, a
    zombie, which never lets go; anything that cannot be told is "alive"). LinuxCNC never
    uses SEM_UNDO (`_sem.c`, `sem_flg = 0`), so a task killed or crashed while holding the
    status or error semaphore leaves it at 0 until LinuxCNC is restarted. **Gone needs two
    findings**: the same recorded holder found ended on two checks at least
    `SEMAPHORE_HOLDER_CONFIRM_INTERVAL` (1 s) apart, with the value reading 0 at both (a
    free value or another pid in between starts over). One finding is not enough: a
    short-lived reader can hold the semaphore at GETVAL and be exited and reaped by the
    GETPID/kill (`test_a_holder_that_let_go_before_the_second_look_is_not_gone`). Then
    `_declare_linuxcnc_gone` (health NOT_SERVING, `linuxcnc-gone`, `on_unrecoverable`,
    `serve()` exits 1; stops still go out through a fresh helper). GETPID gives 0 for a
    process outside this PID namespace (a server in a container sharing IPC but not PIDs):
    `semaphore_holder` returns None, i.e. "cannot check".
  - The cap: `MAX_CHANNELS_PER_STALL` (100) counts only attempts made under the backoff
    (`scheduled_attempts`). It declares LinuxCNC gone only where the holder cannot be
    checked (`holder_checkable` false: no semaphore value, or no holder pid), about 15
    hours: the safer of "stop trying" and "exit" there. With a holder checked and alive (a
    task stopped in a debugger) it only ends the backoff attempts; the server never stops on
    its own and keeps answering `status-unreadable`, trying again when the value reads free
    (`test_an_alive_holder_never_makes_linuxcnc_gone_through_the_cap`).
  - Over the process's life nothing bounds the objects pinned for stalls (one per stall at
    least; one short hold a second would be about 197 MiB an hour), by decision no "gone"
    trigger for that: `_count_channel_made_for_a_stall` logs a warning every
    `STALL_CHANNELS_WARNING_STEP` (100) of a kind with the total and the advice to raise
    `--status-read-timeout`; nothing on the wire.
  - Each object is about 56 KiB (status) or 16 KiB (error), pinned; each attempt made while
    held costs one read timeout under the state lock, and LinuxCNC prints `SHMEM: Can't take
    semaphore` to standard error for it (documented for operators).
- **Rule 5: the fake error is dropped** (see "Errors").
- **Gone detection is untouched**: `StatusUnreadable` does not count towards trigger 2 (a
  stopped task gives only `linuxcnc.error`); failures of a replacement's polls other than
  `linuxcnc.error` count; trigger 3 is /proc only. Replacing also does not poison the
  process: the tool-memory flag is set by the first poll in a process (see "Starting without
  LinuxCNC"), which happened at connect.
- **Measured with the fix** (the server with its command helper, clients calling GetStatus
  every 50 ms, StreamStatus at 50 ms, GetServerInfo and health every 100 ms, StreamErrors):
  20 natural hits (10 idle held 8 s with a feed override sent and waited on during the
  hold, 10 during a 16 s MDI move held 6 s with untargeted and targeted waits in progress,
  started during and started after) and one idle hit held 60 s. GetStatus answered within
  0.107 s, always `UNAVAILABLE`/`status-unreadable`, never zeroed or stale data; the first
  good status 10 to 55 ms after `SIGCONT`; StreamStatus open, no update during the hold;
  GetServerInfo and health at most 0.105 s, `SERVING`, connected; the send during the hold
  5.05 to 5.11 s, `RCS_DONE`, `acknowledged` unset; 104 waits, none answered before its
  command had finished (move waits answered at the move's end, 8.0 to 9.5 s after
  `SIGCONT`); no fake error, an operator error posted afterwards delivered in 3 to 46 ms; one
  new status channel per hit (also the 60 s one); no reconnect; RSS 47 to 49 MiB
  throughout. The error buffer held 6 s (synthetic, as no natural hit exists): no fake
  message, one new error channel, a later error delivered in 15 ms, GetServerInfo at most
  24 ms. A 60 s freeze that held no semaphore: nothing unusual (GetStatus at most 17 ms, no
  channel replaced; a send 5.02 s with `acknowledged` false, as before). 10 minutes healthy
  with 16 CPU hogs, 687,567 GetStatus calls from 4 threads without pause, StreamStatus at
  10 ms and a command a second: no `UNAVAILABLE`, no replacement. A hit held 150 s made 3
  status channels (the attempts at 60 and 120 s that the spacing while held allows, and
  the one that worked). With the attempt made at once when the semaphore reads free (6 hits
  of 6 and 8 s, 3 during moves): GetStatus `UNAVAILABLE` within 0.112 s, the first good
  status 4 to 31 ms after `SIGCONT`, so the outage is the hold itself; one channel per hit.
  `--status-read-timeout off`, one 15 s hold: GetStatus 10.0 s and health 9.99 s late, the
  object still replaced (no reconnect). The task killed while stopped holding the status
  semaphore (it stays at 0 with the dead pid): `linuxcnc-gone` 1.24 s and `NOT_SERVING`
  1.22 s after the kill (the second, confirming look a second after the first), exit
  status 1 at 1.39 s; 3 more stopped-then-continued hits recovered 31 to 37 ms after
  `SIGCONT`, no gone. Healthy 10 minutes with 16 CPU hogs again: 443,784 GetStatus
  calls, no `UNAVAILABLE`, no replacement. The command
  buffer held 12 s (synthetic): the send during it took 10.006 s, `RCS_ERROR` with `not_sent`
  true, the other RPCs at most 16 ms, and the next send 30 ms with `acknowledged` true.
  Holds of 15 s, longer
  than the stock 10 s timeout (3 idle hits, 3 during a 32 s move, the error buffer), side by
  side: the server before this change answered GetStatus up to 16.5 s and GetServerInfo and
  health up to 9.96 s late, a send took 15.5 s, it tried to reconnect 27 times, every wait in
  progress answered `RCS_ERROR`, a targeted wait started after the hold was refused, an
  untargeted one answered `RCS_DONE` mid-move in 3 of 3 moves, and the fake error was
  delivered while a real one posted after it was not; the fixed server showed none of it
  (GetStatus at most 0.104 s, 30 waits all correct, one new channel per hold, the
  status readable again 1 to 45 ms after `SIGCONT`). With holds
  shorter than 10 s the old server only stalls (the read completes when the task runs
  again), which is why those runs show no reconnect.
- **The e2e tests.** `TestE2EStatusBufferHeldByStoppedTask` finds a
  natural hit by stop/check cycles (at most `HUNT_SECONDS`, 60 s; at 1.5 % a hit comes within
  a few seconds) and checks the RPCs during and after it; `TestE2EUnresponsiveTask` now
  freezes the task only at a moment it holds no buffer (`stop_task_holding_nothing`), since a
  stop on the status buffer made its `GetStatus` probe fail in 1.5 to 2 % of runs.

**Stops first (`command_scheduler.py`, `_send_stop`, `_send_holding_the_turn(for_a_stop=True)`,
`_wait_out_the_hold`, `call_budget.py`)**. Measured on the LinuxCNC 2.9.4 simulator, task frozen
by `SIGSTOP` where it says so; raw output and scripts are kept with the measurements, not in the
repository. Do not change any rule here without measuring again.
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
  lock right before the request line is written, closing the gap after `_command`'s check);
  between two messages of `coolant`, `set_limit`, `override_config`, `program_options` the rest
  is not sent (`STOP_CUT_COMMAND_MESSAGE`, `not_sent` false, partial dispatch recorded).
  `program_open` is one binding call and is not cut. Measured: 3.5-6.2 % of one client's back-to-back feed overrides against another client's stop every 50 ms (8 of 198, 13 of 209, 7 of 198), 0.07 % against a jogging client (1 of about 1500, three runs), all overtaken and `not_sent`, none lost; 6000 jog start/stop pairs from two clients 0-2 ms apart (3000 with the lock free, 3000 with a third client streaming feed overrides): 0 inversions, X never left moving, the start refused in 300-319 of 1000 (978-993 with the third client); a burst of 25 commands: 11 refused each time (limit 14).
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
  (4, 26, 16, 14) at 32. `LongLivedCallBudget`, an interceptor, refuses a stream or WaitComplete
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
  30.4, mode change 59 and 57, feed override 30.0 and 30.5.
- **A stop's `acknowledged` is opportunistic.** After its turn, a stop's RPC only tries the state
  lock (`_task_has_echoed(..., wait_for_the_lock=False)`); taken, `acknowledged` is unset and the
  RPC returns, so a status read holding the lock cannot keep command threads that other stops
  need. The hold is recorded before the turn passes and needs no lock. Normal commands keep the
  blocking read. `TestAStopsAcknowledgementDoesNotWaitForTheStateLock`. Measured (state lock held
  6 s by a measuring hook, 14 jog starts held in their preparation, three E-stops 0.2 s apart,
  3 runs): the E-stops were written 2-57 ms after they were sent and all answered within 0.6 s,
  `acknowledged` unset; the jog starts were refused as overtaken.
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
    each outcome, and three rounds of fixes could not make that sound: a stop could disappear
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
- **Nothing reconnects once connected, by decision; the instance watch only stops.**
  `_connected` only ever goes from False to True. A watcher that reconnects (probe every 2 s,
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
    checks that in a child interpreter; CI runs the suite on Python 3.12 and 3.13. The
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
     every connect (`_connect`), before every command (inside the command lock, before the
     last `_reason_not_to_send`), and by the instance watch.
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
  (`_connected`, `_connection_generation`) first, and the connect happens only if that is
  still current and `close()` has not been called, checked in the same command-lock hold
  (every connect takes the command lock, so no other connect can come between). It waits for
  a command in progress, which takes seconds with a task that does not answer; the wait
  gives up when `close()` is called.
- `_reconnect(failed_connection)` is 1.0's RPC-side reconnect (GetStatus/StreamStatus call it
  when a held `poll()` raises `linuxcnc.error`, which per the above rarely if ever happens).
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
  abort (direct or through `_abort_if_disconnected`): GetStatus, WaitComplete and
  GetMachineConfig have it on their one `try`; ResolveFile has it on the inner `try` around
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
- **`serve()`'s signal handler only appends to a list**; the main thread polls it every
  `SHUTDOWN_POLL_INTERVAL` (0.2 s) and then stops the server in a `finally`, which also
  covers a failed `server.start()`. The handlers are installed before `create_server` is
  called (it can take as long as a probe), so a signal during startup is recorded: the
  server is created, started, and stopped on the loop's first pass. If `create_server`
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
the newest good read, the INI settings read beforehand (`_read_ini_settings`, outside every
lock, or None when the new status shows the machine in cycle) and the auto error mode decided
from them (`_auto_error_mode_for`), `_connection_generation += 1`, and the health listener
(`_set_connected`). A stop waits for a connect only for that. A failed attempt changes nothing and ends the helper it started; a successful one
ends the previous helper. A connect that cannot publish (closed, gone, snapshot changed) ends
its helper.

**WaitComplete**: waits on the latest command this server dispatched and **ignores
`request.serial`** (legacy semantics, same as 1.0.0; the serial is only echoed back). Do not
make it target a specific serial: that changes results for existing clients (after send A,
send B, a wait on A's serial must report B).
It does not call `linuxcnc.command().wait_complete()` and holds no lock while waiting. It
takes its target once, under the dispatch lock (`_latest_command_to_wait_on`, which never
waits for a status read), then loops: resolve the target under the dispatch lock, take the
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
   or a reconnect reset it): `RCS_DONE` immediately, whatever `state` is.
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
passes and follows the new command. A hard guarantee would need a connection token in the
response and the request (additive; not done). A generation change during a targeted wait returns `RCS_ERROR` ("Reconnected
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
- Every lock acquisition in WaitComplete goes through `_acquire_lock_until`: the connection
  check at the top (the same test as `_abort_if_disconnected`, done inline for this reason),
  taking the record, and each poll. If another RPC holds the lock past the deadline, or until
  the client has gone, the wait returns `RCS_EXEC` with an empty message, like any timeout, so
  it cannot overrun its timeout behind a slow lock holder. The first slice is always tried, so
  a free lock is still taken at or past the deadline and for an RPC that is already cancelled.

**Errors (`error_broker.py`)**: LinuxCNC's NML error channel is one queue and
`error_channel.poll()` removes what it returns; there is no peek. Verified on the 2.9 sim: a
second reader (same or other process) gets nothing after the first read, and re-posting is
impossible because `operator_message` enqueues a new message the server would read again. So
the server cannot hide its reading from the GUI; never claim it can.
- `ErrorBroker` is the **only** caller of `error_channel.poll()` (through
  `_poll_error_channel`, which takes the servicer lock). One daemon thread
  (`linuxcnc-error-reader`) reads, stamps each message with a sequence (from 1) and a
  read-time timestamp, keeps the newest `DEFAULT_ERROR_BUFFER_SIZE` (256) in a deque, and wakes
  subscribers through one `threading.Condition`.
- Modes (`--error-channel`, `error_channel_mode`): `on-demand` (reads only while
  `subscriber_count > 0`, which is 1.0's effect on the GUI), `always` (reads from the
  connect on), `off` (never reads; `StreamErrors` aborts `FAILED_PRECONDITION`), and `auto`
  (the default of `create_server`, `serve` and the CLI), which reads like `on-demand` or
  `always` as decided below. The explicit three behave exactly as before and never ask
  for `[DISPLAY]DISPLAY` (the connect still reads the INI values GetMachineConfig uses, see
  "INI settings").
- **Why the default reads on a machine without a GUI** (all measured on the 2.9.4 sim):
  LinuxCNC's error queue holds exactly 25 messages. With it full, the task waits 5.0 s for
  each further message (once per message: a soft-limit refusal is three messages, 15 s) and
  then drops it. During the wait the task reads no command from anyone: a jog stop sent
  0.7 s into a jog stopped the axis 4.61 in later instead of 0.11; an abort 1.5 s into an
  MDI move 4.65 in later instead of 0.13. Motion already queued continues, a program of
  short segments stood still for 5 s, and the status (position, echo) is frozen. A stalled
  send showed `acknowledged` false only sometimes (2 of 13). One reader taking one message
  ends a stall at once. Every GUI shipped with LinuxCNC reads the queue every 50-200 ms
  (axis, gmoccapy, gscreen, touchy, qtvcp, tklinuxcnc, read in their sources); `halui`
  never reads it, `linuxcncrsh` only when its client asks. Server modes on a headless
  machine: `on-demand` without a subscriber and `off` stall from the 26th error;
  `on-demand` with a subscriber and `always` had 0 stalls in 100 errors and under a flood
  of about 300 messages/s (sends waited up to 75 ms). With `always` on a machine *with* a
  GUI, the GUI received 19 of 100 messages. So neither old choice fits both machines:
  `on-demand` by default stalled every headless machine, `always` by default takes most
  popups from every GUI. Hence `auto`. Do not change the default back to `on-demand`
  without re-measuring a headless machine.
- **How `auto` decides** (`_auto_error_mode_for`, called by `_connect` before it holds
  anything, on the first connect and on every reconnect; the decision is applied in the lock
  hold that publishes the channels, and the reader polls under that lock, so it never reads a
  new channel under the old decision): take `[DISPLAY]DISPLAY` from the connection's INI
  settings (read in the one pass, see "INI settings"; `_read_display_setting`), take the first whitespace-
  separated word (LinuxCNC's launcher runs `$1` of the value and passes the rest as
  arguments, so `qtvcp qtdragon`, `gmoccapy -c x`), its basename, lower-cased
  (`display_program_name`). If it is in `DISPLAYS_THAT_READ_ERRORS` (`error_broker.py`:
  axis, profile_axis, gmoccapy, gscreen, touchy, qtvcp, tklinuxcnc, tkemc; profile_axis is
  a sample config's AXIS-under-profiler, tkemc is the launcher's alias of tklinuxcnc; and
  the third-party qtpyvcp, probe_basic, probe_basic_lathe, tnc, monokrom_mill,
  monokrom_plasma, flexgui, read in their public sources: QtPyVCP's default config loads
  its notifications plugin, which polls `error_channel()` every 200 ms, and Flex GUI polls
  it in its status update; `mdro` does not read it and is left out) the
  broker reads like `on-demand`, otherwise like `always` (`auto_mode_for_display`):
  `dummy`, `linuxcncrsh`, `halui`-only setups, custom programs, `headless`, an empty value,
  a missing section, an unreadable INI, a `find` that returns no string, no `ini_filename`. Nothing in it raises: a connect must not fail over the INI. The decision
  is logged at INFO in one line naming the value and the mode, plus "pass --error-channel
  on-demand if this display reads LinuxCNC's error messages itself" when it chose
  `always`.
- **Provisional `always` after a connect in cycle.** With no INI settings (the machine was in
  cycle at the connect) `auto` is decided as `always` and one WARNING line says it is for now,
  why, and that `--error-channel on-demand` avoids it. When the deferred read is made
  (`_refresh_ini_settings_if_due`) the mode is decided as usual, applied under the state lock
  only if the connection generation is unchanged, and logged with the usual INFO line. Why
  `always` and not `on-demand`: a machine with no reader of the error queue stalls on the 26th
  message and stops then land seconds late; a GUI losing some popups until the cycle ends is
  the smaller failure. `GetServerInfo.error_channel_mode` reports `always` meanwhile (what the
  reader does; no new string value, clients match on the documented set). A mid-cycle
  reconnect on a machine with a GUI therefore reads errors the GUI would have taken, by
  decision. Before the first connect the broker's `effective_mode` is `None` and it reads
  nothing, even with a subscriber (there is no channel). `ErrorBroker.decide_auto_mode`
  sets the effective mode under the broker's condition and notifies (the reader waits
  without a timeout); lock order servicer lock, then condition, as elsewhere.
- **The mode is checked again under the servicer lock right before every poll**
  (`_poll_error_channel` asks `ErrorBroker.may_read_now()`). The reader's own check is
  made without that lock, so a reader that passed it and then waited for the lock while a
  connect switched `auto` from always to on-demand would otherwise take one message with
  no subscriber (reproduced; `test_reader_waiting_for_the_lock_during_a_switch_to_on_demand_takes_nothing`).
- The servicer constructor and `ErrorBroker` keep `on-demand` as their default, so a
  directly constructed servicer (every unit test) never starts reading on its own; a test
  of `auto` passes it explicitly and sets `linuxcnc.ini(...).find` on the mocked module (a
  bare `MagicMock` answer is not a string and counts as "not recognised", i.e. `always`)
  before the servicer is built, since the constructor's connect makes the one read.
- `GetServerInfo.error_channel_mode` is `broker.effective_mode or broker.mode`: the mode
  the reader follows, `auto` while undecided. One attribute read, no lock. The mock reports
  `always` connected and `auto` disconnected.
- The e2e test `TestE2EErrorChannelWithoutAGui` (CI's sim runs `DISPLAY = headless` and the
  server in its default mode) sends 30 `M999` lines with no subscriber and requires each
  SendCommand + targeted WaitComplete under 2 s and `status.errors` filled; it skips (which
  CI counts as a failure, it is not in `TOLERATED_SKIP_REASONS`) if the server reports
  anything but `always`. It ends with a mode change so the task's `RCS_ERROR` from the last
  bad line does not reach later tests.
- `StreamErrors` only subscribes (`ErrorSubscription`, a context manager, so a closed generator
  unsubscribes). It sends the response headers right after subscribing, so clients can tell the
  subscription is live. `StreamErrorsRequest.replay_buffered` starts at the oldest buffered
  message. Every subscriber gets every message that is still in the buffer when it asks; a
  subscriber more than a buffer behind loses the overflow with no error, visible only as a jump
  in `sequence`.
- `LinuxCNCStatus.errors` is filled by `_poll_and_map_status` from `ErrorBroker.recent(
  STATUS_ERRORS_LIMIT)` (newest 20), in `GetStatus` and `StreamStatus`. It is empty when nothing
  has been read (`off`, `on-demand` with no stream so far, `auto` before its decision or
  when it chose `on-demand` and no stream was open).
- `read_available()` drains synchronously and is what unit tests drive; the thread loop only
  adds the mode gate, the 50 ms idle sleep and a 1 s backoff after a failed poll.
- **A read that timed out is not a message.** When LinuxCNC's task holds the error buffer's
  semaphore, `error_channel.poll()` waits the read timeout and returns
  `(-1, 'unrecognized error -1')` (`Error_poll` in `emcmodule.cc` hands on `NML::read()`'s
  -1 as the type), and the channel raises `Error buffer invalid` for good afterwards (the
  same `valid()` gate as the status). `_poll_error_channel` drops the -1 result
  (`_is_timed_out_error_read`; kind -1 is never a LinuxCNC message type) and replaces the
  channel like the status one (`_replace_error_channel`, same schedule and gate). The first
  poll of a new channel is destructive like any poll, so a message it reads is published, not
  discarded, and it is made only after the `may_read_now()` re-check under the lock: a
  replacement is read under the same mode decision (`auto` included) as any read, and in
  `on-demand` without a subscriber none is tried. With `always` (the `auto` result on a
  machine without a GUI) the reader thread comes every 50 ms while the channel is pending;
  each such pass is the schedule and semaphore check only, so the bound of rule 4 holds
  (measured: one new error channel per hold). Before this, the fake message reached StreamErrors and `status.errors`, and the
  10 s wait stalled the server (measured with a synthetic hold of the error semaphore;
  natural hits of it were 0 in every run: the task writes errors rarely).
- `LinuxCNCServiceServicer.close()` stops the reader thread.

**Security**: the server has no authentication or TLS. Docs tell users to bind to
`127.0.0.1` and use an SSH tunnel, or to run only on a trusted LAN (`docs/content/server.md`).

**Input Validation**: Handler methods validate indices and numbers before dispatching to
LinuxCNC. A failed check raises `ValueError`, which `SendCommand` returns as `RCS_ERROR`
with nothing sent.
- **Validate only what the operation forwards; never refuse a stop over an unused field.**
  Jog velocity is checked for continuous and incremental jogs and the increment for
  incremental ones, never for `JOG_STOP`. Spindle speed is checked for forward and reverse
  only, never for off. A client must always be able to stop.
- `_require_finite(name, value)` rejects NaN and infinity: jog velocity and increment, tool
  offset values, analog output value, both `set_limit` limits. Jog velocity keeps its sign
  (the direction).
- `_require_finite_and_not_negative(name, value)`: spindle speed (forward/reverse), feedrate,
  rapidrate and spindle override scales, maxvel. It tests finiteness first because NaN passes
  any comparison.
- `set_limit` checks both limits and `min_limit < max_limit` before the first of its two
  messages goes out, so a bad request sends neither. An infinite limit would switch the soft
  limit off.
- **Indices are checked before the first message of a multi-message handler.** `set_limit`
  validates its joint and `override_config` its spindle before sending anything, so a refused
  request leaves nothing dispatched (and no partial-dispatch record). `coolant` and
  `program_options` carry only booleans and have nothing to check. Within a handler the order
  is numbers, then index, then unknown enum value; `tests/mock_server.py` mirrors that order
  and the messages.
- `_validate_joint_index(index, is_joint)` refuses every negative index. For joints the bound
  is `stat.joints` (the real joint count) when that is a plain int between 1 and
  `len(stat.joint)`, otherwise `len(stat.joint)` (always 16 on LinuxCNC); for axes it is
  `len(stat.axis)`. The "all joints" -1 belongs to `home`/`unhome` alone, which skip the
  validator for it; `set_limit` and a joint jog with -1 are refused. Axis -1 keeps its own
  message ("axis index -1 is not valid").
- `_validate_spindle_index(index)` bounds the index by `stat.spindles` (the real spindle count)
  when that is a plain int between 1 and `len(stat.spindle)`, otherwise by `len(stat.spindle)`.
  `stat.spindle` always has 8 entries (measured on the 2.9 sim: one spindle configured, 8
  listed), the same trap as the 16 joint entries.
- Not checked: `digital_output`/`analog_output` `index` and `tool_offset` `tool_number` go to
  LinuxCNC as given.
- `_validate_nc_path(filename)` resolves paths relative to the NC files directory and rejects path traversal, null bytes, empty filenames and symlink loops (all as `ValueError`, so `INVALID_ARGUMENT`). Used by both `_handle_program_cmd` and the file management RPCs. A loop is caught two ways because Python versions differ: `Path.resolve()` raises `RuntimeError` up to 3.12, and from 3.13 returns a path that still contains the link, so the function also calls `os.stat` and checks for `ELOOP`.
- `_resolved_nc_files_dir()` resolves the directory itself for ListFiles, ResolveFile and GetMachineConfig and raises `OSError(ELOOP)` for a loop (or a link chain longer than the kernel follows) on every Python version: it turns the `RuntimeError` of Python <= 3.12 into that error, and also calls `os.stat` on the directory, because from 3.13 `resolve()` does not raise. Those RPCs report it as `INTERNAL`. ResolveFile calls it before `_validate_nc_path`, so a loop in the directory is not blamed on the file name. Upload/Read/Delete resolve the directory inside `_validate_nc_path`, where a directory loop is still `INVALID_ARGUMENT` naming the file. Left that way to keep `_validate_nc_path` raising only `ValueError`.
- MDI commands reject empty strings, null bytes and commands over `MAX_MDI_COMMAND_LENGTH` (10000 characters). The full command is logged at INFO after it is sent (and its `repr` at DEBUG on arrival).

**File Management RPCs**: `UploadFile`, `ListFiles`, `DeleteFile`, `ReadFile` and `ResolveFile` provide remote file
management for the NC files directory (`/home/linuxcnc/linuxcnc/nc_files` or `LINUXCNC_NC_FILES` env var).
All use `_validate_nc_path` for security. Upload, List, Delete and Read do not take the LinuxCNC
lock (no stat/command access); `ResolveFile` takes it for one status poll and needs LinuxCNC.
Upload limit: `UploadFile` aborts `INVALID_ARGUMENT` when `len(request.content)` exceeds
`MAX_UPLOAD_SIZE` (10 MiB). `content` is a proto `string`, so that counts characters, not bytes
(the error text and the log line say "characters"). The server's receive limit is `MAX_RECEIVE_MESSAGE_BYTES`
(`MAX_UPLOAD_SIZE` + 1 MiB); a larger request is rejected by gRPC with `RESOURCE_EXHAUSTED`
before the handler runs.
`UploadFile` never writes under the destination name. `_write_upload_temporary_file` writes
the content to `.linuxcnc-grpc-upload-<32 hex digits>.tmp` in the destination's directory
(`O_CREAT|O_EXCL|O_NOFOLLOW`, mode 0666 less the umask, which is what `write_text` gave;
when a file is replaced, `fchmod` to its permission bits), and the handler then publishes it:
- with `fail_if_exists`: `os.link(temporary, destination)`, which fails with
  `FileExistsError` if anything is there (a dangling link included), so of two concurrent
  uploads of one new name only one succeeds and the other gets `ALREADY_EXISTS`; then the
  temporary name is unlinked;
- without it: `os.replace(temporary, destination)`, an atomic rename that does not follow a
  link at the destination.
On any failure only the temporary file is removed (`_remove_upload_temporary_file`, in a
`finally`). The handler must never unlink the destination: by then the name may belong to
another request. Consequences: a reader never sees a partial upload; a failed upload leaves
the previous file intact; a replaced file is a new inode (same permission bits, but not the
owner, and other hard links keep the old content); an existing file the server cannot write
(`os.access(W_OK)`) is refused with `PermissionError` before writing, because a rename would
otherwise replace a read-only program that `write_text` could not touch; `overwritten` comes from one `os.stat`
before the write and is not atomic with the publish. If `os.link` fails with any other
`OSError` (no hard links on some network and FAT mounts) the upload is `INTERNAL` and
nothing is written: there is no other portable way to create a complete file only if the
name is free (exclusive create then rename can replace a file another request put there in
between), so do not add such a fallback. An existing directory as destination, or the NC
files directory itself (`.`), is refused (`IsADirectoryError`, so `INTERNAL` as before)
before the temporary file is created, since its directory would be outside the NC files
directory. No lock serialises uploads; the link and the rename are the only arbiters.
`ListFiles` skips names matching `_is_upload_temporary_name` before it stats them, so an
upload in progress or a file left by a killed server is not listed; leftovers are not
cleaned up automatically.
What happens if the final path component is swapped for a symlink after validation:
`ReadFile` does not follow it (`O_NOFOLLOW`); `UploadFile` does not follow it (rename
replaces the link, link refuses it); `DeleteFile`'s `unlink` removes the link, not its
target; `ListFiles` follows a directory swapped for a link. None of them is protected
against a hostile local user changing ancestor directories.

**INI settings (`IniSettings`, `_read_ini_values`, `_admitted_ini_read`, `machine_is_in_cycle`,
`_refresh_ini_settings_if_due`)**: the rule is **the INI file is read in one place, once per connection, and no read is started while the last status the server has shows the machine in cycle** (why: Thread Safety, the INI reader
holds the interpreter lock). Best effort, see Thread Safety for the accepted gap. The one
exception to "one place": the `NML_FILE` lookup (`nml_file.nml_files_named_in_ini`, at start
and at every connect, in cycle or not) reads the INI with plain Python I/O, which does not hold
the interpreter lock, so a hung file holds up only its thread.
- `_read_ini_values` is the only caller of `linuxcnc.ini` in the server. One pass reads every
  key the server uses: `machine_config.ini_keys_for(stat)` (the machine-wide keys, the three
  `JOINT_n` keys for each real joint and the two `AXIS_L` keys for each axis in `axis_mask`;
  only those, because each `find` rescans the file) and, in `auto` mode only,
  `[DISPLAY]DISPLAY`. The raw `find` answers go into a dict; the file object is dropped. Never
  raises: an unreadable file, a `find` that raises or a status without `ini_filename` (no open
  is attempted then) gives `IniSettings` with `reason_unreadable`. That is cached like a
  success and not retried until the next connection. `TestIniKeysFor` fails if
  `build_machine_config` asks for a key the list does not name. `IniSettings.keys_read` records
  what the pass asked for; when a later status needs a key it did not (joints or axes changed
  under the same file name), GetMachineConfig answers that call with `ini_readable = false`
  (`_ini_lookup_for_this_status`, one warning per servicer) rather than 0 with
  `ini_readable = true`. No re-read for that, by choice.
- The settings belong to one connection (`_ini_settings`, assigned in `_swap_in_connection`,
  None when not read) and to one `ini_filename`: `_current_ini_settings()` returns None when
  the status now names another file, and the next refresh reads that one.
- **In cycle** (`machine_is_in_cycle(stat)`, on a status already polled, never an extra read):
  `task_state == STATE_ON` and (`interp_state != INTERP_IDLE` or not `inpos` or
  `abs(current_vel) >= STOPPED_VELOCITY` (1e-6) or a real joint's `homing`), the examples' busy
  rule plus machine on plus homing (during homing's switch-settle delay the rest reads idle).
  `STATE_ESTOP`, `STATE_ESTOP_RESET` and `STATE_OFF` are not in cycle; any other task state, a
  missing one or one that is not a plain int counts as in cycle (so a status the task has not
  written yet, task state 0, defers the read); a busy value that cannot be read counts as busy.
  A paused program is in cycle (interpreter paused), so the deferred state can last as long as
  the pause.
- **One admission path** (`_admitted_ini_read(read_plan, wait, apply_result)`): the connect and
  reconnect (`_read_ini_for_a_connect`, waiting), the watch (not waiting) and GetMachineConfig
  (waiting, both via `_refresh_ini_settings_if_due`) all read through it. `_ini_read_serializer`
  allows one read at a time per servicer; once admitted, `read_plan()` runs under the state lock
  and decides again whether to read (a queued reconnect drops out here if closed, gone, or its
  snapshot is out of date, before any I/O), the read runs with no lock, and `apply_result`
  runs still inside the serializer. At the connect the result is applied by
  `_publish_connection`/`_swap_in_connection` (stop flag, gone, snapshot checked there); a
  deferred result is applied under the state lock and `_gone_lock` (a holder of the turn sets
  the gone reason under that lock alone) only if `_connection_generation` and the status's
  `ini_filename` are those it was read for and neither `close()` nor gone has happened, else
  dropped together with its `auto` decision (so a same-generation file name change cannot
  install the old file's decision). A connect waits for a deferred read in progress (at worst
  for the length of that read).
- The deferred read: `_refresh_ini_settings_if_due` is called with no lock held by the instance
  watch after each successful poll (every `LINUXCNC_INSTANCE_CHECK_INTERVAL`, 2 s) and by
  GetMachineConfig. Not by GetStatus/StreamStatus, by choice: the read freezes every thread
  whichever thread makes it, so triggering it from more places buys nothing but an earlier
  moment, and the watch (always running under `create_server`) looks every 2 s after the
  cycle's end. Consequence: a servicer built directly (no watch) stays on provisional
  `always` and refuses GetMachineConfig only until a GetMachineConfig call finds the machine
  out of cycle (that call reads). It takes `_ini_read_serializer` (the
  watch without waiting, GetMachineConfig waiting); its plan requires the servicer connected,
  not closed, not gone, the status channel not pending replacement, nothing cached for the
  current file and the newest status showing the machine not in cycle. The 2 s is when the
  server looks, not a deadline; a GetMachineConfig call can be what makes the first read.
- Residuals, accepted and documented (server.md, CHANGELOG Known issues): a cycle can start
  between the in-cycle check and the read, and that read then runs during the cycle and freezes
  the server for its length; there is no debounce and no controller-backed idle window.
- Tests: `tests/test_ini_settings.py` (predicate table with homing and unknown task states,
  open counts with a counting stand-in, the deferred read through the watch and
  GetMachineConfig, `TestOneAdmissionPath` with a reader whose opens block on an event: one
  read at a time across watch, GetMachineConfig and a reconnect, a queued reconnect dropping
  out, results dropped on a file name, generation, close or gone change; `TestIncompleteCache`;
  a deferred read finishing after `close()` or a newer connect, and an E-stop with the machine in cycle and a stand-in that would
  hold the interpreter lock for 2 s per open: zero opens across connect, GetMachineConfig,
  GetServerInfo, StreamStatus and the watch).

**GetMachineConfig**: `machine_config.py` builds `MachineConfig` from a polled `stat` plus the
connection's INI settings (`IniSettings.lookup`; no file is opened by the RPC). `ini_filename`
is read with `getattr(stat, "ini_filename", "")` in both the RPC and `build_machine_config` (a
status without it is tolerated), and an empty name ends as `ini_readable = false` like any file
that cannot be opened.
- With no settings for the current file, the RPC polls, calls `_refresh_ini_settings_if_due`
  outside the lock (which reads only if that poll shows the machine not in cycle), and polls and
  builds again. Still nothing: `FAILED_PRECONDITION`, `INI_NOT_READ_IN_CYCLE_MESSAGE`, trailing
  metadata `linuxcnc-grpc-reason: ini-not-read-in-cycle` (`REASON_INI_NOT_READ_IN_CYCLE`),
  aborted after the `try`. Refused rather than answered with `ini_readable = false`, by
  decision: a configuration silently missing its INI half misleads a client that plans motion
  from it, and `ini_readable = false` keeps meaning "the file could not be read". Once read,
  the RPC answers in cycle too.
- Status supplies limits, units, `axis_mask`, counts and `kinematics_type`; the INI supplies
  kinematics, coordinates, velocities, accelerations, home sequences and display hints.
- `stat.joint` always has 16 entries; only the first `stat.joints` are real, and only those
  are reported. The count is `real_entry_count` imported from the status mapper (see "Status
  mapper"), so GetMachineConfig lists exactly the joints GetStatus lists also when the count
  is zero, missing or not an int (then: the full list). `spindle_count` is the same rule
  applied to `stat.spindles` and `stat.spindle`, i.e. the number of spindles the status
  lists, not the raw `stat.spindles`. `machine_config.py` imports the mapper, never the
  service.
- Joint-to-axis mapping (`joint_axis_letters`) is only derived for `trivkins`: joint N drives
  letter N of `coordinates=` (default `XYZABCUVW`), letters may repeat (gantry). Any other
  module gives `joint_axis_mapping_known = false`. Do not guess a mapping for other kinematics.
- Extra joints get no letter. motmod's `num_extrajoints=` makes the **last** N joints extra
  joints: homed like any joint, not used by the kinematics, driven after homing by
  `joint.N.posthome-cmd` (motion(9); LinuxCNC's `sim/axis/extrajoints` samples). So only the
  first `joint_count - extra_joint_count(stat, joint_count)` joints are dealt letters; the
  extra joints keep their `JointConfig` with `axis_letter` empty and are in no
  `AxisConfig.joints`, while `joint_axis_mapping_known` stays true. Without this, default
  coordinates with four joints and one extra joint reported joint 3 as A. `extra_joint_count`
  reads `stat.num_extrajoints` with `getattr` and uses 0 unless it is a
  plain int from 0 to the joint count. No proto field was added: known mapping plus empty
  letter already says "drives no axis", and `TrajectoryStatus.num_extrajoints` has the count.
- A missing INI value is 0/empty (`home_sequence` is `optional`, since 0 is a real sequence).
  An INI file that can't be opened is not an error: `ini_readable = false`.
- INI values the proto cannot carry are treated like unparsable ones, with a warning in the
  log: `_ini_int` returns `None` (field left unset) for an integer outside int32, which would
  otherwise raise when assigned; `_ini_float` returns 0.0 for anything not finite (`nan`,
  `inf`, `1e999`, all of which `float()` accepts).
- Unit names are derived from `stat.linear_units`/`angular_units`, not from the INI strings
  (which may be `inch`, `mm`, `metric` or a number).

**GetServerInfo**: returns `ServerInfo` (`server_version`, `linuxcnc_connected`,
`linuxcnc_version`, `error_channel_mode`, see "Errors") and always answers, also while the
server is waiting for LinuxCNC.
- It takes **no lock** and makes **no LinuxCNC call** (no `_abort_if_disconnected`, no
  `stat.poll()`). With `--in-process-commands` a send that waits for a task that does not
  answer stalls the whole process anyway, but no lock of the servicer may ever make a client
  asking which server it has queue behind a command. Keep it that way; `TestGetServerInfo` in `tests/test_connection.py` holds the lock in another thread
  and counts polls.
- `_connected` is read without the lock: one attribute read, and an answer that is out of date
  for a moment is harmless. It is the servicer's state, the same one health reports, so it
  does not show a crashed LinuxCNC either. Once LinuxCNC has been declared gone
  (`_linuxcnc_gone_reason`, a second lock-free read) it reports false.
- `server_version` is `linuxcnc_grpc.__version__`, read on every call. `__init__.py` is the
  one place `sync-versions.sh` writes it; do not copy the string anywhere else.
  `linuxcnc_service.py` does `import linuxcnc_grpc`, which cannot cycle: `__init__.py` sets
  `__version__` before its imports and loads the server modules lazily.
- `linuxcnc_version` is the cached `linuxcnc.version` module attribute (`self._version`), so
  it is set before LinuxCNC is connected and says nothing about whether LinuxCNC is running.
  The servicer's placeholder `UNKNOWN_LINUXCNC_VERSION` (`"unknown"`), or anything that is not
  a string, is sent as an empty string. `LinuxCNCStatus.version` still sends the placeholder
  as it is (1.0 behaviour).
- A 1.0 server has no such RPC and answers `UNIMPLEMENTED` (measured with grpcio: details
  "Method not found!"). That is the documented way for a client to tell a 1.0 server from a
  later one.
- The mock reports `MOCK_SERVER_VERSION` (`0.0.0-mock`, deliberately not a release number, and
  repeated in the Go, Node and Rust tests) and `MOCK_LINUXCNC_VERSION`, which its status uses
  too.
- `stops_not_taken` (field 5) is `CommandScheduler.stops_not_taken`, a property computed from
  the hold's two lists on every read; GetServerInfo reads it once, without the scheduler's
  mutex or any other lock. The mock reports 0 (its LinuxCNC takes everything at once) and
  answers every stop like any command, `acknowledged` true.

**ReadFile**: returns `bytes` (not `string`, so chunk boundaries can split UTF-8 and non-UTF-8
files still read). One response carries at most `MAX_READ_CHUNK_BYTES` (1 MiB), which keeps it
under a client's default 4 MB receive limit; `max_bytes` of 0 or above the cap means the cap.
Clients page with `offset` until `end_of_file`. The file is opened with `O_NOFOLLOW` and must
be a regular file by `fstat` (the resolved path has no symlinks, so a link there means it was
swapped in after validation). The open also uses `O_NONBLOCK`, so a FIFO swapped in does not
block the open and is then refused by the regular-file check. If `os.fdopen` itself raises,
the descriptor is closed by the handler. Size and mtime come from
`os.fstat` on the open file, taken *after* the read, so `end_of_file` matches the bytes
returned. A second `fstat` taken before the read is compared with it: if size or
`st_mtime_ns` changed during the read, the RPC aborts `ABORTED` (the client starts again from
offset 0) rather than pair bytes of one version with the size and mtime of another. The
Node client delivers `modified_timestamp` in milliseconds (see "Node.js 64-bit integers"
below), so a Node client comparing it between chunks misses a same-size
rewrite within one millisecond; the server's own check is unaffected. Ancestor
directories are not protected against a hostile local user (see File Management RPCs for
what each RPC does and does not guard).
No lock, no LinuxCNC access. There is no total size cap, since only one chunk is read.

**ResolveFile**: resolves a name with `_validate_nc_path` and compares it with `stat.file`
(taking the lock for one poll). `exists` and `is_directory` come from one `os.stat`
(`_stat_if_exists`), so they cannot contradict each other when the path changes during
the call. `is_loaded_program` is true on equal resolved paths or `os.path.samestat` of
that same result and one stat of the loaded program (hard links); a loaded program that
is gone by then, or whose path is a symlink loop (`ELOOP` from the stat on Python >= 3.13,
where `resolve()` does not raise), is "not this file", not an error. A relative `stat.file` is resolved
against the server's working directory, which may not be LinuxCNC's (known limit).
`is_symlink` comes from `_name_follows_symlink`, which walks
the name component by component (a lexical comparison misses `link/../file`). It aborts `UNAVAILABLE` on `linuxcnc.error` rather
than report "not loaded" without knowing. `UploadFile` and `DeleteFile` act on the resolved
path, so deleting a symlinked name deletes the link's target (and uploading to it replaces
the target, the link stays); that is 1.0 behaviour, now
documented, and `ResolveFile` shows clients the target first. If the loaded program's path
cannot be resolved (`RuntimeError` from `resolve()` for a symlink loop, Python <= 3.12),
`is_loaded_program` is false and `loaded_program` is the path as LinuxCNC reported it.

**Status mapper (`linuxcnc_mapper.py`)**:
- **Only real joints and spindles are reported.** `stat.joint` always has 16 entries and
  `stat.spindle` always has 8 (measured on the 2.9 sim: 3 joints and 1 spindle configured, 16
  and 8 listed). `LinuxCNCStatus.joints` gets the first `stat.joints` of them and `spindles`
  the first `stat.spindles`; 1.0 sent all 16 and 8. `limits.limit_flags` and `limits.homed`
  (`stat.homed` is as long as `stat.joint`) are cut to the same joint count. `axes` is not
  touched (`axis_mask` says which are real), nor is `limits.misc_error`.
- The count rule is `real_entry_count(reported_count, listed_entry_count)`: the reported count
  is used when it is a plain `int` (not `bool`) with `0 < count < len(list)`; anything else
  (missing attribute, wrong type, 0, negative, larger than the list) means the whole list. It
  is the rule of `_validate_joint_index`/`_validate_spindle_index`, written out again in the
  mapper because the service imports the mapper. Change both together. `machine_config.py`
  imports `real_entry_count` itself.
- `limits.misc_error` is `list(stat.misc_error)`: LinuxCNC's own array, whose length is not
  the joint count. Do not pad or cut it to the joints (1.0 sent one zero per joint).
- A status shaped like LinuxCNC 2.8's (no `ini_filename`, `num_extrajoints`,
  `tool_from_pocket` or `misc_error`, and `id` for `motion_id`) still maps: each is read with
  `getattr` and a default (and `motion_id` falls back to `id`). That is tolerance kept in the
  mapper; the server does not support 2.8 (see "LinuxCNC version"). `tests/test_linuxcnc_mapper.py`
  builds a strict 2.8-shaped status (`status_shaped_like_linuxcnc_2_8`) that raises on any
  other missing attribute; a new attribute read must be checked against it.
- `tool.tool_table` leaves out entries with id 0 (as 1.0 did; keeping empty slots would
  change what existing clients receive), while `tool.pocket_prepped` is an index into
  LinuxCNC's own table. So each returned entry carries `ToolEntry.table_index`
  (`optional int32`, field 16): its index in `stat.tool_table` before filtering. A client
  finds the prepped tool by matching `pocket_prepped` against it. Measured on the 2.9 sim
  (`sim/axis`): the table came back as ids `[-1, 1, 2, 3, 99999, 4]` with indices 0..5 (slot 0
  is the spindle slot and holds id -1 when no tool is loaded, so nothing was filtered), and
  after `T4` `pocket_prepped` was 5, matching the entry with id 4. It is `optional` because 0
  is a real index and a 1.0 server sets nothing, and because an optional field is not a
  required property in ts-proto object literals. LinuxCNC's binding builds `stat.tool_table`
  with one entry per table index and skips none (read in `emcmodule.cc`), so
  the position in that tuple is the index. So an entry's id can be -1 (an empty slot; only
  id 0 is left out), and the proto comment and `api-reference.md` tell clients to ignore
  entries whose id is not positive. The e2e test
  `test_get_status_tool_table_entries_carry_their_table_index` requires a non-empty table,
  prepares a tool with MDI `T<n>` (one that is not prepared or loaded already, preferring an
  id that differs from its index) and requires exactly one entry with
  `table_index == pocket_prepped`, with id n.

**HAL service (`hal_service.py`, `hal_mapper.py`)**: read-only. `hal_mapper.py` does not
import `hal`; the service passes in what it read, so the mapper is testable without LinuxCNC.
- **Needs LinuxCNC 2.9.** The service lists everything with `hal.get_info_pins`,
  `get_info_signals` and `get_info_params`, which 2.8's `hal` module does not have.
  `HalServiceServicer()` checks for all three before it makes its component and raises
  `RuntimeError(HAL_NOT_SUPPORTED_MESSAGE)` without them; `create_server` always builds it, so
  that is how the server refuses 2.8 (see "LinuxCNC version").
- **Type numbers** come from the `hal` module (`read_hal_type_constants`; the newer names
  `HAL_BOOL`/`HAL_REAL`/`HAL_SINT`/`HAL_UINT` are tried first), with hal.h's numbers as the
  fallback: bit 1, float 2, s32 3, u32 4, **port 5**. HAL has no separate 64-bit type numbers
  in any version. Do not confuse these with the proto enum, where 5 and 6 are `HAL_S64` and
  `HAL_U64` and `HAL_PORT` is 7; 1.0 used the proto's numbers as HAL's and reported a port as
  a 64-bit integer. `HAL_S64`/`HAL_U64` are reported only for a value that does not fit 32
  bits (`_describe_integer`).
- LinuxCNC 2.9 gives no `TYPE` for parameters, and `TYPE`/`VALUE` of `None` for a port. A
  missing type is inferred from the value: an int up to 2147483647 is s32, above it u32.
  `describe_value` never makes a value up: a port, an unreadable value or an unknown type gets
  an empty `HalValue`.
- **`has_writer`** is `hal.pin_has_writer(name)`, asked pin by pin (`_read_pin_writers`).
  Each answer walks HAL's pin list, so a full status costs O(N^2) in the number of pins.
  `StreamStatus` therefore refreshes the answers only every `PIN_WRITERS_REFRESH_SECONDS`
  (2 s); `QueryPins` asks only for the matching pins. Do not go back to
  `direction == HAL_OUT`, which is what 1.0 reported.
- `HalPinInfo.signal` is always empty and `HalSignalInfo.readers` is always empty: the pin
  dicts carry no signal name.
- **Components are inferred** from pin and parameter names (the part before the last dot);
  the `hal` module has no component list. Only `name`, `pins` and `params` are known. `ready`,
  `type` and `pid` stay at the proto defaults and `id` is 0. Do not fill them with guesses
  (1.0 reported `ready = true`, `type = 1` for every component).
- **System flags** (`is_sim`, `is_rt`, `is_userspace`, `kernel_version`) are read once from
  the module (`read_hal_system_info`); `message_level` is `hal.get_msg_level()` read on every
  status, mapped through `MESSAGE_LEVELS`. A missing attribute leaves the proto default.
- A pin or parameter direction HAL does not report maps to `UNSPECIFIED`, not to a default.
- `map_each` leaves out (and logs) an item that cannot be mapped, so one odd item does not
  fail a whole listing. The loops that run before it are isolated per item the same way,
  because the constructor runs them for every listing: `_derive_components` (a pin or param
  whose name is not a string, e.g. `NAME: None`), `_build_signal_pin_map` and
  `declared_types` (a name that cannot be a dict key). The service's own per-item steps
  follow the same rule: the filtered `QueryPins`/`QuerySignals`/`QueryParams` match names in
  `_items_with_name_matching`, which leaves out and logs an item `fnmatch` cannot take (a
  name that is not a string, an item that is not a dict), and `_read_pin_writers` reads the
  name inside a `try`, so such a pin is skipped and logged (a pin HAL can no longer answer
  for is skipped without a log line, as before). `QueryComponents` filters the mapper's
  derived components through the same helper: a pin named by a tuple becomes a component
  whose name is that tuple.
- **`WatchValues`**: names are de-duplicated; more than `MAX_WATCHED_NAMES` (1000) is
  `INVALID_ARGUMENT`, as is a name that cannot be read at the start. A poll in which any name
  cannot be read counts as failed; after `MAX_CONSECUTIVE_POLL_ERRORS` (5) failed polls in a
  row the stream ends with `INTERNAL` naming the first item that failed in the last poll.
  `values_differ` treats two NaNs as equal (NaN != NaN would report a change on every poll).
  `StreamStatus` uses the same count of five.
- **`context.abort` is called once, outside the `try`**, in both streams (`abort_details` is
  set in the loop, the loop breaks, and the abort follows the `finally`). `abort` raises; an
  `except Exception` around it catches that and replaces the status with another one.
- **`SendCommand` answers only** `component_exists`, `component_ready` and `pin_has_writer`.
  `get_value` and the `query_*` commands return `success = false` naming their RPC
  (`DEDICATED_RPC_FOR_COMMAND`): the response has no field for a result, and 1.0 answered
  them `success = true` with nothing. Everything else is refused as a modification.
- `tests/mock_server.py` keeps fixed HAL values that a real server would not report (the
  comment at the top of its mock data lists them), because the client tests in four languages
  compare against `tests/fixtures/hal_status.json`.
- The mock's `WatchValues` mirrors the real one: no names, more than 1000 distinct names, or a
  name that is not one of its fixture pins, signals or params is `INVALID_ARGUMENT` (in that
  order), there is no initial batch, and a batch is sent only on a change. The mock's values
  never change, so an accepted stream sends nothing until the client goes away; tests see
  "accepted" as a client deadline passing (`DEADLINE_EXCEEDED`), not as a first batch. The
  mock knows 8 names, so "exactly 1000 names accepted" cannot be tested against it.
- In Node/TypeScript `s64_value`/`u64_value` are JavaScript numbers: exact up to 2^53, the
  nearest number beyond, never scaled (1.0 divided them by 1e6). See "Generating Protos".

**WebSocket bridge (`websocket_bridge.py`, `websocket_client.py`)**: an optional WebSocket
endpoint carrying the gRPC API for clients that cannot speak gRPC (web pages). Off unless
`--websocket-port` is given. User docs: `docs/content/websocket.md`. The wire contract is
the header of `proto/websocket.proto`; keep it, the docs and the code saying the same thing.
- **A proxy to the gRPC port, not a second front end to the servicers (by decision).** The
  bridge opens one gRPC channel to the server's own port and forwards raw bytes
  (`channel.unary_unary(method).future(...)` / `unary_stream(method)` with no serializers).
  It never calls a servicer. The servicers depend on real gRPC context behaviour: `abort`
  raises, the return value of `add_callback`, `send_initial_metadata` in StreamErrors,
  `set_code` in WatchValues. A proxy keeps all of it, needs no fake context, carries the
  health service, and works in front of `tests/mock_server.py` unchanged. The cost is one
  loopback hop per call. Do not add direct servicer dispatch. The channel sets
  `grpc.enable_http_proxy` 0: the target is this machine.
- `websocket_bridge.py` imports without `linuxcnc` or `hal`, so it does not import `server.py`
  or the services. `test_bridge_and_client_import_without_linuxcnc_or_the_server` checks it.
- **Envelope**: `proto/websocket.proto`, package `linuxcnc.websocket`. `ClientFrame{call_id,
  start | cancel}`, `ServerFrame{call_id, headers | message | end}`. `end` (`CallEnd`, a gRPC
  status code and message, and `reason`) is always the last frame of a call. `CallStart.timeout_ms` becomes
  the gRPC deadline, counted from the frame's arrival; 0 ends the call at once with
  `DEADLINE_EXCEEDED`. `websocket.proto` is generated for Python and Node only: it is not in
  the Go or Rust generation and not in `packages/rust/proto`.
- **`CallEnd.reason` (by decision a narrow field, not a metadata map)**: the value of the
  server's `linuxcnc-grpc-reason` trailing metadata (`not-connected`, `linuxcnc-gone`; see
  "Trailing metadata on not-connected"), so WebSocket clients can tell LinuxCNC's state from
  a transport failure as gRPC clients can. `_reason_of_finished_call` reads
  `grpc_call.trailing_metadata()` of a finished call that ended `UNAVAILABLE` (unary in
  `_unary_call_done`, streams at the end of `_forward_stream_messages`), takes only
  `REASON_METADATA_KEY` with a `str` value, and gives `""` on any failure, so reading it
  never changes how a call ends. Only `UNAVAILABLE` is read: a call the bridge cancels just as
  the server's `UNAVAILABLE` completes can end `CANCELLED` with the server's trailers recorded
  (reproduced with grpcio's completion handler). Everything the bridge ends itself (refusals, a waiting call
  cancelled or past its deadline, a connection that ended, a bridge failure) has `""`.
  `REASON_METADATA_KEY` is repeated in `websocket_bridge.py` (it imports no service);
  `TestReasonMetadata::test_metadata_key_matches_the_services` keeps it equal. A general
  metadata map was not added: no other metadata the server sets is meant for clients, and
  forwarding all of it would pass on whatever gRPC or a proxy adds.
  `TestReasonMetadata` (mock with `_linuxcnc_connected = False`) and the Node suite's
  "mock server waiting for LinuxCNC" (`tests/mock_server.py --disconnected`) check it.
- Methods are looked up in `build_method_table()`, built from the pb2 service descriptors
  (LinuxCNCService, HalService, `grpc.health.v1.Health`), which says unary or
  server-streaming: 23 methods (12 + 9 + Check and Watch). Client-streaming methods are left
  out. A new RPC is carried without a change in the bridge; the browser client needs a typed
  method added by hand (`browser/client.ts`). An unknown method ends the call with
  `UNIMPLEMENTED`. `test_method_table_lists_every_rpc_with_its_kind`.
- **Handshake**: subprotocol `WEBSOCKET_SUBPROTOCOL` (`linuxcnc-grpc.v1`), so the format can
  change under a new name. A missing or different subprotocol is refused by `websockets`
  with HTTP 400, a refused origin with HTTP 403 (both measured on websockets 15.0.1, 16.1.1
  and 17.4). `compression=None`. `open_timeout` is `OPEN_TIMEOUT_SECONDS` (5.0).
  `process_request` (`_refuse_handshake_when_full`) answers 503 over the connection limit.
- **Close codes** (`_read_frames`, `_start_call`, `_handle_connection`): text frame 1003
  (`binary frames only`), a frame that does not parse 1007 (`not a ClientFrame`), a
  `ClientFrame` with neither `start` nor `cancel` (an empty frame included) 1007, a `start`
  whose `call_id` is in use 1008, a message in more than `MAX_MESSAGE_FRAGMENTS` (64) plus one
  per `_MIN_AVERAGE_FRAGMENT_BYTES` (1024) fragments 1008 (`message in too many fragments`;
  `websockets` before 17.4 keeps every fragment of an unfinished message, empty ones
  included, so `_receive_message` reads with `recv_streaming` and counts), a message over
  `max_size` 1009 (from `websockets`), a connection not built on `QueuedWriteSocket` 1011
  (`unsupported websockets version`), server shutdown 1001 (`server shutting down`). A
  stalled client gets no close frame: its socket is shut down.
- **`headers` is sent for streams only**, after `grpc_call.initial_metadata()` returns, unless
  the call has already failed (then only `end`), or fails while the frame waits to be queued
  (the frame is dropped; see "Sending"). StreamErrors sends its metadata explicitly
  once subscribed. The other streams send it with their first message, so `headers` arrives
  just before that message (for WatchValues, with the first change). Unary calls send
  `message` and `end` only.
- **A `start` whose `call_id` is in flight closes the connection (1008) (by decision).**
  Answering on that id, as an `end` with `INVALID_ARGUMENT`, would give the client two `end`
  frames for one id and no way to tell which call each belongs to. A call id belongs to its
  call from the `start` until the call's `end` is in the send queue; both happen under
  `_BridgeConnection._state`, so a later call with the same id has all its frames after that
  `end` (`test_call_id_stays_taken_until_the_end_of_its_call_is_queued`). Both clients keep
  an id until its `end` arrives once the `start` may have reached the server, also after a
  local cancel, abort, timeout or stream overflow; a `start` that certainly did not (the
  browser client's held for the open, the Python client's not yet begun by its writer) is
  dropped and frees its id at once (see "Python client" below); `test_call_id_of_a_running_call_closes_the_connection` and the Node test "never
  start a call on the id of a call given up locally" pin the two sides.
- **One rule for the end of a connection, whoever ends it (by decision).** The client leaves
  (close frame or dropped TCP), the server shuts down, the client breaks the protocol, or the
  client takes no data: `_BridgeConnection.end()` sets `_ended` and `_ended_at` and cancels
  the streams; `serve()` then runs `_let_unary_calls_finish`, which waits until
  `_ended_at + peer_end_unary_grace_seconds` (`PEER_END_UNARY_GRACE_SECONDS`, 5.0) for the
  connection's unary calls: those handed to gRPC finish, and those waiting for a place are
  still handed on by the dispatcher if their turn comes in that time. `hand_on_waiting_call`
  checks the same bound under `_state` (`_unary_grace_is_over_locked`): a call it takes after
  that time is dropped (`CANCELLED` "WebSocket connection closed", unforwarded, place given
  back), even if the connection's thread has not dropped the others yet
  (`test_call_handed_on_after_the_time_after_the_end_is_not_forwarded`). Then it cancels the
  handed-on calls still running and drops (`_end_waiting_call`, never forwarded) the ones
  still waiting. `_read_frames` checks `_ended` after every message, so nothing read after
  that point starts a call. Reason: a `SendCommand` is handed to gRPC as it is read (it
  never waits), so a stop the client sent is already on its way when the connection ends,
  and cancelling it because the bridge (not the client) ended the connection would turn
  "stop, then a bad frame" into no stop. The bound keeps an endless WaitComplete from
  holding a worker for a client that is gone, and keeps a connection's backlog of waiting
  calls from running long after it left. A `cancel` read earlier still wins. Tests: `test_stop_followed_at_once_by_a_bad_frame_is_carried_out`,
  `test_start_before_a_bad_frame_runs_and_start_after_it_does_not`,
  `test_bad_frame_ends_the_streams_and_lets_unary_calls_finish`,
  `test_command_sent_just_before_leaving_is_forwarded` (40 departures, close frame and TCP
  drop), `test_frames_sent_after_the_bridge_began_closing_start_nothing`,
  `test_unary_call_of_a_client_that_left_is_cancelled_after_the_grace_time`,
  `test_cancel_frame_wins_over_the_grace_time`. A `cancel` can arrive after the call was
  carried out; `websocket.proto` and the docs say so.
- **Admission** (`_start_call`, under `_state`, in this order): `call_id` in flight (above),
  `timeout_ms` 0 (`DEADLINE_EXCEEDED` "timeout_ms is 0: the deadline passed when the call
  arrived, and it was not carried out"; handed to gRPC, a timeout of 0 would mean no
  deadline), unknown method (`UNIMPLEMENTED` "Unknown method: ..."), request size (`max_request_bytes(method)`: `MAX_COMMAND_REQUEST_BYTES`
  64 KiB for `SEND_COMMAND_METHOD`, the whole `max_message_bytes` for `UPLOAD_FILE_METHOD`,
  `MAX_REQUEST_BYTES` 256 KiB for the rest; the bounds come from the 10000-character MDI line
  and a 1000-name WatchValues of 127-character HAL names,
  `test_request_limits_fit_what_the_methods_carry`), then `MAX_COMMANDS_PER_CONNECTION` (256)
  for `SEND_COMMAND_METHOD` (`/linuxcnc.LinuxCNCService/SendCommand` only; HAL's
  `SendCommand` is an ordinary short call). A command at the cap is still forwarded when
  `_request_only_stops_things` (the request decoded with `linuxcnc_pb2`, then
  `stop_commands.only_stops_things`; a request that does not decode is not a stop) says it
  only stops something; it is counted like any command
  (`test_commands_have_a_limit_of_their_own_which_never_refuses_a_stop`). Then `MAX_STREAMS_PER_CONNECTION` (4) for a stream,
  then the bridge-wide counts in `WebSocketBridge.take_call_slot` (True: a place was taken),
  and last, for a short call that found no place, the two waiting limits
  (`_reason_not_to_wait_locked`). Every refusal after the unknown method is
  `RESOURCE_EXHAUSTED` with the limit in the message, and no refused request is forwarded.
  A cancel for an unknown id is ignored. The gRPC call is created inside the `_state` hold
  (neither line waits for the server), so whoever ends the connection finds it in
  `_calls_by_id`; a waiting call is entered there too.
  - The per-connection counts (`_stream_count`, `_command_count`) and the bridge-wide ones go
    down in `_finish_call`, when gRPC has finished the call, whether or not the client has
    read the answer: answers a client has not read never make the bridge refuse a stop
    (`test_stop_is_not_refused_because_earlier_answers_were_not_read`).
  - **`SendCommand` is outside both bridge-wide counts** (`take_call_slot` returns True at
    once for it), so no number of other calls, on this connection or others, can hold up or
    refuse a stop. Only its 256 per connection applies.
  - **Long-running calls** (every server stream, and WaitComplete): at most
    `max_long_running_calls` over all connections (`DEFAULT_MAX_LONG_RUNNING_CALLS` 6), and
    one more is refused with `long_running_limit_message()` ("Too many streams and
    WaitComplete calls through the WebSocket bridge (the limit is 6)"); it never waits,
    WaitComplete included. Each holds one of the gRPC server's workers for as long as it runs.
    One that ends `CANCELLED` or `DEADLINE_EXCEEDED` keeps its place for
    `LONG_RUNNING_SLOT_LINGER_SECONDS` (0.3) in `_lingering_slot_free_times`: the handler on
    the server holds its worker until it notices (the real server looks every 0.25 s at most,
    `STREAM_ERRORS_WAIT_INTERVAL`), and the channel does not say when that has happened.
    `test_long_running_slot_is_free_again_soon_after_its_call_was_cancelled`,
    `test_cancelled_streams_started_over_and_over_do_not_take_every_worker`.
  - **Deadlines count from the frame's arrival, once.** `_read_frames` takes `received_at`
    as soon as the whole message has been received, before it is decoded, and `_start_call`
    sets `_BridgedCall.deadline` (`received_at + timeout_ms`) for every call. Both hand-overs
    (the immediate one in `_start_call` and the dispatcher's) go through
    `_hand_call_to_grpc_locked`, which reads the clock, checks the grace cutoff
    (`_unary_grace_is_over_locked`) and the deadline, and creates the gRPC call with what is
    left, all in one `_state` hold. It never gives the place back; its caller does on a
    refusal. A call whose deadline passed before the immediate hand-over is refused `DEADLINE_EXCEEDED` ("The deadline passed before the
    WebSocket bridge could hand the call on; it was not carried out"), unforwarded, its
    place given back; a SendCommand too (it is the client's deadline, not a bridge count).
    No field means no deadline. `TestDeadlineCountsFromArrival` moves the bridge module's
    clock (`ClockAheadOfTime`) inside `take_call_slot` and in the frame decode, with the
    clock frozen, and checks the exact timeout handed to gRPC.
  - **Short calls** (everything else): at most `max_short_calls` in flight over all
    connections (`DEFAULT_MAX_SHORT_CALLS` 3, what `server.py` passes too). Each can hold a
    gRPC worker as long as a stream (a ReadFile or UploadFile on storage that does not
    answer), so with the 6 long-running calls they leave one of the 10 workers free for a
    SendCommand. Over the cap a short call waits (`add_waiting_call`) and is forwarded when a place
    frees. A new short call never takes a place while others wait (`take_call_slot` returns
    False whenever `_waiting_calls_by_connection` is not empty).
  - **Waiting calls** live in `WebSocketBridge._waiting_calls_by_connection`, an
    `OrderedDict` of one deque per connection: arrival order within a connection, and the
    connections take turns (`_next_waiting_call_locked` moves the served connection to the
    end). Thread `websocket-bridge-dispatcher` (`_dispatch_waiting_calls`) is the only place
    a waiting call is handed on (`hand_on_waiting_call`, with the time its deadline leaves);
    it also ends calls whose deadline passes while they wait, from a heap
    (`_waiting_call_deadlines`, pruned by `_drop_stale_deadlines_locked`), with
    `DEADLINE_EXCEEDED` "The deadline passed while the call waited in the WebSocket bridge;
    it was not carried out". A `cancel` ends a waiting call `CANCELLED` ("Cancelled while
    the call waited in the WebSocket bridge") without forwarding. `_BridgedCall.is_waiting`,
    read and written under the connection's `_state`, decides who deals with a call: the
    one that finds it True and sets it False (dispatcher, cancel, deadline, end of
    connection). `test_connections_take_turns_and_each_keeps_its_order`,
    `test_call_that_arrives_while_others_wait_does_not_go_ahead_of_them`,
    `test_deadline_that_passes_while_waiting_ends_the_call_unforwarded`,
    `test_cancel_frame_ends_a_waiting_call_unforwarded`,
    `test_calls_waiting_when_the_connection_ends_are_still_handed_on`,
    `test_calls_still_waiting_when_the_time_after_the_end_is_over_are_dropped`.
  - **Waiting limits, per connection**: `MAX_WAITING_CALLS_PER_CONNECTION` (64; "Too many
    calls of this connection are waiting in the WebSocket bridge (the limit is 64)") and
    `max_waiting_request_bytes`, the bytes of the waiting requests together, equal to
    `max_message_bytes` (11,535,360 as `server.py` wires it; "The requests of this
    connection that are waiting in the WebSocket bridge would take more than N bytes"). One
    request may always wait whatever its size, so an upload can wait. **Not bounded
    bridge-wide (by decision)**: measured 639 MB server RSS under an 18-connection upload flood,
    and 64 connections could hold about 740 MB waiting. A bridge-wide limit
    would be one more refusal a page has to handle, and the server has no authentication
    anyway, so anyone who can reach the port can do worse.
    `test_one_more_than_the_waiting_calls_a_connection_may_have_is_refused`,
    `test_waiting_requests_of_a_connection_are_bounded_in_bytes`.
  - The refusals that remain for these limits are sent `REFUSAL_DELAY_SECONDS` (0.05) late
    (the frame's `not_before`): the long-running cap and the two waiting limits, nothing
    else. A client that answers every refusal with a new call then cannot keep the process
    busy with refusals. The per-connection stream and command caps, the size checks, an
    unknown method and `timeout_ms` 0 are answered at once.
- **Reserved gRPC workers** (`server.py`): `GRPC_WORKER_THREADS` (10, also `create_server`'s
  `max_workers` default) minus `WORKERS_KEPT_FOR_SHORT_CALLS` (4) gives
  `WEBSOCKET_LONG_RUNNING_CALLS` (6); `WORKERS_KEPT_FOR_SHORT_CALLS` minus
  `WORKERS_KEPT_FREE_OF_BRIDGE_CALLS` (1) gives `WEBSOCKET_SHORT_CALLS` (3), so the calls the
  bridge counts (long-running and short, in flight) take at most 9 workers. That is not a
  guarantee for a stop: SendCommands and short calls given up on are not counted (see the
  known limits below). With 6 long and 6 short the counted calls alone could fill all 10:
  six streams and four ReadFiles blocked on storage made a stop time out unhandled. The bridge's defaults are the same numbers.
  `test_bridge_leaves_grpc_workers_free_for_short_calls` pins the numbers,
  `test_ten_waits_do_not_keep_a_stop_from_being_answered`,
  `test_send_command_is_answered_while_streams_and_waits_fill_the_bridge` and
  `test_stop_finds_a_worker_while_waits_and_slow_short_calls_fill_the_bridge` the effect. The
  mock uses the same numbers (`MOCK_WEBSOCKET_LONG_RUNNING_CALLS`, `MOCK_WEBSOCKET_SHORT_CALLS`).
- **No linger for short calls (by decision).** A cancelled or timed-out short call frees its
  place at once. `LONG_RUNNING_SLOT_LINGER_SECONDS` matches the 0.25 s a stream handler takes
  to notice a cancel; a unary handler never notices one, and either finishes in milliseconds
  or is stuck in I/O past any fixed time, so a linger would only delay the next call.
- **Known limit, measured:** the caps count only the bridge's own calls. Streams opened
  directly on the gRPC port take workers from the 4 kept free: 4 native StreamErrors plus 6
  WebSocket streams made a stop time out after 5 s on both transports. Documented in
  `websocket.md`, `server.md` and the changelog's Known issues; not fixed, because the bridge
  cannot see the server's other clients.
- **Known limits, from the code, not measured:** (1) SendCommand calls waiting for the
  command lock each hold a worker; while LinuxCNC takes long over one command (5 s for a task
  that does not answer), commands sent after it, through the bridge or natively, can take all
  10 workers and a later stop waits in gRPC's queue. A bridge-wide cap on non-stop commands
  could still hold up a stop sent among them (its request reaches gRPC behind them), so there
  is none: a stop must never be refused or held up by a bridge count. Native RPCs draw on the
  same pool too: with 6 long and 3 short bridge calls running, one native ReadFile stuck on
  storage takes the tenth worker. (2) A short call given up
  on (above) whose handler is stuck keeps its worker uncounted, so short calls started and
  given up again and again can take more than 3 workers. Both need accounting on the
  server's execution side. Documented in `websocket.md`, `server.md` and Known issues.
- **Health `Watch` through the bridge** is an ordinary stream for the bridge: it takes one of
  the bridge's long-running places, and on the server one of the health service's watcher
  places (see "Health service": at most 4, `UNIMPLEMENTED` beyond). The bridge's test
  backend (`running_grpc_backend` in `tests/test_websocket_bridge.py`) uses
  grpcio-health-checking's servicer in its blocking variant, because that library's default
  `Watch` can deadlock gRPC's event thread when watches are started and cancelled at once,
  which the random start/cancel test does.
- **Measured stop latency** (macOS, mock server, 20 stops sent during the flood; median /
  max), with 3 short calls: 18 connections each keeping 32 GetStatus going: 1 / 2 ms through
  the bridge, and 1 / 1 ms on the native gRPC port at the same time; 60 connections: 2 / 2 ms
  and 1 / 1 ms; 18 connections x 32 uploads of 300,000 characters: 2 / 3 ms and 1 / 3 ms
  (the mock has no UploadFile and answers UNIMPLEMENTED after receiving each). Throughput
  3,000 to 3,500 GetStatus/s and 1,850 uploads/s, none refused. The same script with 6
  short calls gave 3,600 GetStatus/s and 1,860 uploads/s (stops 4 / 5 ms and 2 / 3 ms), so
  the lower cap costs little. 32 uploads of 1,000,000 characters per connection exceed the
  waiting-bytes limit and are mostly refused; an earlier run at 6 with an upload size not
  recorded measured 18 / 20 ms and 9 / 13 ms.
  The same GetStatus floods made by native gRPC clients instead: 64 / 68 ms (18
  connections) and 212 / 218 ms (60). Why: only `max_short_calls` short calls reach the
  server at once, so a stop does not queue behind them; a native flood fills the server's
  queue ahead of it. Linux was not measured with
  calls waiting in the bridge.
- **Connections**: at most `max_connections` (`DEFAULT_MAX_CONNECTIONS`, 64). Over it, up to
  `REFUSED_HANDSHAKES_AT_ONCE` (8) are answered with HTTP 503 at once and any more are closed
  without an answer. Measured before a connection's first call: four file descriptors with
  websockets 17 (one with 16), so 64 connections stay far below the usual 1024
  (`test_bridge_limits_are_well_below_a_file_descriptor_limit`).
- **Accept loop**: the bridge uses `websockets`' `serve()` only to bind and to build the
  per-connection handler, and runs its own loop in thread `websocket-bridge`
  (`_accept_connections`): `serve_forever()` returns for good when `accept()` fails, and in
  websockets 16 keeps no record of the threads it starts. The listening socket is
  non-blocking (a client that connected and left before `accept()` must not block it) and a
  socket pair wakes the loop for `close()`. A failed accept (typically no descriptor left) is
  logged at most every `ACCEPT_FAILURE_LOG_INTERVAL_SECONDS` (30) and retried after
  `ACCEPT_RETRY_PAUSE_SECONDS` (0.5); `test_accepting_resumes_after_accept_fails`. The
  loop's selector is used only once both the listening socket and the wake socket are
  registered; a failed registration closes it and the next try builds a new one, so the loop
  always sees `close()` (`test_accepting_watches_both_sockets_after_a_registration_failed`).
  Accepted sockets are set blocking: on BSD and macOS they inherit the listening socket's mode.
- **`start()`** keeps what it acquires (channel, listening socket, wake pair, callable table,
  thread objects) in locals and closes all of it on any failure; the bridge owns it only once
  all of it exists (`test_start_that_fails_after_binding_closes_every_descriptor`). A failure
  while starting the two threads is undone by `_undo_partial_start`, which joins only threads
  that are alive. `Thread.start()` can be interrupted after it launched the thread, which then
  runs later; it is not waited for (its `ident` says nothing then). Instead the accept loop
  and the dispatcher end as soon as they are no longer `_accept_thread` /
  `_dispatcher_thread`, which the rollback clears in the same lock hold as the stop flags
  (`test_thread_launched_by_an_interrupted_start_ends_by_itself`). **start() and close() never
  run at the same time** (both hold `_close_lock` throughout), so whichever runs is the only
  one that closes the descriptors, a failed start's rollback included
  (`test_close_during_a_failed_start_waits_for_its_rollback`). The accepting thread rechecks
  `_accepting_stopped` and that it is still `_accept_thread` under `_lock` before it admits a
  connection, and closes the socket otherwise: it may have waited for the lock while start()
  was being undone (`test_connection_accepted_while_start_was_undone_gets_no_handler`). The
  same applies to
  `QueuedWriteSocket`: a failed or interrupted start of its writer stops the socket before
  the exception leaves the constructor, and a writer that runs late finds it stopped and
  ends without touching the socket.
- **Threads**: per connection `websocket-bridge-connection` (handshake, then `_read_frames`,
  which deals with every `start` at once and in order: hands it to gRPC, puts it among the
  waiting calls, or refuses it; it never sends or waits for the client), `websocket-bridge-sender` (`_send_queued_frames`, the only thread that sends on or
  closes the WebSocket, since either can wait for the closing handshake) and
  `websocket-bridge-writer` (`QueuedWriteSocket`), plus the two threads `websockets` runs.
  Bridge-wide, `websocket-bridge` (the accept loop), `websocket-bridge-dispatcher`
  (`_dispatch_waiting_calls`: hands on waiting short calls and ends those whose deadline
  passed; started in `start()`, stopped in `close()` after the connections have ended, since
  until then their waiting calls may still be handed on) and `websocket-bridge-stream_N`
  (`stream_threads`, as many as
  `max_long_running_calls`, so at most 6): a stream keeps its long-running place until its
  thread is done, so there are never more streams than threads. **No thread per unary
  call**: gRPC calls `_unary_call_done` from its done-callback, in a channel thread all calls
  share, so it must not wait. `test_a_connection_has_four_bridge_threads_however_many_calls_it_makes`.
- **Sending**: everything to send goes through `_frames_to_send`. Unary answers, refusals and
  the close (`_QueuedClose`) are queued without waiting. A stream's frame waits in
  `_queue_stream_frame` until the connection's queue is empty and no more than
  `send_buffer_bytes` (`SEND_BUFFER_BYTES`, 1 MiB) waits in the writer; gRPC flow control
  then holds the stream's server side back. The wait also ends when the gRPC call ends with
  a status other than OK (a `cancel`, the deadline, the end of the connection):
  `_stream_call_done`, the call's done-callback, sets `_BridgedCall.ended_with_an_error` and
  wakes both waits (`wait_for_room`'s `stop_waiting`, `wake_room_waiters`). The frame is
  dropped and the stream ends with the call's status, so a client that reads too slowly to
  keep up cannot keep a stream's id, thread and long-running place after its call is over.
  The streams of a connection take turns: one stream frame at a time is in transit
  (`_stream_frame_in_transit`), from the room check until the sender has handed it to the
  writer (or it is dropped), and the next stream frame waits for that under `_state`.
  Without it, several streams that found the queue empty passed the same room check, and
  their large frames together went over `max_unsent_bytes` and ended a client that was
  reading (`TestStreamFramesTakeTurns`).
  An OK end does not stop the wait: gRPC reports it only once every message has been read
  from the call, and those are all forwarded.
  `test_stream_waiting_for_a_client_that_is_behind_ends_at_a_cancel`,
  `..._ends_at_its_deadline`. `_finish_call` acts only for the call that is in
  `_calls_by_id` under its id, so a call is finished once: `ThreadPoolExecutor.submit()`
  queues the work before it starts a thread, and when that thread does not start, the
  work stays queued and a later thread runs it; `_forward_stream` then returns at once
  (`test_stream_whose_thread_did_not_start_is_not_forwarded_by_a_later_thread`).
  `max_unsent_bytes` = `send_buffer_bytes +
  max_message_bytes + UNWAITED_WRITE_BUFFER_BYTES` (1 MiB), about 13 MiB, is the writer's
  `max_pending_bytes`: more waiting ends the connection ("left more than N bytes waiting to
  be read"). `_end_if_too_much_is_queued` applies the same bound while the sender is held in
  a closing handshake.
- **Writes are queued (`QueuedWriteSocket`) so a client that does not read cannot stop the
  bridge reading it.** `websockets` (15, 16 and 17) holds the connection's protocol lock
  across `socket.sendall`, and the thread that processes received bytes needs the same lock.
  `connection_with_queued_writes` builds the `ServerConnection` on a `QueuedWriteSocket`,
  whose `sendall` only queues. One write path for every platform and for TLS: the real socket
  is non-blocking, the writer `send`s at most `_WRITE_CHUNK_BYTES` (16 KiB, one TLS record)
  and waits with poll (`_WRITER_POLL_SECONDS` 0.25) but tries a send every round, since a
  socket can take bytes before it is reported writable (Linux reports it at a third free).
  `SO_SNDLOWAT` is set to 1 where the system allows it (BSD, macOS; Linux refuses it).
  `recv` and `settimeout` are emulated on the non-blocking socket, so `websockets` sees a
  blocking socket with its timeout; a read waits at most `_READER_POLL_SECONDS` (1.0) at a
  time, because closing a descriptor does not wake a thread polling it. `_socket_use` is held
  for each single `recv` and `send`: a non-blocking TLS socket cannot be read and written at
  the same moment (measured: reads end with "EOF occurred in violation of protocol").
  `ENOBUFS`/`ENOMEM` (macOS on a busy loopback) are retried; after a peer-gone error later
  sends are dropped without an error, so `websockets` goes on reading what the peer sent
  before it left. A queued `SHUT_WR` keeps the half-close behind the close frame. `close()`
  joins the writer before closing the descriptor. This relies on `websockets` using the
  socket only through `recv`, `sendall`, `settimeout`, `shutdown`, `close` and its
  descriptor (true for 15.0.1, 16.1.1 and 17.4); `_handle_connection` refuses a connection
  not built on the wrapper. `TestQueuedWriteSocket`, `TestClientOverTls`.
- **Write tickets** (`WriteTicket`, `QueuedWriteSocket.ticketed_writes`, `withdraw`): for
  taking a frame back after it was handed to `websockets` but before any byte of it left.
  What a thread `sendall`s inside `ticketed_writes(ticket)` is queued under the ticket;
  `withdraw(ticket)` removes all of it or nothing, and returns False once the writer has
  taken the first entry (`transmission_begun`, set in the lock hold that takes it, because a
  TLS send that took nothing must be repeated with the same bytes) or if nothing was queued
  under it. A ticket's `expires_at`: the writer drops a frame it has not begun once the
  ticket has expired, as `withdraw` would. Relies on `websockets` calling `sendall` in the
  thread that called `send` (true of 15.0.1, 16.1.1 and 17.4). Used by the Python client
  for its `start` frames (expiry = the call's send deadline); the bridge does not use
  tickets. `wait_for_room(limit, timeout_seconds, stop_waiting=None)` waits until no more
  than `limit` bytes wait, for at most `timeout_seconds` (None: no limit), and returns
  False on a stopped writer, a timeout, or once `stop_waiting()` (asked under the writer's
  lock before each wait; whoever makes it true calls `wake_room_waiters()`) is true
  (`is_stopped` tells the first apart).
- **Slow and stalled clients**: a client that takes no byte for `write_stall_timeout_seconds`
  (`WRITE_STALL_TIMEOUT_SECONDS`, 30.0) while bytes wait is disconnected: `on_stall`
  (`_end_after_write_stall`) logs "took no data for 30.0 s" and ends the connection, and the
  socket is shut down. Slow is not stalled (`test_client_that_reads_slowly_is_not_disconnected`).
  The time is long because TCP shows a reader's progress only when the receiver announces
  room again, which it does only once a good part of its buffer is free. Measured on
  loopback over four minutes: steady readers at 8 kB/s and 30 kB/s kept their connection on
  Linux and macOS (a 30 kB/s reader showed no progress for up to 8 s at a time); 2 kB/s kept
  it on macOS and lost it after 30 s on Linux; 500 B/s lost it on both. Loopback segments
  are 16 to 64 kB, the hard case; real Ethernet and Wi-Fi were not measured. Keepalive pings
  (`websockets` defaults, 20 s interval, 20 s timeout) wait behind pending data, so a client
  more than about 20 s behind is probably closed with 1011 (reasoned, not measured). A stop
  is forwarded at once whatever the backlog
  (`test_stop_is_forwarded_while_the_client_does_not_read`), but its answer can queue behind
  it.
- **`close()`** is bounded and idempotent (`_close_lock`: a second caller returns when the
  first is done), and must not run on a connection's own thread. Order: set `_closing` (a
  connection finishing its handshake afterwards is closed with 1001), wake and join the accept
  thread, close the listening socket, the wake pair and the descriptors `websockets` opened
  for its unused `serve_forever`/`shutdown` (a pipe in 16, a socket pair in 17); shut down the
  sockets of threads still in the handshake; `end_and_close(1001)` every connection (streams
  cancelled at once, frees the gRPC server's workers; the sender sends the close), wait up to
  `CONNECTION_CLOSE_TIMEOUT_SECONDS` (2.0, also the `websockets` `close_timeout`) + 1 s for
  each to stop reading and shut down the socket of any that has not; then wait for each
  connection to finish, which includes the grace time for its unary calls (up to
  `peer_end_unary_grace_seconds` + `HANDLER_JOIN_TIMEOUT_SECONDS`), join the handler threads
  (`HANDLER_JOIN_TIMEOUT_SECONDS`, 5.0; an error is logged for one that does not end), stop
  and join the dispatcher (after the connections, since until each has ended its waiting
  calls may still be handed on), close the channel and shut the stream pool down. So
  close() waits up to 5 s for unary calls already handed on
  (`test_close_waits_for_a_command_that_was_handed_on`). `_close_finished` is set only once
  every step has run, and every step can run again, so a close() that was interrupted (a
  `KeyboardInterrupt` while it ends the connections) is taken up again by the next one. The
  dispatcher is told to stop in a `finally`, whatever was interrupted, and the descriptors
  are closed then only if the accept loop has ended (a later close() has to be able to wake
  it) (`test_close_interrupted_while_ending_connections_is_finished_by_the_next_close`).
  "Ended" is the loop's own `accepting_ended` event, set on its way out, never
  `is_alive()`: on CPython 3.12 a `join()` that is interrupted can leave `is_alive()` false
  while the thread still runs; close() waits for the event as well as joining
  (`test_close_interrupted_while_the_accepting_thread_still_runs_keeps_its_sockets`).
  `_close_listening_descriptors` clears each socket's field only after closing it, so an
  interrupted call is finished by the next; `_close_unused_library_descriptors` forgets a
  plain descriptor number before closing it (closing a number twice can close a file that
  got the number since), a socket object after
  (`test_close_interrupted_while_closing_the_descriptors_closes_every_one`).
- **Shutdown time**: normally up to about 5 s for the bridge (the grace time counts from
  `end_and_close`, so the closing handshakes run inside it) plus the server's own
  `SHUTDOWN_GRACE_PERIOD` (5). What the code bounds: 3 s for the closing handshakes
  (`CONNECTION_CLOSE_TIMEOUT_SECONDS` + 1), then `peer_end_unary_grace_seconds` +
  `HANDLER_JOIN_TIMEOUT_SECONDS` (10 s) for the connections to finish, then
  `HANDLER_JOIN_TIMEOUT_SECONDS` (5 s) for the handler threads; after `server.stop`,
  `SHUTDOWN_WAIT_TIMEOUT` (15 s). The dispatcher join, `channel.close()` and
  `stream_threads.shutdown(wait=True)` have no timeout (they end once the connections are
  gone and the channel is closed), so there is no stated total bound.
- **Sizes**: `max_size` and the loopback channel's send and receive limits are
  `MAX_RECEIVE_MESSAGE_BYTES` + `WEBSOCKET_ENVELOPE_BYTES` (1024), passed in by `server.py`.
  `WEBSOCKET_ENVELOPE_BYTES` is defined in both `server.py` and `websocket_bridge.py`, because
  `server.py` must import without `websockets`. `DEFAULT_MAX_MESSAGE_BYTES` in the bridge is
  the same sum written out. `test_bridge_sizes_agree_with_the_server`
  (`tests/test_server_options.py`) pins both. Change them together.
- **Origins: no list means no check (by decision).** The UI page is hosted elsewhere, so
  there is no single origin to default to. The bridge logs a warning at `start()` when it
  runs without a list. With `--websocket-origin` (`action="append"`, one origin per option),
  `websockets` compares each value with the `Origin` header as an exact string, and `None`
  is added to the list so a request with no `Origin` header (a non-browser client) is
  accepted. An empty list means no check. Because of the open default, `websocket.md`,
  `server.md` and the README state that any page in a browser that can reach the port can
  command the machine, and that binding to `127.0.0.1` does not stop a browser on the same
  machine. Keep those statements while the default stands.
- **Disconnecting does not stop motion.** A connection that ends has its streams cancelled,
  its received commands handed on (normally carried out; one still waiting for the server's
  command turn when the grace time ends is cancelled, and the server then refuses it unsent
  unless it only stops something) and its other received unary calls carried out if the
  bridge gets to them within the grace time (above); a jog or a running program carries on.
  No automatic stop on disconnect (see "No mode or teleop switching" for the reasoning). The
  docs tell UIs to send their own stop.
- **Listening address** (`_listen_address`): `::` or `[::]` listens on IPv6 with dual stack
  where available (as gRPC does), a bracketed or colon-containing host is IPv6, anything
  else is passed through.
- **Server wiring** (`server.py`): `--websocket-port` (unset = no bridge, 0 = a free port,
  logged), `--websocket-host` (default: the value of `--host`), `--websocket-origin`
  (repeatable). `serve()` has the matching keyword arguments `websocket_port`,
  `websocket_host`, `websocket_origins`.
  - `validate_websocket_options(port, websocket_port, websocket_host, websocket_origins)` runs
    first in both `main()` (a `ValueError` becomes `parser.error`, exit status 2) and
    `serve()` (raises before anything starts, so no servicer thread exists yet). It refuses a
    port outside 0-65535 (or not an int, or a bool), `--websocket-host` or
    `--websocket-origin` without `--websocket-port` (they would do nothing), a WebSocket port
    equal to `--port` unless both are 0, and an origin `_websocket_origin_problem` says can
    match no browser: not lower-case `scheme://host[:port]`, white space, a path, trailing
    slash, query or fragment, user info, the scheme's default port, or no host (so `null`
    and `*` are refused), and any origin not written the way a browser serializes it
    (the URL standard's host parser, `_canonical_origin_host`): an empty port (trailing
    colon), a port with leading zeros, a non-ASCII host (special schemes: the punycode form
    is suggested, from Python's IDNA 2003 codec, except for the four characters where that
    differs from the UTS #46 processing browsers use, `_IDNA_DEVIATION_CHARACTERS`), a
    percent-encoded host, an IPv6 address not in the URL standard's compressed form
    (`_url_standard_ipv6_text`; not Python's `compressed`, which keeps an embedded IPv4
    dotted), and, for special schemes only, a host that "ends in a number" but is not four
    decimal numbers (`127.1`, `0x7f.0.0.1`, leading-zero octal parts) or is no valid IPv4
    at all, and a host with a character the URL standard forbids in a host
    (`_FORBIDDEN_HOST_CHARACTERS`; for special schemes `_FORBIDDEN_DOMAIN_CHARACTERS`, and a
    backslash, which they read as `/`). Default ports are refused for http, https, ws, wss
    and ftp. Where there is one right form the message says `write <origin>`. The cases
    were checked against Node's `new URL(...).origin`; matching at the handshake stays an
    exact string compare. Messages name the flag. A missing `websockets`
    (`_load_websocket_bridge_class`, `RuntimeError` naming the extra, also before anything
    starts) and a port that cannot be bound exit 1.
  - `create_server` sets `server.bound_port` (the result of `add_insecure_port`), and
    `serve()` forwards to it when `port` is 0, so `--port 0` works with a WebSocket port.
  - `websocket_grpc_target(host, port)` lives in `websocket_bridge.py` (imported lazily by
    `serve()`, and used by the mock): a `--host` in `ALL_INTERFACES_HOSTS` (`""`, `0.0.0.0`,
    `::`, `[::]`) means `127.0.0.1:<port>`, an unbracketed IPv6 address is bracketed,
    anything else is `<host>:<port>`.
  - **Order in `serve()`**: the bridge is built and started after `server.start()`, inside
    the same `try` as the main loop, so a bridge that fails to start is closed and the server
    stopped by the same `finally`
    (`test_bridge_that_fails_to_start_is_closed_and_the_server_stopped`). In that `finally`
    the bridge is closed **first**: it cancels the streams it forwarded and waits (up to 5 s)
    for the unary calls it had handed on, so `server.stop` finds none of its calls left to
    wait out its grace period for. A failure of `websocket_bridge.close()` (an interrupt
    included) is kept and not raised until the server has stopped: main's stop sequence runs
    unchanged, `server.stop(grace=SHUTDOWN_GRACE_PERIOD)` (which `create_server`'s wrapper
    turns into health `NOT_SERVING` and `servicer.close()`, see "Starting without LinuxCNC")
    and the wait bounded by `SHUTDOWN_WAIT_TIMEOUT`; then the kept bridge failure is raised;
    the signal handlers are put back in the outer `finally` after all of that. **On the
    unrecoverable path** (the loop ended because `on_unrecoverable` reported) a bridge
    `Exception` is logged with `logger.exception` ("Closing the WebSocket bridge failed") and
    not kept, so `serve()` raises `UnrecoverableConnectionError`, which a supervisor needs
    to see; an interrupt (`KeyboardInterrupt`, a `BaseException` that is not an `Exception`)
    is still raised there
    (`test_unrecoverable_connection_wins_over_a_bridge_that_fails_to_close`). The signal handler still only records the signal
    (`test_signal_handler_still_only_records_the_signal`); the bridge is closed in the main
    thread, never in the handler. `test_bridge_starts_after_the_server_and_closes_before_it_stops`,
    `test_server_still_stops_when_closing_the_bridge_fails`.
- **`WebSocketBridge` keyword arguments**: `allowed_origins` (None or empty: no check),
  `max_message_bytes` (default `DEFAULT_MAX_MESSAGE_BYTES`), and `max_long_running_calls`,
  `max_short_calls`, `max_connections`, `write_stall_timeout_seconds`,
  `peer_end_unary_grace_seconds`, `open_timeout_seconds`, `send_buffer_bytes`, for each of
  which `None` means the module constant, read when the bridge is built (which is what tests
  monkeypatch). `bound_port` is the port after `start()`.
- **Optional extra**: `websocket` (`websockets>=15.0`), also in `dev`. 15.0 is the first
  release whose threaded server has keepalive pings (`ping_interval=20`, the default, is
  used). `uv.lock` resolves 16.1.1 for Python 3.10 and 17.4 for 3.11 and later (17 needs
  3.11). `make install` runs `uv sync --no-dev`, so on a LinuxCNC machine the extra needs
  `uv sync --no-dev --extra websocket`. Tested platforms: the whole Python suite ran on macOS
  and in Linux containers with Python 3.12 and websockets 17.4 and with Python 3.10 and
  16.1.1, and on macOS also with 15.0.1.
- **`uv.lock`** is main's lock with only the `websockets` entries added, plus the
  `resolution-markers` the two versions need and the extra's metadata. No other package
  moved and the lock stays at `revision = 2`. Plain `uv lock` adds the same entries but also
  rewrites `revision` (to 3 with uv 0.11.21, to 5 with 0.13.10, the version CI pins), so the
  file was edited to the result above. `uv lock --check` passes.
- **Python client** (`websocket_client.py`): `WebSocketClient(url, origin=None,
  open_timeout=10, max_message_bytes=DEFAULT_MAX_MESSAGE_BYTES,
  max_buffered_stream_messages=None, proxy=True)` over `websockets.sync.client` (passes
  `legacy=True` where the library knows it), a context manager. `wss://` works: the
  `QueuedWriteSocket` then wraps a TLS socket, and the certificate is checked against the
  default trust store (`TestClientOverTls` trusts a self-signed one through `SSL_CERT_FILE`).
  It writes through the same `QueuedWriteSocket` (thread `websocket-client-writer`, same
  stall timeout and limits), so a server that is slow to read never keeps it from reading;
  a stall gives `UNAVAILABLE` "the server took no data for 30.0 s". Threads:
  `websocket-client-reader` routes frames by `call_id` and never waits for a consumer;
  `websocket-client-sender` sends the `start` frames in order, each once
  `wait_for_room(SEND_BUFFER_BYTES, time left)` allows (no more than 1 MiB waiting in the
  writer), waiting at most the time left on that call's timeout (without a timeout, until
  there is room or the writer stops), so one call cannot hold up the next beyond its own
  deadline; `websocket-client-canceller` sends the cancels
  of dropped and overflowed streams, of interrupted calls and of calls given up at their
  local deadline, because a finalizer may run on any thread, the reader must not wait, and
  a caller must not wait either (a send can wait for a closing handshake the server holds
  open); `websocket-client-closer` runs the closing handshake. **The reader, sender and
  canceller deal with each item in a function of their own** (`_read_next_frame`,
  `_send_next_queued_start`, `_send_next_queued_cancel`, each doing its own `get()`/`recv()`),
  so an idle thread holds no reference to the last call, its encoded frame or its unread
  messages while it waits for the next (`test_dropped_stream_is_freed_once_its_end_arrives`).
  - Opening raises `websockets` exceptions or `OSError`, not `WebSocketRpcError`.
  - **A failed constructor leaves nothing behind.** Everything after the connection is built
    runs in one `try`; on any `BaseException` `_roll_back_construction` sets
    `_construction_failed`, puts `None` on both queues (made before the connection), closes
    every connection built (`_close_connection_being_built`), then joins each client thread
    that may have been launched, and stops the cancel queue. A connection is known from the
    start of its construction: the factory builds `_client_connection_recorded_in(list)`, a
    `ClientConnection` subclass that adds itself to the list before `super().__init__()`
    starts its receiving thread and sets `recv_events_has_begun` when that thread runs, so an
    interrupt right after the factory returned (or inside it) still finds it
    (`test_interrupt_right_after_the_connection_was_built_closes_it`). Each client thread is
    recorded in a `_WorkerStart` before its `start()`: an `Exception` from `start()` means not
    launched; an interrupt inside it means "may have been launched", so the rollback waits up
    to `WORKER_LAUNCH_WAIT_SECONDS` (1.0) for the thread's own `has_begun_to_run` event (set
    first thing in `_run_worker`) and joins it only then (the receiving thread likewise).
    **Known bound, not resolved:** nothing tells "interrupted before launch" from "launched
    but not yet running", so a thread that runs only after that wait is left behind when the
    constructor raises; it returns at once when it runs (`_construction_failed`), having
    touched nothing (`test_thread_that_runs_only_after_the_wait_does_no_work`; the window
    within the wait: `test_interrupt_after_launch_waits_for_a_thread_that_has_not_run_yet`,
    both with a gated worker). Not `thread.ident` or `is_alive()`, which do not tell an
    interrupted start apart. It cannot use `close()`, which starts a thread of its own.
    `TestFailedConstruction`, `TestInterruptedOpen`. The window inside the bridge's factory,
    between `QueuedWriteSocket` construction and its `try`, is the bridge module's.
  - **The cancel queue (`_CancelQueue`) keeps nothing once the canceller has ended.** The
    canceller calls `stop()` when it ends (so does the rollback): it sets a flag, then empties
    the queue; `put()` puts, then checks the flag and empties the queue if it is set, so a
    call given up after the shutdown sentinel was taken is not kept alive by the queue. No
    lock, since the stream finalizer puts too (`TestCancelAfterTheCancellerEnded`).
  - `close()` returns within about `CLOSE_TIMEOUT_SECONDS` (5.0): the closing handshake runs
    in `websocket-client-closer` with `CLOSE_HANDSHAKE_TIMEOUT_SECONDS` (2.0), and the socket
    is shut down if it has not returned by then (`TestCloseFallback`).
  - `WebSocketRpcError(code, details, reason="")` with a `grpc.StatusCode`; `reason` is
    `CallEnd.reason`, and errors the client makes itself have `""`. The final status of a
    call is a 3-tuple `(code, details, reason)` (`_PendingCall.finish`). Not a
    `grpc.RpcError` (no `code()`/`details()` methods; the docs say so), picklable through
    `__reduce__` (all three). A closed
    connection gives `UNAVAILABLE` with details from `_describe_close` (who closed it, the
    code and reason, or the cause of a lost connection), or the write stall.
  - `timeout_to_milliseconds`: `None` and infinity mean no deadline, NaN and negative raise
    `ValueError`, a non-number (a bool included) `TypeError`, otherwise rounded up to whole
    ms and clamped at `MAX_TIMEOUT_MILLISECONDS` (2^32 - 1, 49.7 days); the local deadlines
    are computed from the number sent, so a huge timeout never makes a wait no thread can
    do (`TestLargeTimeout`). With a timeout the call is given up locally
    `LOCAL_DEADLINE_MARGIN_SECONDS` (1.0) after it (`DEADLINE_EXCEEDED`, and the call is
    handed to the canceller, as `_abandon_call` does; `_give_up_locally` sends nothing in the
    caller's thread, `TestLocalDeadlineDuringAClosingHandshake`), so the server's own
    `DEADLINE_EXCEEDED` normally arrives first. The id stays taken
    until the server's `end`. `wait_for_headers` ends at the same local deadline and gives
    up the call the same way (`TestWaitForHeadersDeadline`).
  - **The timeout bounds the send.** `_start_call` queues the start for the sender and waits
    (`_wait_until_start_sent`) only until the send deadline (the call's start time plus the
    timeout sent). A start not handed over by then is withdrawn (`_withdraw_start`: its id is
    freed, the encoded frame dropped, the sender skips it) and the call raises
    `DEADLINE_EXCEEDED` "... Nothing was sent" from `call_unary` or `call_stream`.
    `timeout=0` always ends there (`test_zero_timeout_fails_with_nothing_sent`). A start
    handed over but still in the writer's queue when the timeout passes is taken back too:
    its `WriteTicket` expires at the send deadline, so the writer drops it, and
    `_deadline_reached` withdraws it (`_take_back_unsent_start`); the call ends
    `DEADLINE_EXCEEDED` "... Nothing was sent" and its id is freed. One whose transmission
    began is sent whole, and the server's own deadline answers it.
    `TestTimeoutBoundsTheSend`.
  - **Interrupts** (`_give_up_on_start`, `_hand_over_start`): a start not yet handed over is
    withdrawn and nothing is sent. One handed over is cancelled through `_send_cancel`,
    which first tries `_take_back_unsent_start`: if the writer has not begun on it, it is
    removed from the queue, nothing was sent and the id is freed. Otherwise it may have
    reached the server, so the call ends `CANCELLED` locally, keeps its id until its `end`
    or the end of the connection, and gets a cancel frame (by the sender right after the
    hand-over, `cancel_after_start`, or by the canceller). An interrupt inside
    `websockets`' `send` may leave the frame with `websockets`, which sends it with the next
    frame; `withdraw` cannot tell that from "never sent" (nothing was queued under the
    ticket), so that call keeps its id until the connection ends unless its `end` arrives.
    A cancel never goes out before its start.
    While a cancel frame is being handed over its id is not given to a new call
    (`_call_ids_with_cancel_on_its_way`), so a cancel cannot reach a newer call with the same
    id. `TestInterruptedSend`, `TestCancelReachesOnlyItsOwnCall`.
  - A request whose `ClientFrame` exceeds `max_message_bytes` fails locally with
    `RESOURCE_EXHAUSTED` and nothing is sent (the bridge would close the connection, 1009).
  - Streams buffer at most `DEFAULT_MAX_BUFFERED_STREAM_MESSAGES` (1024; client
    `max_buffered_stream_messages`, per call `max_buffered_messages`); one more ends the call
    locally with `RESOURCE_EXHAUSTED` after the kept messages and cancels it. A
    `WebSocketStream` that is garbage-collected before it ended cancels itself
    (`weakref.finalize`, `atexit = False`). Its finalizer, `_abandon_call` and a start given
    up after it was handed over (`_give_up_on_start`, `_hand_over_start`: no stream object
    exists then, `test_stream_interrupted_as_its_start_returns_lets_go_of_its_messages`) also let go
    of the kept messages at once (`let_go_of_unread_messages`: sets `reader_gone`, takes no
    lock; `deliver_message` checks `reader_gone` after appending, so a message added at the
    same moment is dropped too), also for a stream that had already ended (an overflowed
    one). An overflowed stream that is still being read keeps its backlog: overflow sets
    `abandoned`, not `reader_gone`. `TestDroppedStreamMemory`.
  - **A unary call must end OK with exactly one message**, as in the browser client.
    `_PendingCall(is_unary=True)` counts every message in `response_message_count` as it
    arrives, keeps the first and drops the rest, and never overflows; `call_unary` raises
    `INTERNAL` "A unary call ended with N response messages instead of one" for any count
    but one. A non-OK status wins over the count. `TestUnaryResponseCount` (messages
    buffered before the caller reads, and read one at a time).
  - `wait_for_headers(timeout)` returns `True` on
    headers, `False` on timeout or a normal end without headers, and raises the call's error
    if it failed before any headers.
  - `proxy=True` lets `websockets` follow the environment's proxy settings, except that a
    loopback URL (`localhost`, 127/8, `::1`; `_is_loopback_url`) connects directly, as a
    browser does; `None` never uses a proxy.
  - `call_unary`, `call_stream`; `LinuxCNCWebSocketStub`, `HalWebSocketStub` and
    `HealthWebSocketStub` are built from the service descriptors. Call ids count from 1 and
    wrap at `MAX_CALL_ID` (2^32 - 1), skipping ids in flight.
- **Browser client** (`packages/node/src/browser/client.ts`, exported through
  `browser/index.ts` with the browser `linuxcnc.ts` and `hal.ts`, but not the frame types of
  `websocket.ts`): `LinuxCNCWebSocketClient(url, { WebSocket?, maxBufferedStreamMessages? })`,
  global `WebSocket` by default, `binaryType = 'arraybuffer'` (a Blob is read asynchronously
  and could reorder frames). RPCs grouped as `client.linuxcnc.*` (12, `getServerInfo`
  included) and `client.hal.*` (9), lower camel case, written out by hand in the constructor
  and the two `*WebSocketMethods` interfaces: a new RPC needs a line in each and a test in
  `websocket.test.ts`. Requests as `DeepPartial` objects, options `{ timeoutMs, signal,
  maxBufferedMessages }` (`timeoutMs` a whole number 0..2^32-1, otherwise `RangeError`; only
  the server enforces it, the client has no timer). Unary calls return a `Promise`. Streams
  are `ServerStream` (async iterable, `cancel()`, `accepted`, and leaving the loop cancels).
  `callUnary`/`callStream` take a method name and bytes (for the health service).
  `opened()`, `close()` (code 1000), `isClosed`, `GrpcStatusCode`, `WebSocketRpcError`
  (`code` number, `details`, `reason`: `CallEnd.reason`, `''` by default and for errors the
  client makes itself). A call stays in `activeCalls`, and so keeps its id, until the
  server's `end` or the connection closes, whatever the caller did (abort, cancel, leaving
  the loop, buffer overflow, a message it could not decode); only a start still held for the
  open is dropped and frees its id at once. Start frames of calls made while the socket
  connects are held by call id and sent on open. Unread stream messages are bounded:
  `DEFAULT_MAX_BUFFERED_STREAM_MESSAGES` (1024), the client option `maxBufferedStreamMessages`
  or the call option `maxBufferedMessages`. One more cancels the call and fails the stream
  with `RESOURCE_EXHAUSTED` after the kept messages. No reconnect: after a close every call
  fails with `UNAVAILABLE`. A frame it cannot read closes the socket with 4000.
  A `send()` that throws (the flush at open, a start, a cancel) ends the connection
  (`sendFrame` returns the error, `failSend` calls `shutDown`): nothing more is sent, the
  socket is closed with 4001, `opened()` and every call fail `UNAVAILABLE` (the detail uses
  `describeThrownValue`, which never throws, even for a thrown `Object.create(null)`). The
  call whose start failed fails with the others inside `startCall`, before the method
  returns, so a cancel or abort right after cannot turn it into `CANCELLED`; `runUnary`
  registers no abort listener for a call already settled there, and no method throws. The
  call whose cancel failed is taken out of `activeCalls` first and not told (its caller
  reports `CANCELLED` or `RESOURCE_EXHAUSTED`).
  `ServerFrame`s are read by `decodeServerFrame` in `client.ts`, not the generated
  `ServerFrame.decode`: the last `kind` member on the wire wins and repeated `end` members
  merge field by field, as in Python; the generated decoder keeps every member and replaces
  an embedded message. It uses its own `StrictWireReader`, not bufbuild's `BinaryReader`
  (which truncates a length above 32 bits, skips a group without checking its closing field
  number, and lets generated code stop silently at a stray end-group tag). It refuses
  what protobuf parsers refuse: truncated or overlong varints, a tag above 32 bits, field 0,
  wire types 6 and 7, an end-group tag outside its group or for another field, a length
  beyond the data, invalid UTF-8 in `status_message` or `reason`. Each embedded `end`/`headers`
  occurrence is parsed on its own before it is merged. A refused frame takes the
  unreadable-frame path (close 4000). `oneof=unions` was not used: it would change the
  frame types and still not merge. Tests:
  `src/__tests__/websocket-send-and-decode.test.ts` (hand-built bytes, checked against
  Python's `WhichOneof`).
  `package.json` `exports` has `./browser`, and the `.` entry is unchanged. No released
  version has `./browser` yet.
- **Browser codegen** (`packages/node/src/browser/`): see "Generating Protos".
- **Mock server** (`tests/mock_server.py --websocket-port PORT`): starts the same bridge in
  front of the mock and prints `WEBSOCKET_READY:<port>` after `READY:<port>`, so the Python
  and Node tests share one fixture. Both lines carry the port actually bound, so `--port 0
  --websocket-port 0` works; the bridge's target is `websocket_grpc_target(--host, bound
  port)`, and its limits are `MOCK_WEBSOCKET_LONG_RUNNING_CALLS` and
  `MOCK_WEBSOCKET_SHORT_CALLS` (6 and 3, derived as in the server).
  `packages/node/src/__tests__/websocket.test.ts` starts it with `--host 127.0.0.1 --port 0
  --websocket-port 0`. Its signal handler only appends to a list and the main thread polls
  it every `SHUTDOWN_POLL_INTERVAL` (0.05 s), then closes the bridge and calls
  `server.stop(grace=5).wait()` in a `finally`, as `serve()` does. Stopping the server inside
  the handler can deadlock (see "`serve()`'s signal handler only appends to a list").
- **e2e**: `TestE2EWebSocketBridge` in `tests/test_e2e.py` (six tests, listed in
  `docs/content/e2e-testing.md`) runs against the real server started by `e2e.yml` with
  `--websocket-port "$E2E_WEBSOCKET_PORT"` (8080); the tests read `E2E_WEBSOCKET_URL`, kept in
  step with the port in the workflow's `env`. Its `websocket_client` fixture depends on the
  gRPC stub, so without a server the tests skip like the rest, and with the server up but no
  bridge they fail rather than skip.
  - **Same LinuxCNC, checked before anything changes**: the session-scoped autouse
    fixture `e2e_addresses_are_paired` fails the whole run (every test, before any
    machine change) when a selected test uses `websocket_client` and only one of
    `E2E_GRPC_TARGET` / `E2E_WEBSOCKET_URL` is set. Then for each WebSocket test the
    `websocket_client` fixture runs `prove_the_connection_reaches_this_linuxcnc` on the
    connection the test will use (`machine_on` requests `websocket_client` first):
    StreamErrors over that WebSocket connection, an operator message with random text
    over gRPC, and the text must arrive within 10 s. One error channel per LinuxCNC, so
    this ties the connection to the LinuxCNC itself; a file round trip (tried first) only
    proved a shared NC files directory. Needs the error channel on (`on-demand`, what
    `e2e.yml` uses, or `always`); it relies on LinuxCNC taking an operator message in
    E-stop (not measured). After cancelling the stream it sleeps
    `LONG_RUNNING_SLOT_LINGER_SECONDS` + 0.2 s, because the cancelled stream holds a
    bridge long-running place that long and the fast mock run of the class otherwise hit
    the cap of 6 in the E-stop test. `e2e.yml` sets both variables.
  - **The E-stop test's overlap**: the long WaitComplete is started with
    `websocket_client.call_stream` (it returns once the start frame is with the
    connection; the bridge's method table still treats the call as unary, so the answer
    is its one message), then a 0.5 s targeted probe wait on the same dwell, on the same
    connection, must answer `RCS_EXEC` after its whole timeout, and after the E-stop the
    long wait must answer `RCS_DONE`/`RCS_ERROR` after the E-stop was sent. The server's
    handler for the long wait starting is inferred from ordering, not observed; the
    docstring says so.
- **Freezing LinuxCNC's task (`TestE2EUnresponsiveTask`)** signals only the process in
  `E2E_LINUXCNC_TASK_PID` with the start time in `E2E_LINUXCNC_TASK_START_TIME` (field 22
  of `/proc/<pid>/stat`), which `e2e.yml` sets from `pgrep -x milltask` after LinuxCNC is
  ready, and only when `E2E_GRPC_TARGET` is exactly one literal loopback endpoint
  (`grpc_target_is_loopback`: `localhost`, `127.x.x.x`, `[::1]` with a port, optionally
  `dns:///`, `ipv4:`, `ipv6:`; no lookup, no address lists). `SignalTarget` only signals
  through a pidfd: without one (`PidfdUnavailable`) the test skips rather than use
  `os.kill`, which could reach a process that reused the pid. After the pidfd is open the
  start time, the name, being the only `milltask` and the server's INI are checked.
  Otherwise it skips, and that skip is not in `TOLERATED_SKIP_REASONS`, so CI fails if the
  variables are lost. Do not go back to finding the process by name and INI path alone:
  those are the same on another machine, and a loopback target can be a tunnel.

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
detection untouched, the fake error dropped, the fallback and the child processes' file. The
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
against LinuxCNC's fixed arrays) and answers a refused stop `STOP_NOT_WRITTEN`.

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

## Development Setup

Requires [uv](https://docs.astral.sh/uv/) for Python dependency management:

```bash
make setup       # Install all dev + build deps (creates .venv)
make test        # Run tests
make test-cov    # Run tests with coverage report
make lint        # Check Python syntax
```

All Python commands use `uv run` to execute within the managed `.venv`.
On a LinuxCNC machine, use `make install` which creates the venv with
`--system-site-packages` so the `linuxcnc` Python module is accessible.

## Generating Protos

```bash
make proto         # Python only (default)
make proto-go      # Python + Go
make proto-rust    # Python + Rust
make proto-node    # Python + Node.js/TypeScript
make proto-all     # All languages
```

**Go prerequisites:**
```bash
go install google.golang.org/protobuf/cmd/protoc-gen-go@latest
go install google.golang.org/grpc/cmd/protoc-gen-go-grpc@latest
```

**Rust prerequisites:**
```bash
cargo install protoc-gen-prost protoc-gen-tonic
```

**Node.js/TypeScript prerequisites:**
```bash
cd packages/node && npm install
# or globally: npm install -g ts-proto
```

**Node.js browser files (second ts-proto run)**: the generated `linuxcnc.ts` and `hal.ts`
import `makeGenericClientConstructor` from `@grpc/grpc-js` at runtime, so they cannot be
bundled for a browser. `generate-protos.sh --node` therefore runs ts-proto a second time with
`outputServices=false` on `linuxcnc.proto`, `hal.proto` and `websocket.proto`, into
`packages/node/src/browser/`. Every other option (`esModuleInterop=true`,
`exportCommonSymbols=false`) must stay the same as in the first run, so both sets of codecs
encode and decode alike. `websocket.proto` is generated only in this run.

**Node.js 64-bit integers (post-processing in `generate-protos.sh`)**: ts-proto's
`longToNumber` throws beyond +-2^53, and every int64/uint64 field is a `number` in the
published TypeScript types. The script's last Node step (an inline Python program) rewrites
the generated files:
- **Timestamps are scaled to milliseconds, values are not.** Fields named `timestamp` or
  ending in `Timestamp` (`timestamp`, `modifiedTimestamp`) decode through `timestampToNumber`,
  which divides a value beyond the safe range by 1e6 and passes a smaller one through. That
  is exactly what 1.0 did and clients rely on it (`new Date(status.timestamp)`). Every other
  64-bit field (`HalValue.s64Value`/`u64Value`, `ErrorMessage.sequence`, `sizeBytes`,
  `offset`, `totalSizeBytes`) decodes through `longToNumber`, now a plain `Number(...)`: the
  nearest number, never scaled. 1.0 scaled those too, which made a large HAL value wrong by a
  factor of a million.
- A new int64 time field must be named `timestamp` or `*_timestamp`, or the pattern
  (`TIMESTAMP_FIELD_DECODE`) extended; otherwise it arrives in nanoseconds, inexact.
- Only decoding is patched. Encoding, `fromJSON` and `toJSON` never scaled anything. Encoding
  a number above the int64/uint64 maximum throws (a decoded value near the maximum rounds up
  to 2^63 or 2^64); the HAL service is read-only, so no client has to send one.
- **Do not change the TypeScript type of these fields before 2.0.** Exact 64-bit values need
  `bigint` or `string` (ts-proto's `forceLong`), which changes the type of every int64
  field and breaks every TypeScript user.
- The step is a no-op on an already patched file (it also runs without `--node`) and exits
  with an error on a file it does not recognise.
- It runs on five files: `src/linuxcnc.ts`, `src/hal.ts`, `src/browser/linuxcnc.ts`,
  `src/browser/hal.ts` and `src/browser/websocket.ts`, so both entry points decode alike.
  Every file must have `longToNumber`, as generated or patched, except
  `browser/websocket.ts` (`FILE_WITHOUT_SIXTY_FOUR_BIT_FIELDS`): its frame messages have no
  64-bit field. That file is accepted only if it has no `longToNumber`, no
  `timestampToNumber` and no 64-bit read (`.int64(`, `.uint64(`, `.sint64(`, `.fixed64(`,
  `.sfixed64(`), and defines the `ClientFrame` and `ServerFrame` codecs, so an empty or
  unrelated file under that name fails. A file that already has the patched helpers must
  also decode at least one timestamp field with `timestampToNumber`.
- `packages/node/src/__tests__/int64.test.ts` pins the decoding: values unscaled, timestamps
  in milliseconds.

## Generated Code Locations

All generated code is **committed** so users don't need protoc:

- **Python**: `packages/python/linuxcnc_pb/` (re-exported via `src/linuxcnc_grpc/_generated/` for backwards compatibility)
- **Go**: `packages/go/*.pb.go` (package `pb`; `go.mod` and the `client.go` wrapper, package `linuxcnc`, which re-exports these types, are at the repo root)
- **Rust**: Generated at build time via `build.rs` (proto files in `packages/rust/proto/`)
- **Node.js**: `packages/node/src/linuxcnc.ts`, `packages/node/src/hal.ts` (with the gRPC
  service code), and `packages/node/src/browser/linuxcnc.ts`, `hal.ts`, `websocket.ts` (messages
  only, for `linuxcnc-grpc/browser`). `browser/client.ts` and `browser/index.ts` are written by
  hand.
- **Python** also gets `websocket_pb2.py` (no `_grpc` file: `websocket.proto` has no service).

## Package READMEs

`packages/node/README.md` and `packages/rust/README.md` are **auto-generated** from the root `README.md`
by `scripts/generate-package-readmes.sh` (or `make readme`). These are what npm and crates.io display on
their package pages. CI checks they are up-to-date via the `readme-check` job.

The root `README.md` uses absolute GitHub URLs for all links so it renders correctly on PyPI and pkg.go.dev.

## Client Installation

### Python
```bash
pip install linuxcnc-grpc
```

### Go
```bash
go get github.com/dougcalobrisi/linuxcnc-grpc
```

```go
import linuxcnc "github.com/dougcalobrisi/linuxcnc-grpc"
```

### Node.js/TypeScript
```bash
npm install linuxcnc-grpc
```

```typescript
import { LinuxCNCServiceClient, GetStatusRequest } from 'linuxcnc-grpc';
```

### Rust
```toml
[dependencies]
linuxcnc-grpc = "1.0"
```

```rust
use linuxcnc_grpc::linuxcnc::linux_cnc_service_client::LinuxCncServiceClient;
```

## Scripts

All automation scripts are in the `scripts/` directory:

| Script | Purpose |
|--------|---------|
| `generate-protos.sh` | Generate protobuf code for all languages. `--node` runs ts-proto twice: with the gRPC service code into `packages/node/src/`, and without it into `packages/node/src/browser/` |
| `generate-package-readmes.sh` | Generate package READMEs for npm/crates.io from root README |
| `build-python.sh` | Build Python wheel and sdist |
| `build-node.sh` | Build Node.js/TypeScript package |
| `build-rust.sh` | Build Rust crate |
| `build-all.sh` | Build all packages |
| `publish-python.sh` | Publish to PyPI |
| `publish-node.sh` | Publish to npm |
| `publish-rust.sh` | Publish to crates.io |
| `publish-all.sh` | Publish all packages (with confirmation). Refuses a working tree with uncommitted changes unless given `--allow-dirty`; with `--tag`, checks an existing local or remote tag first and creates the tag only if every package was published |
| `sync-versions.sh` | Synchronize version across all packages, the example projects and doc examples |
| `common.sh` | Shared helper functions sourced by other scripts |
| `wait-for-linuxcnc.py` | Poll LinuxCNC readiness (used by e2e CI). Each attempt, and the initial `import linuxcnc` check, runs in a child process with a timeout; `--timeout` covers the whole run |

### Building Packages

```bash
make build-all     # Build all packages
make build-python  # Build Python only
make build-node    # Build Node.js only
make build-rust    # Build Rust only
```

### Publishing Packages

```bash
make publish-all      # Publish all (with confirmation)
make publish-dry-run  # Test publish without uploading
```

### Version Management

```bash
make sync-version VERSION=0.6.0           # Stable release
make sync-version VERSION=0.6.0-beta.1    # Pre-release (also accepts 0.6.0b1)
./scripts/sync-versions.sh 0.6.0 --commit --tag  # With git commit and tag
```

Pre-release versions are automatically converted per ecosystem:
- **Python (PEP 440)**: `0.6.0b1`, `0.6.0a1`, `0.6.0rc1`
- **npm/Rust (semver)**: `0.6.0-beta.1`, `0.6.0-alpha.1`, `0.6.0-rc.1`

Either format can be passed as input; the script converts to the correct format for each package.

The script also auto-discovers and updates Rust dependency version strings (major.minor) in all `.md` files containing `linuxcnc-grpc = "X.Y"`.

It also sets the versions of the example projects (`examples/rust/Cargo.toml`,
`examples/node/package.json`) and re-locks `examples/node/package-lock.json` and the Cargo
lock files.

Lock files: in `uv.lock` the script edits only the project's own version entry (no re-resolve,
so no dependency moves) and then runs `uv lock --check`. A lock file that cannot be updated is
reported, the script exits non-zero, and no commit or tag is made. Do not put `uv lock
--upgrade` back: a newer `uv` re-resolves every dependency, and a new `grpcio-tools` changes
the generated Python code and fails CI's proto check.

`--tag` requires `--commit`: a tag made without the commit would point at the commit before
the bump.

## CI/CD

GitHub Actions workflows:

- **ci.yml**: Runs on push/PR - tests all languages, checks proto freshness, checks package README freshness
- **e2e.yml**: Runs on push/PR - e2e tests against a real LinuxCNC simulator (builds from source on Ubuntu 24.04). The tests skip themselves when the server cannot be reached and pytest counts that as success, so a step after the run reads the JUnit report and fails the job if no test passed or any test was skipped for a reason not listed in `TOLERATED_SKIP_REASONS` The LinuxCNC build cache key includes `LINUXCNC_COMMIT` as well as the tag and platform, and the "Verify LinuxCNC commit" step compares the checkout's `git rev-parse HEAD` with it on every run, restored or freshly cloned; change `LINUXCNC_VERSION` and `LINUXCNC_COMMIT` together.
- **release.yml**: Unified release workflow (manual dispatch) - publishes to PyPI, npm, and crates.io
- **version-bump.yml**: Creates a version bump PR (manual dispatch) - updates all package versions via `sync-versions.sh`

Actions in all workflows are pinned to commit SHAs, with the version in a trailing comment
(`uses: owner/action@<sha> # vX.Y.Z`). Update the SHA and the comment together.

### CI Job Structure

```
proto-check ─────────────────────────────────────────────────────┐
readme-check                                                     │
lint ──► test-python ──► test-node ──► examples-node            │
                     ├──► test-rust ──► examples-rust           │
                     └──► test-go ───► examples-go              │
                     └──► examples-python                       │
```

### CI Caching Strategy

The CI workflow uses aggressive caching to minimize build times:

| Cache | Key | Jobs |
|-------|-----|------|
| protoc binary | `protoc-{VERSION}-linux-x86_64-sha256-{PROTOC_SHA256}` | proto-check, test-rust, examples-rust |
| pip packages | `pyproject.toml` hash | All jobs with Python |
| npm packages | `package-lock.json` hash | test-node, examples-node |
| Go modules | Built-in (setup-go@v5) | test-go, examples-go |
| Cargo (Rust) | `Swatinem/rust-cache` with `shared-key: rust-ci` | test-rust, examples-rust |
| Cargo bin plugins | `cargo-bin-proto-plugins-{OS}-prost-{VERSION}-tonic-{VERSION}-v2` | proto-check |

The protoc download is checked against `PROTOC_SHA256`, which is also part of the cache key.
`PROTOC_SHA256` must change together with `PROTOC_VERSION`, in both `ci.yml` and `release.yml`.

The stream examples run under `timeout 5` and never end by themselves, so exit status 124
(stopped by the timeout) is the only result that passes. Any other status fails the job,
including 0: an example that stops early without an error has still lost its stream.

### Dependency updates

Dependabot only watches `github-actions`. Security updates of the other ecosystems are done by
hand, one package at a time (`uv lock --upgrade-package <name>`, `npm update <name>`,
`cargo update -p <name> --precise <version>`), never a full re-resolve: `grpcio-tools`,
`protobuf` (Python) and `ts-proto` decide what the generated code looks like, and CI's proto
check fails if it changes. Run the generator afterwards and check nothing generated changed.
- `@grpc/grpc-js` is held to one minor series with `~` on purpose: 1.14.x crashed with the
  ts-proto client ("Incorrect arguments passed"). Test the client against the mock server
  before moving to a new series.
- Go is at `go 1.25.0` in `go.mod` and `examples/go/go.mod`. CI's `test-go` job runs on 1.25
  (the declared minimum) and on the current stable Go; the proto check and the examples job
  use 1.25.
  `google.golang.org/grpc` 1.81 and newer and `golang.org/x/net` 0.51 and newer need Go 1.25,
  and every grpc release with the security fixes of 2026 is newer than that, so the minimum
  was raised from 1.24. The `go` line is what users must have: raise it only when a
  dependency demands it, together with CI's `go-version` (three places in `ci.yml`), the
  changelog (Upgrade notes), `examples/go/README.md` and `docs/content/getting-started.md`.
  No `toolchain` line.
- Update Go modules with `go get <module>@<version>` then `go mod tidy`, in the root and in
  `examples/go`, never `go get -u`. grpc is at the latest patch of the lowest minor series
  that fixes every advisory (1.83.2; an advisory's later ranges are not shown in a Dependabot
  alert, so check `gh api "/advisories?ecosystem=go&affects=<module>@<version>"`).
  `protoc-gen-go` and `protoc-gen-go-grpc` are pinned in `ci.yml` and are separate from the
  runtime versions in `go.mod`, so a runtime update does not change the generated Go code.
- `examples/node/package-lock.json` only records the link to `packages/node` and its ranges;
  the versions are in `packages/node/package-lock.json`.

### Changelog

`CHANGELOG.md` at the repo root is the release notes. Every user-visible change adds an entry
under `## Unreleased` in the same commit as the change (sections: Added, Changed, Upgrade
notes, Deprecated, Fixed, Documentation, and where needed Known issues and Maintainer
tooling). The version bump commit renames `## Unreleased` to
the version. The WebSocket bridge ships after 1.1.0, so its entries are in a
`## 1.2.0` section of their own above `## Unreleased`; they stay there when `## Unreleased`
becomes 1.1.0. The protos carry no version of their own (packages are plain `linuxcnc` and
`hal`, and renaming them would change every RPC path): the package version is the API version.
Additive proto changes are a minor bump; anything wire-incompatible is a major one.

### Releasing

1. Update versions: `make sync-version VERSION=x.y.z`
   - If the script reports a lock file it could not update, fix that first (see Version
     Management); nothing has been committed at that point.
   - Rename `## Unreleased` in `CHANGELOG.md` to the version.
2. Commit and push to main
3. Go to GitHub Actions > Release > Run workflow
   - `dry_run`: Test without publishing
   - `create_tag`: Create git tag and GitHub Release after publish
   - `resume_partial_release`: leave false. Set it to true only when re-running a release
     that failed part-way, on the same commit (see below)

The GitHub Release body comes from `CHANGELOG.md`: the `create-release` job copies the section
whose heading is exactly `## <version>` (up to the next `## ` heading) and appends the package
links. If there is no such section, the body is the package links plus GitHub's generated
notes. So the heading must be renamed from `## Unreleased` before the release is run.

The release workflow:
- Validates version consistency across all packages (normalizes PEP 440 vs semver)
- Runs full CI suite before publishing
- Verifies build artifacts match expected versions before uploading
- Publishes Python, Node.js, and Rust in parallel
- Auto-detects npm `--tag` for pre-release versions (beta, alpha, rc)
- Publishes npm packages with `--provenance` for supply chain attestation
- Marks GitHub Releases as pre-release when version contains a pre-release suffix
- Creates git tag and GitHub Release after all succeed
- Runs one release at a time (`concurrency: release`; a second run waits)
- Asks the remote for the tag before publishing anything: a tag that points at another commit
  stops the run, one that points at this commit is accepted
- Fails if a registry already has the version, unless the run was started with the input
  `resume_partial_release: true` (default false). Only then is an already-published version
  skipped (PyPI `skip-existing`, an `npm view` check, the crates.io index). Use it only to
  re-run a failed release on the same commit as the failed run: on any other commit the skip
  would let the release be tagged at a commit the published packages were not built from

Authentication (all use OIDC trusted publishing):
- `pypi` environment: OIDC via `pypa/gh-action-pypi-publish`
- `npm` environment: OIDC trusted publishing (configured on npmjs.com, requires npm >= 11.5.1)
- `crates` environment: OIDC via `rust-lang/crates-io-auth-action` (configured on crates.io)

## Documentation

User-facing documentation is a Hugo static site in the `docs/` directory, deployed to GitHub Pages.

**Published site:** https://doug.sh/docs/linuxcnc-grpc/

| Document | Description |
|----------|-------------|
| [docs/content/_index.md](docs/content/_index.md) | Documentation index and overview |
| [docs/content/getting-started.md](docs/content/getting-started.md) | Installation and quickstart |
| [docs/content/server-setup.md](docs/content/server-setup.md) | Installing and starting the server |
| [docs/content/server.md](docs/content/server.md) | Server configuration and setup |
| [docs/content/api-reference.md](docs/content/api-reference.md) | Complete API documentation |
| [docs/content/examples.md](docs/content/examples.md) | Examples guide and walkthroughs |
| [docs/content/tutorial.md](docs/content/tutorial.md) | Step-by-step tutorial |
| [docs/content/e2e-testing.md](docs/content/e2e-testing.md) | E2E testing with LinuxCNC simulator |
| [docs/content/websocket.md](docs/content/websocket.md) | WebSocket bridge: install, flags, frame protocol, limits, clients, security |
| [docs/content/using-with-claude.md](docs/content/using-with-claude.md) | linuxcnc-mcp, an MCP server built on this API |

### Local docs development

```bash
make docs-serve    # Downloads theme + starts live-reload server at localhost:1313
make docs-build    # Production build to docs/public/
```

The Hugo theme (hugo-book) is downloaded at build time and gitignored. The GitHub Actions workflow (`.github/workflows/docs.yml`) builds and deploys on push to main when `docs/**` changes.
