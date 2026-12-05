# Node.js/TypeScript examples

Example TypeScript clients demonstrating how to connect to and use the LinuxCNC gRPC server.

## Prerequisites

1. Node.js 18 or later installed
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
| `get_status.ts` | Reads the machine status once and prints it |
| `stream_status.ts` | Streams live status updates for a display |
| `jog_axis.ts` | Jogs X by an increment, then Y continuously (moves the machine) |
| `mdi_command.ts` | Runs MDI G-code, one command or an interactive session (moves the machine) |
| `hal_query.ts` | Queries HAL pins, signals, parameters and components, or watches values |
| `upload_file.ts` | Upload a G-code file and list files; delete it only with `--cleanup` |

## What the motion examples do and do not do

`jog_axis` and `mdi_command` never reset E-stop, power the machine on or home it, and they stop
with a message unless the machine is on, homed and idle. The full behavior is in the
[examples README](../README.md#what-the-motion-examples-do-and-do-not-do).

## Running the examples

The examples use the `linuxcnc-grpc` package from this checkout, so build it first, then
install the dependencies (from the repository root):

```bash
cd packages/node && npm ci && npm run build
cd ../../examples/node && npm install
```

Then run any example:

```bash
# Basic status
npx tsx get_status.ts

# Stream status updates
npx tsx stream_status.ts --interval 100

# Jog demo (moves the machine!)
npx tsx jog_axis.ts

# MDI commands
npx tsx mdi_command.ts "G0 X10 Y10"
npx tsx mdi_command.ts --interactive

# HAL queries
npx tsx hal_query.ts pins "axis.*"
npx tsx hal_query.ts signals
npx tsx hal_query.ts components
npx tsx hal_query.ts watch spindle.0.speed-out axis.x.pos-cmd

# Upload a sample G-code file, list files, then delete it by name (see ../README.md)
npx tsx upload_file.ts --cleanup
```

Or use npm scripts:

```bash
npm run get-status
npm run stream-status
npm run jog-axis
npm run mdi-command -- "G0 X10 Y10"
npm run hal-query -- pins "axis.*"
npm run upload-file -- --cleanup
```

## Connection options

All examples support `--host` and `--port` options:

```bash
npx tsx get_status.ts --host localhost --port 50051
```

Use a LAN address only for a server bound to one on a trusted, isolated network.

## Using as a library

To use the LinuxCNC gRPC client in your own TypeScript/Node.js project:

```bash
npm install linuxcnc-grpc
```

```typescript
import { LinuxCNCServiceClient, GetStatusRequest, Metadata, credentials } from 'linuxcnc-grpc';

const client = new LinuxCNCServiceClient(
  'localhost:50051',
  credentials.createInsecure()
);

// Give every call a deadline.
const deadline = new Date(Date.now() + 5000);
client.getStatus(GetStatusRequest.create(), new Metadata(), { deadline }, (err, status) => {
  if (err) {
    console.error('Error:', err);
  } else {
    console.log('Status:', status);
  }
  client.close();
});
```

## Safety

These programs move real machines: read the
[safety note](../README.md#safety) before you run them.
