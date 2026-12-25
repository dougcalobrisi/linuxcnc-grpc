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
│   └── hal.proto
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
│   └── hal_service.py, hal_mapper.py  # HalService
├── packages/
│   ├── go/                    # Generated Go code (*.pb.go, package pb)
│   ├── python/linuxcnc_pb/    # Python generated protobuf code
│   ├── node/                  # npm package (linuxcnc-grpc)
│   │   ├── package.json
│   │   ├── src/*.ts           # Generated TypeScript
│   │   └── src/__tests__/     # client.test.ts (against the mock), int64.test.ts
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
│   ├── check-docs-links.py    # Check internal links and anchors of the built docs site
│   └── wait-for-linuxcnc.py   # Poll LinuxCNC readiness (e2e CI)
├── tests/                     # Python test suite
│   ├── test_e2e.py            # E2E tests against real LinuxCNC simulator
│   ├── test_integration.py    # Integration tests with mock server
│   ├── test_*_mapper.py       # Unit tests for proto mappers
│   ├── test_*_service.py      # Unit tests for gRPC services
│   ├── test_connection.py     # Start without LinuxCNC, reconnect, health
│   ├── test_wait_for_linuxcnc.py  # scripts/wait-for-linuxcnc.py
│   ├── test_check_docs_links.py   # scripts/check-docs-links.py
│   ├── test_error_broker.py   # Error fan-out, StreamErrors, status.errors
│   ├── test_health_service.py # Health Check/Watch, watcher cap, the Watch storm
│   ├── health_watch_storm.py  # Child process for the storm test (not collected)
│   ├── test_command_helper.py # Command helper, the two locks, acknowledged, not_sent, reason metadata, LinuxCNC gone
│   ├── test_stop_priority.py  # Stops first in the servicer: refusals, the hold, answers, no status read on a stop's way
│   ├── test_command_scheduler.py  # The command scheduler on its own
│   ├── test_call_budget.py    # The worker budget, the long-lived call cap, the command pool router
│   ├── test_linuxcnc_instance.py  # The /proc readers, with made-up /proc content
│   ├── test_status_stall.py   # Status/error buffer held by a stopped task: NML copy, replacement, RPCs
│   ├── test_server_options.py # Server-level gRPC options
│   ├── test_examples_syntax.py  # The Python examples and guide programs compile
│   ├── test_guide_programs.py # examples/guides/*.py run against the mock: first output, exit 0 on SIGTERM
│   ├── test_job_monitor_tracker.py  # The job monitor's JobTracker, fed made-up statuses
│   ├── command_stand_in.py    # linuxcnc.command() stand-in for handler call assertions
│   ├── fixtures/              # hal_status.json, linuxcnc_status.json (client tests), linuxcnc_stock.nml (LinuxCNC 2.9.4's stock NML file, unchanged)
│   ├── helper_stand_in/       # Stand-in linuxcnc module for the helper processes tests start
│   ├── test_file_read_resolve.py  # ReadFile, ResolveFile
│   ├── test_machine_config.py # GetMachineConfig
│   ├── test_ini_settings.py   # The one INI read per connection, not started in cycle
│   ├── mock_server.py         # Mock gRPC server for integration tests
│   └── conftest.py            # Shared fixtures
├── docs/                      # Hugo documentation site
│   ├── hugo.toml              # Hugo configuration
│   ├── README.md              # Docs development guide
│   ├── go.mod, go.sum         # Theme as Hugo modules: doug-sh-docs (github.com/dougcalobrisi/doug-sh-docs)
│   │                          #   over hugo-book, versions pinned here
│   └── content/               # Markdown documentation pages
│       ├── _index.md          # Home page
│       ├── get-started/       # Group: server-setup, client-quickstart, tutorial
│       ├── guides/            # Group: commands, stops, errors, error-messages, identity, examples,
│       │                      #   job-monitor, hal-logging, use-cases, faq
│       ├── server/            # _index.md is the server configuration page (/server/);
│       │                      #   autostart, lifecycle, unresponsive-task, limits, embedding, troubleshooting
│       ├── api-reference/     # _index.md is the API overview (/api-reference/);
│       │                      #   linuxcnc-service, files, hal-service, types
│       └── contributing/      # Group: e2e-testing
└── examples/                  # Multi-language client examples
    ├── python/                # Python examples
    ├── guides/                # Python programs of the job-monitor and hal-logging guides (tested, not four-language)
    ├── go/                    # Go examples (in cmd/ subdirectories)
    ├── node/                  # Node.js/TypeScript examples
    └── rust/                  # Rust examples (cargo binaries)
```

Examples exist in Python, Go, Node and Rust: `get_status`, `stream_status`, `jog_axis`,
`mdi_command`, `hal_query`, `upload_file`. The rules for them are in
`.claude/rules/examples.md`.

`examples/guides/` holds the Python-only programs of two guides (`job_monitor.py`,
`hal_logger.py`, `csv_to_influx.py`). The guide pages show excerpts of them and link to the
files: change a program and its page's excerpts together. They send no commands. Their tests
are `tests/test_guide_programs.py` and `tests/test_job_monitor_tracker.py`.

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

Most of this file's former content lives in `.claude/rules/*.md`. The sections were moved
there with their text unchanged; only their grouping into files and a few headings changed
(`## Server Architecture Notes` is gone, `### Changelog` is `## Changelog` below), and the
index and the summary of rules below are new. Each file has `paths:` frontmatter, so Claude
Code loads it only when a matching file is read or edited. Read the file yourself before
changing anything in its area if it has not loaded. A reference like
`see "Command helper process"` names a section title listed here.

| File | Sections | Governs |
|------|----------|---------|
| `examples.md` | Examples list, motion example rules | `examples/` |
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
| `tests.md` | Tests and servicer threads, Tests for a stopped task holding a buffer, Mock server ports, Tests and helper processes | `tests/`, the Go, Node and Rust client tests |
| `proto-generation.md` | Node.js 64-bit integers, Generated Code Locations | `proto/`, `generate-protos.sh`, `packages/` |
| `release-and-ci.md` | Scripts, Building/Publishing Packages, Version Management, CI/CD (job structure, caching), Dependency updates, Releasing | `scripts/`, `.github/`, lock files |
| `docs-style.md` | Docs style (14 rules, single homes per topic), docs site conventions (title as H1, `{#id}` on linked headings, portable links, aliases on moves, tabs, alerts, no simulator provenance) | `docs/content/`, `README.md`, `examples/**/README.md` |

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
  use; stops take the next turn ahead of waiting commands, and a stop waiting for its turn
  is not withdrawn (a gone client or shutdown does not refuse it); `_only_stops_things` in
  `linuxcnc_service.py` is the one list of stop commands and `_reason_not_to_send` the one
  place a command is refused for shutdown, a gone client or a gone LinuxCNC
  (`input-validation.md`, `stops-first.md`, `command-helper.md`, `connection-lifecycle.md`).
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
- **Docs must keep stating** that the server has no authentication or TLS (Security, below).

**Security**: the server has no authentication or TLS. Docs tell users to bind to
`127.0.0.1` and use an SSH tunnel, or to run only on a trusted LAN (`docs/content/server/_index.md`).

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
| [docs/content/_index.md](docs/content/_index.md) | Home page |
| [docs/content/get-started/server-setup.md](docs/content/get-started/server-setup.md) | Installing and starting the server |
| [docs/content/get-started/client-quickstart.md](docs/content/get-started/client-quickstart.md) | Client installation and first calls |
| [docs/content/get-started/tutorial.md](docs/content/get-started/tutorial.md) | Step-by-step tutorial |
| [docs/content/guides/commands.md](docs/content/guides/commands.md) | Sending commands and waiting: dispatched vs finished, serials, WaitComplete, modes and teleop |
| [docs/content/guides/stops.md](docs/content/guides/stops.md) | Stops go first |
| [docs/content/guides/errors.md](docs/content/guides/errors.md) | Error codes and the `linuxcnc-grpc-reason` metadata |
| [docs/content/guides/error-messages.md](docs/content/guides/error-messages.md) | The error channel and the GUI |
| [docs/content/guides/identity.md](docs/content/guides/identity.md) | Telling servers and connections apart |
| [docs/content/guides/examples.md](docs/content/guides/examples.md) | Examples guide and walkthroughs |
| [docs/content/guides/job-monitor.md](docs/content/guides/job-monitor.md) | Monitor a job and send alerts (`examples/guides/job_monitor.py`) |
| [docs/content/guides/hal-logging.md](docs/content/guides/hal-logging.md) | Log HAL values to CSV and Prometheus (`examples/guides/hal_logger.py`, `csv_to_influx.py`) |
| [docs/content/guides/use-cases.md](docs/content/guides/use-cases.md) | What people build with the server, the RPCs and the caveat of each case |
| [docs/content/guides/faq.md](docs/content/guides/faq.md) | FAQ |
| [docs/content/server/_index.md](docs/content/server/_index.md) | Server configuration (`/server/`, keeps `#security-considerations`) |
| [docs/content/server/autostart.md](docs/content/server/autostart.md) | Starting the server with LinuxCNC |
| [docs/content/server/lifecycle.md](docs/content/server/lifecycle.md) | Starting before LinuxCNC, LinuxCNC stopping or gone, reconnection, health |
| [docs/content/server/unresponsive-task.md](docs/content/server/unresponsive-task.md) | A LinuxCNC task that does not respond, a held status buffer |
| [docs/content/server/limits.md](docs/content/server/limits.md) | Thread pools and performance |
| [docs/content/server/embedding.md](docs/content/server/embedding.md) | `create_server()` in your own program |
| [docs/content/server/troubleshooting.md](docs/content/server/troubleshooting.md) | Troubleshooting |
| [docs/content/api-reference/_index.md](docs/content/api-reference/_index.md) | API overview (`/api-reference/`) |
| [docs/content/api-reference/linuxcnc-service.md](docs/content/api-reference/linuxcnc-service.md) | LinuxCNCService RPCs other than the file RPCs |
| [docs/content/api-reference/files.md](docs/content/api-reference/files.md) | File management RPCs |
| [docs/content/api-reference/hal-service.md](docs/content/api-reference/hal-service.md) | HalService RPCs |
| [docs/content/api-reference/types.md](docs/content/api-reference/types.md) | Enums and messages, Node.js 64-bit integers |
| [docs/content/contributing/e2e-testing.md](docs/content/contributing/e2e-testing.md) | E2E testing with LinuxCNC simulator |

