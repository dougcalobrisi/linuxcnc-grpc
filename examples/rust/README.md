# Rust examples

Example Rust clients demonstrating how to connect to and use the LinuxCNC gRPC server.

## Prerequisites

1. A recent stable Rust toolchain with Cargo
2. `protoc` (the Protocol Buffers compiler) on the `PATH`: the `linuxcnc-grpc`
   crate generates its code at build time
3. LinuxCNC running with the gRPC server started:
   ```bash
   ~/linuxcnc-grpc-venv/bin/linuxcnc-grpc --host 127.0.0.1 --port 50051
   ```
   Installing it is in [Server setup](https://doug.sh/docs/linuxcnc-grpc/get-started/server-setup/).
   The server has no authentication or TLS, so keep it on `127.0.0.1` and run
   the examples on the CNC machine, or from another computer through an SSH
   tunnel (`ssh -N -L 127.0.0.1:50051:127.0.0.1:50051 user@cnc-machine`; the examples
   then connect to `localhost:50051`). See
   [Security considerations](https://doug.sh/docs/linuxcnc-grpc/server/#security-considerations).

## Examples

| Example | Description |
|---------|-------------|
| `get_status` | Reads the machine status once and prints it |
| `stream_status` | Streams live status updates for a display |
| `jog_axis` | Jogs X by an increment, then Y continuously (moves the machine) |
| `mdi_command` | Runs MDI G-code, one command or an interactive session (moves the machine) |
| `hal_query` | Queries HAL pins, signals, parameters and components, or watches values |
| `upload_file` | Upload a G-code file and list files; delete it only with `--cleanup` |

## What the motion examples do and do not do

`jog_axis` and `mdi_command` never reset E-stop, power the machine on or home it, and they stop
with a message unless the machine is on, homed and idle. The full behavior is in the
[examples README](../README.md#what-the-motion-examples-do-and-do-not-do).

## Running the examples

From the examples/rust directory:

```bash
# Basic status
cargo run --bin get_status

# Stream status updates
cargo run --bin stream_status -- --interval 100

# Jog demo (moves the machine!)
cargo run --bin jog_axis

# MDI commands
cargo run --bin mdi_command -- "G0 X10 Y10"
cargo run --bin mdi_command -- --interactive

# HAL queries
cargo run --bin hal_query -- pins "axis.*"
cargo run --bin hal_query -- signals
cargo run --bin hal_query -- components
cargo run --bin hal_query -- watch spindle.0.speed-out axis.x.pos-cmd

# Upload a sample G-code file, list files, then delete it by name (see ../README.md)
cargo run --bin upload_file -- --cleanup
```

## Connection options

All examples support `--host` and `--port` options:

```bash
cargo run --bin get_status -- --host localhost --port 50051
```

Use a LAN address only for a server bound to one on a trusted, isolated network.

## Using as a library

To use the LinuxCNC gRPC client in your own Rust project:

```toml
[dependencies]
linuxcnc-grpc = "1.1"
tokio = { version = "1", features = ["rt-multi-thread", "macros"] }
tonic = "0.12"
```

```rust
use linuxcnc_grpc::linuxcnc::linux_cnc_service_client::LinuxCncServiceClient;
use linuxcnc_grpc::linuxcnc::GetStatusRequest;
use std::time::Duration;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut client = LinuxCncServiceClient::connect("http://localhost:50051").await?;

    // Give every call a deadline.
    let mut request = tonic::Request::new(GetStatusRequest {});
    request.set_timeout(Duration::from_secs(5));
    let status = client.get_status(request).await?.into_inner();
    println!("{:?}", status.task.map(|task| task.task_mode));
    Ok(())
}
```

Message structs gained fields in 1.1 and may gain more, so build them with
`..Default::default()` rather than naming every field.

## Safety

These programs move real machines: read the
[safety note](../README.md#safety) before you run them.
