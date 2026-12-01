#!/bin/bash
# Generate package-specific READMEs for npm and crates.io from the root README.
# These are auto-generated so registry pages show proper documentation.
# Usage: ./scripts/generate-package-readmes.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

REPO_URL="https://github.com/dougcalobrisi/linuxcnc-grpc"
BLOB_URL="$REPO_URL/blob/main"

README="$PROJECT_ROOT/README.md"

# Extract badges (lines starting with [![)
get_badges() {
    sed -n '/^\[!\[/p' "$README"
}

# Extract the intro paragraph and Why gRPC section
get_intro() {
    sed -n '/^gRPC interface/,/^## Running the Server/{ /^## Running the Server/d; p; }' "$README"
}

# Common tail for all package READMEs
write_tail() {
    local lang_name="$1"
    local examples_dir="$2"
    local extra_examples="${3:-}"
    cat << EOF

## Examples

See the [examples directory]($BLOB_URL/examples/$examples_dir) for complete $lang_name examples:

- \`get_status\` — Poll machine status
- \`stream_status\` — Real-time status streaming
- \`jog_axis\` — Jog axes with keyboard
- \`mdi_command\` — Execute G-code via MDI
- \`hal_query\` — Query HAL pins/signals
- \`upload_file\` — Upload, list, delete G-code files
${extra_examples}
## Services

- **LinuxCNCService** — Machine control: status, jogging, MDI, program execution, file management
- **HalService** — HAL introspection: query pins, signals, parameters (read-only)

## Documentation

See the [full documentation]($BLOB_URL/docs) for server setup, API reference, and tutorials.

## Safety Warning

This package communicates with a gRPC server that controls real CNC machinery. Ensure proper safety measures:

- Use only on trusted networks
- Implement authentication in production (gRPC supports TLS/mTLS)
- Never leave machines unattended during remote operation
- Verify E-stop and safety systems are functional

## License

[MIT]($BLOB_URL/LICENSE)
EOF
}

# --- Node.js README ---
{
    echo '<!-- AUTO-GENERATED from root README.md — do not edit directly -->'
    echo '<!-- Regenerate with: ./scripts/generate-package-readmes.sh -->'
    echo ''
    echo '# linuxcnc-grpc'
    echo ''
    get_badges
    echo ''
    get_intro
    cat << 'EOF'
## Installation

```bash
npm install linuxcnc-grpc
```

> [npm package](https://www.npmjs.com/package/linuxcnc-grpc)

EOF
    # Extract the TypeScript code example from the README
    sed -n '/^```typescript/,/^```$/p' "$README"
    cat << 'EOF'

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
EOF
    write_tail "Node.js/TypeScript" "node" "- \`websocket_status\` — Status through the WebSocket bridge (browser client)
"
} > "$PROJECT_ROOT/packages/node/README.md"

# --- Rust README ---
{
    echo '<!-- AUTO-GENERATED from root README.md — do not edit directly -->'
    echo '<!-- Regenerate with: ./scripts/generate-package-readmes.sh -->'
    echo ''
    echo '# linuxcnc-grpc'
    echo ''
    get_badges
    echo ''
    get_intro
    cat << 'EOF'
## Installation

Add to `Cargo.toml`:

> [crates.io](https://crates.io/crates/linuxcnc-grpc)

EOF
    # Extract the Rust toml block
    sed -n '/^```toml/,/^```$/p' "$README"
    echo ''
    # Extract the Rust code block
    sed -n '/^```rust/,/^```$/p' "$README"
    write_tail "Rust" "rust"
} > "$PROJECT_ROOT/packages/rust/README.md"

echo "Generated packages/node/README.md"
echo "Generated packages/rust/README.md"