The section folders without a page of their own (`get-started`, `guides`, `contributing`) have an
`_index.md` with only a title and `bookFlatSection: true`. Old page URLs (`/getting-started/`,
`/server-setup/`, `/tutorial/`, `/examples/`, `/e2e-testing/`, `/using-with-claude/`) redirect
through `aliases:`. `docs/published-urls.txt` lists every page URL ever published; the docs build
fails when one is missing or a new page is not listed.

### Local docs development

```bash
make docs-serve    # Live-reload server at localhost:1313 (needs Go to fetch the theme modules)
make docs-build    # Production build to docs/public/
```

The theme is two Hugo modules, doug-sh-docs (the shared doug.sh look, its own repository) over hugo-book, pinned in `docs/go.mod` and `docs/go.sum` (see `docs/README.md` for updates; Dependabot opens the PRs). The GitHub Actions workflow (`.github/workflows/docs.yml`) builds and deploys on push to main when `docs/**`, the workflow or `scripts/check-docs-links.py` changes, and on pull requests touching those (or a manual run from another branch) it only builds and checks every internal link, `#anchor`, resource and alias redirect (`scripts/check-docs-links.py docs/public --hugo-config docs/hugo.toml --published-urls docs/published-urls.txt`; Hugo itself never checks anchors). Deploys happen only from main, and a running deploy is never cancelled (a newer queued run may replace a pending one).
