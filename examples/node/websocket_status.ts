/**
 * WebSocket Status Example
 *
 * Reads the machine status through the server's WebSocket bridge instead of
 * the gRPC port, with the browser client from "linuxcnc-grpc/browser": one
 * GetStatus, then a few StreamStatus updates. It sends no commands. The same
 * client code runs in a web page.
 *
 * The server must be started with --websocket-port. Needs Node.js 22 or
 * newer, for the global WebSocket. The example uses the package in this
 * checkout, so build it first: cd packages/node && npm install && npm run build
 *
 * Usage:
 *   npx tsx websocket_status.ts --url ws://HOST:PORT [--updates 5] [--interval 500]
 */

import { program } from "commander";
import {
  GrpcStatusCode,
  LinuxCNCWebSocketClient,
  WebSocketRpcError,
  taskModeToJSON,
  taskStateToJSON,
} from "linuxcnc-grpc/browser";

const RPC_TIMEOUT_MS = 5000;

// The server accepts intervals up to 60 seconds.
const MIN_INTERVAL_MS = 1;
const MAX_INTERVAL_MS = 60000;

// Time the stream gets beyond one interval per update: the first update comes
// at once, so this is room for a slow start.
const STREAM_DEADLINE_MARGIN_MS = 5000;
// The largest timeoutMs a call takes (a uint32 on the wire).
const MAX_TIMEOUT_MS = 2 ** 32 - 1;
const MAX_STREAM_DURATION_MS = MAX_TIMEOUT_MS - STREAM_DEADLINE_MARGIN_MS;

program
  .requiredOption("--url <url>", "WebSocket bridge URL, for example ws://localhost:8080")
  .option("--updates <count>", "Number of streamed updates to print", "5")
  .option("--interval <interval>", "Update interval in milliseconds, 1 to 60000", "500")
  .parse();

const opts = program.opts();
// Number(), not parseInt(): "100abc" must not pass as 100.
const updateCount = opts.updates.trim() === "" ? NaN : Number(opts.updates);
const intervalMs = opts.interval.trim() === "" ? NaN : Number(opts.interval);

if (!Number.isInteger(updateCount) || updateCount < 1) {
  console.error("Error: --updates must be a whole number, at least 1");
  process.exit(1);
}
if (!Number.isInteger(intervalMs) || intervalMs < MIN_INTERVAL_MS || intervalMs > MAX_INTERVAL_MS) {
  console.error("Error: --interval must be a whole number of milliseconds from 1 to 60000");
  process.exit(1);
}
if (updateCount * intervalMs > MAX_STREAM_DURATION_MS) {
  console.error(
    `Error: --updates times --interval must be at most ${MAX_STREAM_DURATION_MS} ms ` +
      `(about 49 days), the longest deadline a call takes`
  );
  process.exit(1);
}

function formatPosition(position: { x: number; y: number; z: number } | undefined): string {
  if (!position) return "no position";
  return `X:${position.x.toFixed(3).padStart(8)} Y:${position.y.toFixed(3).padStart(8)} Z:${position.z.toFixed(3).padStart(8)}`;
}

const client = new LinuxCNCWebSocketClient(opts.url);
// Aborting this signal cancels the call it is passed to.
const interrupted = new AbortController();
process.on("SIGINT", () => interrupted.abort());
const streamDeadlineMs = updateCount * intervalMs + STREAM_DEADLINE_MARGIN_MS;
// What the running call waits for, for the message if its deadline passes.
let waitingFor = "";

/**
 * Options for a call with this deadline. The deadline counts from the call,
 * also while the connection is still opening, and the client gives the call
 * up by itself if no answer comes at all, so no timer is needed here.
 */
function withDeadline(timeoutMs: number, description: string) {
  waitingFor = description;
  return { timeoutMs, signal: interrupted.signal };
}

try {
  // A unary call, with a deadline. Requests are plain objects, and fields left
  // out take their default values.
  const status = await client.linuxcnc.getStatus(
    {},
    withDeadline(RPC_TIMEOUT_MS, `answer to GetStatus within ${RPC_TIMEOUT_MS} ms`)
  );
  console.log(`Connected to ${opts.url}`);
  if (status.task) {
    console.log(`  Mode:  ${taskModeToJSON(status.task.taskMode)}`);
    console.log(`  State: ${taskStateToJSON(status.task.taskState)}`);
  }
  console.log(`  Position: ${formatPosition(status.position?.actualPosition)}`);

  // A stream: take a few updates, with a deadline so that a stream that sends
  // nothing cannot keep the example waiting. Leaving the loop cancels the
  // stream.
  console.log(`\nStreaming ${updateCount} updates (interval: ${intervalMs}ms)`);
  const updates = client.linuxcnc.streamStatus(
    { intervalMs },
    withDeadline(streamDeadlineMs, `${updateCount} updates within ${streamDeadlineMs} ms`)
  );
  let received = 0;
  for await (const update of updates) {
    received++;
    const velocity = update.trajectory?.currentVel ?? 0;
    console.log(
      `  [${received}] ${formatPosition(update.position?.actualPosition)} V:${velocity.toFixed(2).padStart(7)}`
    );
    if (received === updateCount) {
      break;
    }
  }
  if (received < updateCount && !interrupted.signal.aborted) {
    console.error(`The stream ended after ${received} of ${updateCount} updates`);
    process.exitCode = 1;
  }
} catch (error) {
  // Ctrl+C cancels the call, which is not a failure.
  if (!interrupted.signal.aborted) {
    if (error instanceof WebSocketRpcError && error.code === GrpcStatusCode.DEADLINE_EXCEEDED) {
      console.error(`Error: no ${waitingFor}`);
    } else if (error instanceof WebSocketRpcError) {
      // The message is "<status name>: <details>". A connection that could
      // not be opened, or was lost, is UNAVAILABLE.
      console.error(`RPC error: ${error.message}`);
    } else {
      console.error(`Error: ${error}`);
    }
    process.exitCode = 1;
  }
} finally {
  client.close();
}
