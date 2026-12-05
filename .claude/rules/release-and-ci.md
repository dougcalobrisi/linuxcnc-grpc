---
paths:
  - "scripts/**"
  - ".github/**"
  - "CHANGELOG.md"
  - "pyproject.toml"
  - "uv.lock"
  - "go.mod"
  - "examples/go/go.mod"
  - "**/Cargo.toml"
  - "**/package.json"
  - "Makefile"
  - "README.md"
  - "**/package-lock.json"
  - "**/Cargo.lock"
  - "**/go.sum"
  - "docs/content/get-started/client-quickstart.md"
  - "examples/go/README.md"
---

## Scripts

All automation scripts are in the `scripts/` directory:

| Script | Purpose |
|--------|---------|
| `generate-protos.sh` | Generate protobuf code for all languages |
| `generate-package-readmes.sh` | Generate package READMEs for npm/crates.io from root README |
| `build-python.sh` | Build Python wheel and sdist |
| `build-node.sh` | Build Node.js/TypeScript package |
| `build-rust.sh` | Build Rust crate |
| `build-all.sh` | Build all packages |
| `publish-python.sh` | Publish to PyPI |
| `publish-node.sh` | Publish to npm |
| `publish-rust.sh` | Publish to crates.io |
| `publish-all.sh` | Publish all packages (with confirmation). Refuses a working tree with uncommitted changes unless given `--allow-dirty`; with `--tag`, checks an existing local or remote tag first and creates the tag only if every package was published. `--allow-dirty` with `--tag` is refused (exit 1, before anything else, dry run included): a dirty tree must not be tagged as what was published |
| `sync-versions.sh` | Synchronize version across all packages, the example projects and doc examples |
| `common.sh` | Shared helper functions sourced by other scripts |
| `check-docs-links.py` | Check every internal reference of the built docs site (`docs/public`): `<a href>` links and their `#anchor`s (`#top` needs no id), `<link href>` resources, SVG `<use href>`/`xlink:href` icons (the fragment must be an id of that SVG file, or of the page for a bare `#id`) and alias pages' meta refresh destinations. The base URL comes from `--hugo-config docs/hugo.toml` (its `baseURL`) or `--base-url`. Run by `docs.yml` after the Hugo build. Hugo and hugo-book check only that a linked page exists |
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
- **docs.yml**: Builds the Hugo site and checks its links (`check-docs-links.py`) on pull requests and pushes to main that touch `docs/**`, the workflow or the check script (Go fetches the theme modules pinned in `docs/go.mod`); uploads and deploys to GitHub Pages only for a push to main or a manual dispatch from main (a manual run from another branch only builds and checks). Deploying runs share one concurrency group: a running deploy is never cancelled, though a newer queued run may replace a pending one. Every other run has its own group; a newer push to a pull request cancels its older build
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
| uv cache | `astral-sh/setup-uv` with `enable-cache: true` (setup-uv's default key) | All jobs with Python |
| npm packages | `package-lock.json` hash | test-node, examples-node |
| Go modules | Built-in (`actions/setup-go`, `cache: true`) | test-go, examples-go |
| Cargo (Rust) | `Swatinem/rust-cache` with `shared-key: rust-ci` | test-rust, examples-rust |
| Cargo bin plugins | `cargo-bin-proto-plugins-{OS}-prost-{VERSION}-tonic-{VERSION}-v2` | proto-check |

The protoc download is checked against `PROTOC_SHA256`, which is also part of the cache key.
`PROTOC_SHA256` must change together with `PROTOC_VERSION`, in both `ci.yml` and `release.yml`.

The stream examples run under `timeout 5` and never end by themselves, so exit status 124
(stopped by the timeout) is the only result that passes. Any other status fails the job,
including 0: an example that stops early without an error has still lost its stream.

### Dependency updates

Dependabot watches `github-actions` and the docs theme modules (`gomod` in `/docs`). Security
updates of the other ecosystems are done by hand, one package at a time (`uv lock --upgrade-package <name>`, `npm update <name>`,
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
  changelog (Upgrade notes), `examples/go/README.md` and `docs/content/get-started/client-quickstart.md`.
  No `toolchain` line.
- Update Go modules with `go get <module>@<version>` then `go mod tidy`, in the root and in
  `examples/go`, never `go get -u`. grpc is at the latest patch of the lowest minor series
  that fixes every advisory (1.83.2; an advisory's later ranges are not shown in a Dependabot
  alert, so check `gh api "/advisories?ecosystem=go&affects=<module>@<version>"`).
  `protoc-gen-go` and `protoc-gen-go-grpc` are pinned in `ci.yml` and are separate from the
  runtime versions in `go.mod`, so a runtime update does not change the generated Go code.
- `golang.org/x/net` stays at 0.58.0 (indirect, through grpc): 0.60.0 fixes four HTTP/2
  *server* advisories (GO-2026-6603, 6611, 6612, 6617) but needs Go 1.26. This module is a
  gRPC client and govulncheck finds none of them reachable, so it is not worth raising the
  minimum Go. Revisit when grpc requires it or the minimum moves to 1.26.
- Rust: check the lock files against OSV (`api.osv.dev/v1/querybatch`, or `cargo audit`).
  `pin-utils` (through hyper 1.8) is flagged unmaintained, not vulnerable; it goes when hyper
  is next updated.
- `examples/node/package-lock.json` only records the link to `packages/node` and its ranges;
  the versions are in `packages/node/package-lock.json`.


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
