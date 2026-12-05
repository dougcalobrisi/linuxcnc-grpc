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

## Running the server

The server runs on the LinuxCNC machine. Install it into a venv that can see LinuxCNC's Python modules (`--system-site-packages` is required), and start it by its full path:

```bash
sudo apt install python3-venv
python3 -m venv --system-site-packages ~/linuxcnc-grpc-venv
~/linuxcnc-grpc-venv/bin/pip install linuxcnc-grpc
~/linuxcnc-grpc-venv/bin/linuxcnc-grpc --host 127.0.0.1 --port 50051
```

From another computer, open an SSH tunnel and point the client at `localhost:50051`:

```bash
ssh -N -L 127.0.0.1:50051:127.0.0.1:50051 user@cnc-machine
```

> **Security warning:** the server has no authentication and no TLS. Anyone who can reach the port can command the machine and read, upload and delete its G-code files. Bind to `127.0.0.1` and connect through an SSH tunnel as above, or use `--host 0.0.0.0` only on a trusted, isolated LAN. Without `--host` the server listens on all interfaces. The machine needs a physical, hardware E-stop: the server must never be the only way to stop it. Never leave a machine unattended during remote operation. See [Security considerations](https://doug.sh/docs/linuxcnc-grpc/server/#security-considerations).

The server can start before LinuxCNC: it waits, and answers `UNAVAILABLE` on the RPCs that need LinuxCNC until LinuxCNC is up. To start it with LinuxCNC, add one line to the machine's HAL file, with the full path and without `-W`, which would make LinuxCNC wait for it forever:

```hal
loadusr /home/your-username/linuxcnc-grpc-venv/bin/linuxcnc-grpc --host 127.0.0.1 --port 50051
```

[Server setup](https://doug.sh/docs/linuxcnc-grpc/get-started/server-setup/) covers pipx, checking that the server answers, and [auto-start](https://doug.sh/docs/linuxcnc-grpc/server/autostart/) with a HAL file or systemd.

## Quick start

Each program connects to `localhost:50051` and prints the position. The [client quickstart](https://doug.sh/docs/linuxcnc-grpc/get-started/client-quickstart/) goes on to streaming, HAL and commands.

### Python

```bash
python3 -m venv venv && . venv/bin/activate   # Debian refuses a plain pip install
pip install linuxcnc-grpc
```

```python
import grpc
from linuxcnc_pb import linuxcnc_pb2, linuxcnc_pb2_grpc

channel = grpc.insecure_channel("localhost:50051")
stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel)

status = stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
pos = status.position.actual_position
print(f"Position: X={pos.x:.3f} Y={pos.y:.3f} Z={pos.z:.3f}")
```

### Go

```bash
go get github.com/dougcalobrisi/linuxcnc-grpc
```

```go
package main

import (
    "context"
    "fmt"
    "log"

    pb "github.com/dougcalobrisi/linuxcnc-grpc/packages/go"
    "google.golang.org/grpc"
    "google.golang.org/grpc/credentials/insecure"
)

func main() {
    conn, err := grpc.NewClient("localhost:50051",
        grpc.WithTransportCredentials(insecure.NewCredentials()))
    if err != nil {
        log.Fatalf("Failed to connect: %v", err)
    }
    defer conn.Close()

    status, err := pb.NewLinuxCNCServiceClient(conn).GetStatus(context.Background(), &pb.GetStatusRequest{})
    if err != nil {
        log.Fatalf("GetStatus failed: %v", err)
    }
    pos := status.GetPosition().GetActualPosition()
    fmt.Printf("Position: X=%.3f Y=%.3f Z=%.3f\n", pos.GetX(), pos.GetY(), pos.GetZ())
}
```

### Node.js / TypeScript

```bash
npm install linuxcnc-grpc
```

```typescript
import { LinuxCNCServiceClient, GetStatusRequest, credentials } from "linuxcnc-grpc";

const client = new LinuxCNCServiceClient("localhost:50051", credentials.createInsecure());

client.getStatus(GetStatusRequest.create(), (err, status) => {
  if (err) throw err;
  const pos = status!.position!.actualPosition!;
  console.log(`Position: X=${pos.x.toFixed(3)} Y=${pos.y.toFixed(3)} Z=${pos.z.toFixed(3)}`);
  client.close();
});
```

### Rust

The crate generates its code at build time, so `protoc` must be on the `PATH`: `sudo apt install protobuf-compiler` on Debian or Ubuntu, `brew install protobuf` on macOS.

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

The [examples directory](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/examples/README.md) has the same six programs in [Python](https://github.com/dougcalobrisi/linuxcnc-grpc/tree/main/examples/python), [Go](https://github.com/dougcalobrisi/linuxcnc-grpc/tree/main/examples/go), [Node.js](https://github.com/dougcalobrisi/linuxcnc-grpc/tree/main/examples/node) and [Rust](https://github.com/dougcalobrisi/linuxcnc-grpc/tree/main/examples/rust):

| Example | What it does |
|---------|--------------|
| `get_status` | Polls the machine status once. |
| `stream_status` | Streams live status updates. |
| `jog_axis` | Runs an incremental and a continuous jog. |
| `mdi_command` | Sends G-code through MDI and confirms it from the status. |
| `hal_query` | Queries and watches HAL pins, signals and parameters. |
| `upload_file` | Uploads and lists G-code files, and deletes only with `--cleanup`. |

The motion examples refuse to run unless the machine is on, homed and idle, and none of them takes a machine out of E-stop.

## Documentation

The documentation is at <https://doug.sh/docs/linuxcnc-grpc/>:

- [Server setup](https://doug.sh/docs/linuxcnc-grpc/get-started/server-setup/) and [server configuration](https://doug.sh/docs/linuxcnc-grpc/server/)
- [Client quickstart](https://doug.sh/docs/linuxcnc-grpc/get-started/client-quickstart/) and [tutorial](https://doug.sh/docs/linuxcnc-grpc/get-started/tutorial/)
- [Guides](https://doug.sh/docs/linuxcnc-grpc/guides/commands/) to commands and waits, stops, errors and the example programs
- [API reference](https://doug.sh/docs/linuxcnc-grpc/api-reference/) for `LinuxCNCService` (status, commands, files) and `HalService` (read-only HAL)

Release notes are in the [changelog](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/CHANGELOG.md).

## Development

Requires [uv](https://docs.astral.sh/uv/) for Python dependency management:

```bash
make setup         # Install dev dependencies
make test          # Python tests
make test-all      # All languages
make proto-all     # Regenerate proto code for all languages
```

See [CLAUDE.md](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/CLAUDE.md) for detailed development documentation.

## License

[MIT](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/LICENSE)
