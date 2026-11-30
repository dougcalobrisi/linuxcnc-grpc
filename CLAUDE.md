# LinuxCNC gRPC - Development Notes

## Project Setup

Repository: `dougcalobrisi/linuxcnc-grpc`

## Project Structure

```
/                              # Go module at repo root
├── .claude/rules/             # Detailed dev notes, loaded by path (see below)
├── go.mod                     # module github.com/dougcalobrisi/linuxcnc-grpc
├── CHANGELOG.md               # Release notes (see Changelog below)
├── proto/                     # Proto source files (canonical location)
│   ├── linuxcnc.proto
│   ├── hal.proto
│   └── websocket.proto        # WebSocket bridge frames (Python and Node only)
├── src/linuxcnc_grpc/         # Python package (PyPI: linuxcnc-grpc)
│   ├── __init__.py            # __version__ (sync-versions.sh writes it), GRPC_ENABLE_FORK_SUPPORT=false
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
│   │   ├── src/browser/       # Message-only codegen + WebSocket client (`linuxcnc-grpc/browser`)
│   │   └── src/__tests__/     # client.test.ts (against the mock), int64.test.ts, websocket*.test.ts (browser client)
│   └── rust/                  # Rust crate (linuxcnc-grpc)
│       ├── Cargo.toml
│       ├── proto/             # Proto files (copied for crate packaging)
│       ├── src/               # Rust source (uses tonic for codegen)
│       └── tests/             # integration_test.rs (against the mock)
├── client.go                  # Go gRPC client wrapper
├── client_test.go             # Go client tests
├── scripts/                   # Build, publish, and utility scripts
│   ├── common.sh              # Shared helper functions sourced by the other scripts
│   ├── generate-protos.sh     # Generate proto code for all languages
│   ├── generate-package-readmes.sh  # Package READMEs for npm/crates.io from README.md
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
│   ├── test_linuxcnc_instance.py  # The /proc readers, with made-up /proc content
│   ├── test_stop_priority.py  # Stops first in the servicer: refusals, the hold, answers, no status read on a stop's way
│   ├── test_command_scheduler.py  # The command scheduler on its own
│   ├── test_call_budget.py    # The worker budget, the long-lived call cap, the command pool router
│   ├── test_status_stall.py   # Status/error buffer held by a stopped task: NML copy, replacement, RPCs
│   ├── test_examples_syntax.py  # The Python examples compile
│   ├── command_stand_in.py    # linuxcnc.command() stand-in for handler call assertions
│   ├── fixtures/              # hal_status.json, linuxcnc_status.json (client tests), linuxcnc_stock.nml (LinuxCNC 2.9.4's stock NML file, unchanged), stop_command_vectors.json (the stop list, shared with the browser client's tests)
│   ├── helper_stand_in/       # Stand-in linuxcnc module for the helper processes tests start
│   ├── test_file_read_resolve.py  # ReadFile, ResolveFile
│   ├── test_machine_config.py # GetMachineConfig
│   ├── test_ini_settings.py   # The one INI read per connection, not started in cycle
│   ├── test_websocket_bridge.py  # WebSocket bridge, driven by the Python client
│   ├── test_websocket_client.py  # Python WebSocket client against a scripted server
│   ├── test_stop_command_vectors.py  # only_stops_things against the shared stop vectors
│   ├── test_server_options.py # CLI flags, bridge wiring and shutdown order
│   ├── mock_server.py         # Mock gRPC server for integration tests
│   └── conftest.py            # Shared fixtures
├── docs/                      # Hugo documentation site
│   ├── hugo.toml              # Hugo configuration
│   ├── README.md              # Docs development guide
│   └── content/               # Markdown documentation pages
│       ├── _index.md          # Documentation index
│       ├── getting-started.md # Installation and quickstart
│       ├── server-setup.md    # Install and start the server
│       ├── server.md          # Server configuration
│       ├── api-reference.md   # Complete API documentation
│       ├── examples.md        # Examples guide
│       ├── tutorial.md        # Step-by-step tutorial
│       ├── e2e-testing.md     # E2E testing guide
│       ├── websocket.md       # WebSocket bridge: flags, frames, clients, security
│       └── using-with-claude.md  # The linuxcnc-mcp server built on this API
└── examples/                  # Multi-language client examples
    ├── python/                # Python examples
    ├── go/                    # Go examples (in cmd/ subdirectories)
    ├── node/                  # Node.js/TypeScript examples
    └── rust/                  # Rust examples (cargo binaries)
```

