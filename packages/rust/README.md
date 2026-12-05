<!-- AUTO-GENERATED from root README.md — do not edit directly -->
<!-- Regenerate with: ./scripts/generate-package-readmes.sh -->

# linuxcnc-grpc

[![PyPI](https://img.shields.io/pypi/v/linuxcnc-grpc)](https://pypi.org/project/linuxcnc-grpc/)
[![npm](https://img.shields.io/npm/v/linuxcnc-grpc)](https://www.npmjs.com/package/linuxcnc-grpc)
[![crates.io](https://img.shields.io/crates/v/linuxcnc-grpc)](https://crates.io/crates/linuxcnc-grpc)
[![Go Reference](https://pkg.go.dev/badge/github.com/dougcalobrisi/linuxcnc-grpc.svg)](https://pkg.go.dev/github.com/dougcalobrisi/linuxcnc-grpc)

gRPC interface for LinuxCNC. The server runs on the LinuxCNC machine and gives other programs its status, commands, error messages, G-code files and read-only HAL (Hardware Abstraction Layer). Client packages exist for Python, Go, Node.js/TypeScript and Rust, and any other gRPC language can generate a client from the [proto files](https://github.com/dougcalobrisi/linuxcnc-grpc/tree/main/proto). The clients are plain gRPC and are not tied to Linux; only the server has to run on the LinuxCNC machine, with LinuxCNC 2.9 or newer.

## Why use it

LinuxCNC's own `linuxcnc` Python module is meant to run on the machine. `linuxcncrsh` is a text protocol that you poll, and `mqtt-publisher` only publishes the HAL pins and signals you choose. With linuxcnc-grpc a client on another computer gets:

- typed messages in four languages, generated from one proto definition
- live status streaming at an interval you choose, instead of a polling loop
- LinuxCNC's error messages: the server fans out the ones it reads to every subscriber ([error messages](https://doug.sh/docs/linuxcnc-grpc/guides/error-messages/#buffers-and-sequence-numbers))
- upload, listing, reading and deletion of G-code files
- read-only HAL queries, streams and watches

It suits dashboards, job notifications, job feeds from other systems, data logging and custom pendants (keep the physical E-stop in reach, and prefer incremental jogs: a client that loses the network cannot send the jog stop). It is not a real-time interface: status is sampled (every 100 ms by default) and commands go through LinuxCNC's normal command queue. The documentation has a [comparison with the alternatives](https://doug.sh/docs/linuxcnc-grpc/#compared-with-the-alternatives).

## Installation

Add to `Cargo.toml`:

> [crates.io](https://crates.io/crates/linuxcnc-grpc)

The crate generates its code at build time, so `protoc` (the Protocol Buffers compiler) must be on the `PATH`: `sudo apt install protobuf-compiler` on Debian or Ubuntu, `brew install protobuf` on macOS.

```toml
[dependencies]
linuxcnc-grpc = "1.1"
tokio = { version = "1", features = ["full"] }
tonic = "0.12"
```

```rust
use linuxcnc_grpc::linuxcnc::linux_cnc_service_client::LinuxCncServiceClient;
use linuxcnc_grpc::linuxcnc::GetStatusRequest;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut client = LinuxCncServiceClient::connect("http://localhost:50051").await?;
    let status = client.get_status(GetStatusRequest {}).await?.into_inner();
    if let Some(pos) = status.position.as_ref().and_then(|position| position.actual_position.as_ref()) {
        println!("Position: X={:.3} Y={:.3} Z={:.3}", pos.x, pos.y, pos.z);
    }
    Ok(())
}
```

## Examples

See the [examples directory](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/examples/rust) for complete Rust examples:

- `get_status` — Poll machine status
- `stream_status` — Live status streaming
- `jog_axis` — Incremental and continuous jog demo
- `mdi_command` — Execute G-code via MDI
- `hal_query` — Query HAL pins/signals
- `upload_file` — Upload and list G-code files (deletes only with `--cleanup`)

## Services

- **LinuxCNCService** — Machine control: status, jogging, MDI, program execution, file management
- **HalService** — HAL introspection: query pins, signals, parameters (read-only)

## Documentation

See the [full documentation](https://doug.sh/docs/linuxcnc-grpc/) for server setup, API reference, and tutorials.

## Safety Warning

This package communicates with a gRPC server that controls real CNC machinery. The server has no authentication and no TLS: anyone who can reach its port can command the machine. Ensure proper safety measures:

- Bind the server to `127.0.0.1` and connect through an SSH tunnel (`ssh -N -L 127.0.0.1:50051:127.0.0.1:50051 user@cnc-machine`), or use it only on a trusted LAN
- Never leave machines unattended during remote operation
- The machine needs a physical, hardware E-stop: the server must never be the only way to stop it. Verify the E-stop and safety systems are functional

## License

[MIT](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/LICENSE)
