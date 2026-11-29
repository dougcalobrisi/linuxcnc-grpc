<!-- AUTO-GENERATED from root README.md — do not edit directly -->
<!-- Regenerate with: ./scripts/generate-package-readmes.sh -->

# linuxcnc-grpc

[![PyPI](https://img.shields.io/pypi/v/linuxcnc-grpc)](https://pypi.org/project/linuxcnc-grpc/)
[![npm](https://img.shields.io/npm/v/linuxcnc-grpc)](https://www.npmjs.com/package/linuxcnc-grpc)
[![crates.io](https://img.shields.io/crates/v/linuxcnc-grpc)](https://crates.io/crates/linuxcnc-grpc)
[![Go Reference](https://pkg.go.dev/badge/github.com/dougcalobrisi/linuxcnc-grpc.svg)](https://pkg.go.dev/github.com/dougcalobrisi/linuxcnc-grpc)

gRPC interface for LinuxCNC machine control and HAL (Hardware Abstraction Layer).

## Why gRPC?

LinuxCNC's native Python API only works locally. This project exposes it over gRPC, enabling:

- **Remote monitoring** - Build web dashboards, mobile apps, or desktop GUIs
- **Multi-machine management** - Monitor a fleet of CNC machines from one place
- **Any-language integration** - Use Go, Node.js, Rust, or any gRPC-supported language
- **Real-time streaming** - Subscribe to status updates instead of polling

## Installation

```bash
npm install linuxcnc-grpc
```

> [npm package](https://www.npmjs.com/package/linuxcnc-grpc)

```typescript
import * as grpc from "@grpc/grpc-js";
import { LinuxCNCServiceClient, GetStatusRequest } from "linuxcnc-grpc";

const client = new LinuxCNCServiceClient("localhost:50051", grpc.credentials.createInsecure());

client.getStatus(GetStatusRequest.create(), (err, status) => {
  if (err) throw err;
  const pos = status!.position!.actualPosition!;
  console.log(`Position: X=${pos.x.toFixed(3)} Y=${pos.y.toFixed(3)} Z=${pos.z.toFixed(3)}`);
});
```

## In a web page: `linuxcnc-grpc/browser`

Browsers cannot make gRPC calls. The server's optional WebSocket bridge
(`--websocket-port`) carries the same API over a WebSocket, and the
`linuxcnc-grpc/browser` entry point is its client. It imports neither
`@grpc/grpc-js` nor Node.js modules, so it can be bundled into a web page,
and it also runs on Node.js 22 or later:

```ts
import { LinuxCNCWebSocketClient } from 'linuxcnc-grpc/browser';

const client = new LinuxCNCWebSocketClient('ws://localhost:8080');
const status = await client.linuxcnc.getStatus({});
client.close();
```

> **Security:** unless the server is started with `--websocket-origin`, any
> web page in a browser that can reach the bridge's port can command the
> machine, even with the server bound to `127.0.0.1`. See
> [WebSocket Bridge](https://doug.sh/docs/linuxcnc-grpc/websocket/).

## Examples

See the [examples directory](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/examples/node) for complete Node.js/TypeScript examples:

- `get_status` — Poll machine status
- `stream_status` — Real-time status streaming
- `jog_axis` — Jog axes with keyboard
- `mdi_command` — Execute G-code via MDI
- `hal_query` — Query HAL pins/signals
- `upload_file` — Upload, list, delete G-code files
- `websocket_status` — Status through the WebSocket bridge (browser client)

## Services

- **LinuxCNCService** — Machine control: status, jogging, MDI, program execution, file management
- **HalService** — HAL introspection: query pins, signals, parameters (read-only)

## Documentation

See the [full documentation](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/docs) for server setup, API reference, and tutorials.

## Safety Warning

This package communicates with a gRPC server that controls real CNC machinery. Ensure proper safety measures:

- Use only on trusted networks
- Implement authentication in production (gRPC supports TLS/mTLS)
- Never leave machines unattended during remote operation
- Verify E-stop and safety systems are functional

## License

[MIT](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/LICENSE)
