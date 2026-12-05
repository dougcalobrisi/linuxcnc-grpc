# Go examples

Example Go clients demonstrating how to connect to and use the LinuxCNC gRPC server.

## Prerequisites

1. Go 1.25 or later installed
2. LinuxCNC running with the gRPC server started:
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
| `cmd/get_status` | Reads the machine status once and prints it |
| `cmd/stream_status` | Streams live status updates for a display |
| `cmd/jog_axis` | Jogs X by an increment, then Y continuously (moves the machine) |
| `cmd/mdi_command` | Runs MDI G-code, one command or an interactive session (moves the machine) |
| `cmd/hal_query` | Queries HAL pins, signals, parameters and components, or watches values |
| `cmd/upload_file` | Upload a G-code file and list files; delete it only with `--cleanup` |

## What the motion examples do and do not do

`jog_axis` and `mdi_command` never reset E-stop, power the machine on or home it, and they stop
with a message unless the machine is on, homed and idle. The full behavior is in the
[examples README](../README.md#what-the-motion-examples-do-and-do-not-do).

## Running the examples

From the examples/go directory:

```bash
# Basic status
go run ./cmd/get_status

# Stream status updates
go run ./cmd/stream_status --interval 100

# Jog demo (moves the machine!)
go run ./cmd/jog_axis

# MDI commands
go run ./cmd/mdi_command "G0 X10 Y10"
go run ./cmd/mdi_command --interactive

# HAL queries
go run ./cmd/hal_query pins "axis.*"
go run ./cmd/hal_query signals
go run ./cmd/hal_query components
go run ./cmd/hal_query watch spindle.0.speed-out axis.x.pos-cmd

# Upload a sample G-code file, list files, then delete it by name (see ../README.md)
go run ./cmd/upload_file --cleanup
```

## Connection options

All examples support `--host` and `--port` flags:

```bash
go run ./cmd/get_status --host localhost --port 50051
```

Use a LAN address only for a server bound to one on a trusted, isolated network.

Flags go before any other argument, and there is no `--` separator: Go's
`flag` package stops reading flags at `--` or at the first argument that is
not a flag. `go run ./cmd/mdi_command --no-wait "G0 X10"` works;
`go run ./cmd/mdi_command "G0 X10" --no-wait` is rejected.

## Using as a library

To use the LinuxCNC gRPC client in your own Go project:

```bash
go get github.com/dougcalobrisi/linuxcnc-grpc
```

```go
import pb "github.com/dougcalobrisi/linuxcnc-grpc/packages/go"

conn, err := grpc.NewClient("localhost:50051", grpc.WithTransportCredentials(insecure.NewCredentials()))
if err != nil {
    log.Fatal(err)
}
defer conn.Close()
client := pb.NewLinuxCNCServiceClient(conn)

// Give every call a deadline.
ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
defer cancel()
status, err := client.GetStatus(ctx, &pb.GetStatusRequest{})
if err != nil {
    log.Fatal(err)
}
fmt.Println(status.GetTask().GetTaskMode())
```

## Safety

These programs move real machines: read the
[safety note](../README.md#safety) before you run them.