Examples exist in Python, Go, Node and Rust: `get_status`, `stream_status`, `jog_axis`,
`mdi_command`, `hal_query`, `upload_file` (Python and Node also `websocket_status`). The
rules for them are in `.claude/rules/examples.md`.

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

## Detailed notes: `.claude/rules/`

Most of this file's former content lives in `.claude/rules/*.md`. It was moved there
unchanged and has been edited there since; the rule files are now the place to change it. Each file
has `paths:` frontmatter, so Claude Code loads it only when a matching file is read or
edited. Read the file yourself before changing anything in its area if it has not loaded.
A reference like `see "Command helper process"` names a section title listed here.

| File | Sections | Governs |
|------|----------|---------|
| `examples.md` | Examples list, motion example rules, `websocket_status` | `examples/` |
| `server-concurrency.md` | Thread Safety, Streaming waits | all server modules |
| `health-service.md` | Health service | `health_service.py`, `server.py` |
| `commands.md` | Command Dispatch, Spindle commands, No mode or teleop switching, Deprecated `AutoCommand`, Command Response Semantics, Command Identification (`linuxcnc_serial`), A command LinuxCNC did not take, Latest Dispatch Tracking, LinuxCNC version | `linuxcnc_service.py`, `linuxcnc.proto` |
| `command-helper.md` | Command helper process (protocol, lifecycle, helper lost, serial baseline, `acknowledged`, `not_sent`, rule 0, reason metadata) | `command_helper*.py`, `linuxcnc_service.py`, `__init__.py` |
| `stops-first.md` | Stops first: the measured facts, the turn scheduler, the hold after a stop, stop answers, `stops_not_taken`, the command pool and the worker budget (`call_budget.py`), the stops-first e2e tests | `command_scheduler.py`, `call_budget.py`, `command_helper*.py`, `linuxcnc_service.py`, `server.py` |
| `status-stall.md` | A task stopped while it holds a buffer (the semaphore mechanism, the private NML copy and its read timeouts, `--status-read-timeout`, `status-unreadable`, replacing the status and error channels) | `nml_file.py`, `linuxcnc_instance.py`, `linuxcnc_service.py`, `server.py` |
| `connection-lifecycle.md` | Starting without LinuxCNC (poisoned process, LinuxCNC's semaphores, the three "gone" triggers, instance watch, admission gate, stops, `close()`, `create_server`, `serve()` signal handling), Connecting | `linuxcnc_service.py`, `server.py`, `linuxcnc_instance.py` |
| `wait-complete.md` | WaitComplete (rules 0-4), Targeted wait | `linuxcnc_service.py` |
| `error-channel.md` | Errors (`error_broker.py`): modes, the `auto` default and how it decides | `error_broker.py`, `linuxcnc_service.py` |
| `input-validation.md` | Input Validation | `linuxcnc_service.py` |
| `file-rpcs.md` | File Management RPCs, ReadFile, ResolveFile | `linuxcnc_service.py` |
| `status-and-config.md` | INI settings (one read per connection, not in cycle), GetMachineConfig, GetServerInfo, Status mapper | `linuxcnc_mapper.py`, `machine_config.py`, `linuxcnc_service.py`, the mock server and client tests |
| `hal-service.md` | HAL service | `hal_service.py`, `hal_mapper.py` |
| `websocket-bridge.md` | WebSocket bridge: proxy design, envelope, handshake, close codes, admission and limits (stops never refused), `CallEnd.reason`, threads, sending, `QueuedWriteSocket`, `close()`, sizes, origins, server wiring, optional extra, `uv.lock` | `websocket_bridge.py`, `server.py`, `websocket.proto` |
| `websocket-clients.md` | Python client, Browser client, Browser codegen, Mock server, e2e | `websocket_client.py`, `packages/node/src/browser/` |
| `tests.md` | Tests and servicer threads, Tests for a stopped task holding a buffer, Mock server ports, Tests and helper processes | `tests/`, the Go, Node and Rust client tests |
| `proto-generation.md` | Node.js browser files (second ts-proto run), Node.js 64-bit integers, Generated Code Locations | `proto/`, `generate-protos.sh`, `packages/` |
| `release-and-ci.md` | Scripts, Building/Publishing Packages, Version Management, CI/CD (job structure, caching), Dependency updates, Releasing | `scripts/`, `.github/`, lock files |

## Rules that apply everywhere

Each is stated in full, with the measurements behind it, in the file named.
- **Measured, do not "simplify".** Much of the server's behaviour was measured on the
  LinuxCNC 2.9 simulator. Do not change anything marked measured without measuring again.
- **Locks:** the order is turn (command lock), state lock, dispatch lock, scheduler mutex.
  No holder of the turn reads the status or takes the state lock; a connect takes the state
  lock first and only *tries* for the turn. Never send to LinuxCNC while holding the state
  lock. The health servicer never sends or waits while holding its own lock
  (`server-concurrency.md`, `health-service.md`).
- **A client must always be able to stop.** Never refuse a stop over a field it does not
  use; stops take the next turn ahead of waiting commands, a stop waiting for its turn is
  not withdrawn (a gone client or shutdown does not refuse it), and no bridge limit refuses
  one; `only_stops_things` in `stop_commands.py` is the one list of stop commands (the
  servicer and the bridge both use it) and `_reason_not_to_send` the one place a command is
  refused for shutdown, a gone client or a gone LinuxCNC (`input-validation.md`,
  `stops-first.md`, `command-helper.md`, `connection-lifecycle.md`, `websocket-bridge.md`).
- **An example must not take a machine out of E-stop** (`examples.md`).
- **`SendCommand`'s `RCS_DONE` means "dispatched", not "finished"**, and
  `CommandResponse.serial` is never LinuxCNC's serial. **WaitComplete ignores
  `request.serial`** (legacy semantics). Changing either is a breaking change
  (`commands.md`, `wait-complete.md`).
- **No NML channel object this software creates is ever destroyed**; a process that holds
  one ends with `os._exit` or keeps it pinned ("LinuxCNC's semaphores",
  `connection-lifecycle.md`).
- **No background thread reconnects, by decision; the instance watch only stops.** The one
  reconnect is the RPC-side `_reconnect` of GetStatus and StreamStatus
  (`connection-lifecycle.md`). **No mode or teleop switching, by decision** (`commands.md`).
- **The WebSocket bridge is a proxy to the gRPC port**, never a second front end to the
  servicers (`websocket-bridge.md`).
- **The error channel's default mode is `auto`** (`on-demand` with a GUI that reads errors,
  `always` without one); do not change it back to `on-demand` without re-measuring a
  headless machine. The servicer and `ErrorBroker` constructors keep `on-demand`
  (`error-channel.md`).
- **A task stopped while it holds the status or error buffer must not stall the server or
  make it reconnect**: reads use a private NML copy with short timeouts and answer
  `status-unreadable` (`status-stall.md`).
- **Keep until 2.0:** the deprecated `AutoCommand` (`commands.md`) and the TypeScript type
  (`number`) of 64-bit fields (`proto-generation.md`).
- **Dependencies:** never a full re-resolve; one package at a time (`release-and-ci.md`).
- **Docs must keep stating** that the server has no authentication or TLS, and, while the
  bridge has no default origin check, that any page in a browser that can reach the
  WebSocket port can command the machine (`websocket-bridge.md`, "Origins").

**Security**: the server has no authentication or TLS. Docs tell users to bind to
`127.0.0.1` and use an SSH tunnel, or to run only on a trusted LAN (`docs/content/server.md`).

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
go install google.golang.org/protobuf/cmd/protoc-gen-go@v1.36.9
go install google.golang.org/grpc/cmd/protoc-gen-go-grpc@v1.5.1
```
Use the versions pinned in `ci.yml` (proto-check); another version changes the generated Go
code and fails the proto check.

**Rust prerequisites:**
```bash
cargo install --locked protoc-gen-prost --version 0.5.0
cargo install --locked protoc-gen-tonic --version 0.5.0
```
The versions are `PROTOC_GEN_PROST_VERSION` and `PROTOC_GEN_TONIC_VERSION` in `ci.yml`.

**Node.js/TypeScript prerequisites:**
```bash
cd packages/node && npm install
# or globally: npm install -g ts-proto
```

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
linuxcnc-grpc = "1.1"
```

```rust
use linuxcnc_grpc::linuxcnc::linux_cnc_service_client::LinuxCncServiceClient;
```

## Changelog

`CHANGELOG.md` at the repo root is the release notes. Every user-visible change adds an entry
under `## Unreleased` in the same commit as the change (sections, in this order: Highlights,
Added, Changed, Upgrade notes, Deprecated, Fixed, and where needed Known issues, then
Documentation and, where needed, Maintainer tooling). Highlights is a short list of one-line
items, what a user gets; every entry describes a difference from the previous release, never
from a development state in between. The version bump commit renames `## Unreleased` to
the version. The protos carry no version of their own (packages are plain `linuxcnc` and
`hal`, and renaming them would change every RPC path): the package version is the API version.
Additive proto changes are a minor bump; anything wire-incompatible is a major one.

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
