/**
 * The browser client (`linuxcnc-grpc/browser`) against the Python mock
 * server's WebSocket bridge (`tests/mock_server.py --websocket-port`), using
 * the runtime's global WebSocket (Node 22 and later).
 *
 * The same file runs the 64-bit and timestamp decoding checks of
 * int64.test.ts against the browser codecs; those need no server.
 */

import { ChildProcess, spawn } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import * as browserHal from '../browser/hal';
import * as browserLinuxcnc from '../browser/linuxcnc';
import {
  ExecState,
  GrpcStatusCode,
  LinuxCNCWebSocketClient,
  TaskMode,
  TaskState,
  WebSocketRpcError,
} from '../browser';
import { describeSixtyFourBitDecoding } from './int64-checks';

const fixturesPath = path.join(__dirname, '../../../../tests/fixtures');
const linuxcncFixture = JSON.parse(
  fs.readFileSync(path.join(fixturesPath, 'linuxcnc_status.json'), 'utf-8')
);
const halFixture = JSON.parse(fs.readFileSync(path.join(fixturesPath, 'hal_status.json'), 'utf-8'));

const MOCK_SERVER_SCRIPT = path.join(__dirname, '../../../../tests/mock_server.py');
const STARTUP_TIMEOUT_MS = 10000;

interface RunningMockServer {
  process: ChildProcess;
  grpcPort: number;
  websocketPort: number;
}

/**
 * Starts the mock server with its WebSocket bridge, both on ports the OS
 * picks (`--port 0 --websocket-port 0`), and reads the ports it bound from
 * the lines `READY:<port>` and `WEBSOCKET_READY:<port>`. Fails at once, with
 * the server's stderr, if the process exits first (for example on a mock
 * server without the flag). `extraArguments` go to the mock as they are
 * (`--disconnected`).
 */
async function startMockServerWithBridge(extraArguments: string[] = []): Promise<RunningMockServer> {
  const mockServer = spawn(
    'python3',
    [MOCK_SERVER_SCRIPT, '--host', '127.0.0.1', '--port', '0', '--websocket-port', '0', ...extraArguments],
    { stdio: ['pipe', 'pipe', 'pipe'] }
  );

  return new Promise<RunningMockServer>((resolve, reject) => {
    let stdoutSoFar = '';
    let stderrSoFar = '';
    let reportedGrpcPort: number | undefined;
    const startupTimer = setTimeout(() => {
      mockServer.kill();
      reject(new Error(`Mock server did not print WEBSOCKET_READY in time. stderr:\n${stderrSoFar}`));
    }, STARTUP_TIMEOUT_MS);

    mockServer.stdout?.on('data', (chunk: Buffer) => {
      stdoutSoFar += chunk.toString();
      for (const line of stdoutSoFar.split(/\r?\n/)) {
        const grpcReadyMatch = /^READY:(\d+)$/.exec(line.trim());
        if (grpcReadyMatch !== null) {
          reportedGrpcPort = Number(grpcReadyMatch[1]);
        }
        const websocketReadyMatch = /^WEBSOCKET_READY:(\d+)$/.exec(line.trim());
        if (websocketReadyMatch !== null && reportedGrpcPort !== undefined) {
          clearTimeout(startupTimer);
          resolve({ process: mockServer, grpcPort: reportedGrpcPort, websocketPort: Number(websocketReadyMatch[1]) });
          return;
        }
      }
    });
    mockServer.stderr?.on('data', (chunk: Buffer) => {
      stderrSoFar += chunk.toString();
    });
    mockServer.on('exit', (exitCode, signalName) => {
      clearTimeout(startupTimer);
      reject(
        new Error(
          `Mock server exited (code ${exitCode}, signal ${signalName}) before WEBSOCKET_READY. stderr:\n${stderrSoFar}`
        )
      );
    });
    mockServer.on('error', (spawnError) => {
      clearTimeout(startupTimer);
      reject(spawnError);
    });
  });
}

async function expectRpcError(promise: Promise<unknown>, code: number): Promise<WebSocketRpcError> {
  const error = await promise.then(
    () => {
      throw new Error('expected the call to fail');
    },
    (failure: unknown) => failure
  );
  expect(error).toBeInstanceOf(WebSocketRpcError);
  expect((error as WebSocketRpcError).code).toBe(code);
  return error as WebSocketRpcError;
}

describeSixtyFourBitDecoding('browser codecs', { ...browserHal, ...browserLinuxcnc });

describe('LinuxCNCWebSocketClient against the mock server', () => {
  let mockServer: ChildProcess | undefined;
  let client: LinuxCNCWebSocketClient;

  beforeAll(async () => {
    const runningMockServer = await startMockServerWithBridge();
    mockServer = runningMockServer.process;
    client = new LinuxCNCWebSocketClient(`ws://127.0.0.1:${runningMockServer.websocketPort}`);
    await client.opened();
  }, STARTUP_TIMEOUT_MS + 2000);

  afterAll(() => {
    client?.close();
    mockServer?.kill();
  });

  it('LinuxCNCService.GetStatus returns the fixture', async () => {
    const status = await client.linuxcnc.getStatus({}, { timeoutMs: 5000 });

    expect(status.task?.taskMode).toBe(TaskMode.MODE_MANUAL);
    expect(status.task?.taskState).toBe(TaskState.STATE_ON);
    expect(status.task?.execState).toBe(ExecState.EXEC_DONE);
    expect(status.task?.echoSerialNumber).toBe(linuxcncFixture.task.echo_serial_number);
    expect(status.trajectory?.joints).toBe(linuxcncFixture.trajectory.joints);
    expect(status.trajectory?.enabled).toBe(linuxcncFixture.trajectory.enabled);
    expect(status.position?.actualPosition?.x).toBe(linuxcncFixture.position.actual_position.x);
    expect(status.position?.actualPosition?.y).toBe(linuxcncFixture.position.actual_position.y);
    expect(status.position?.actualPosition?.z).toBe(linuxcncFixture.position.actual_position.z);
    expect(status.joints).toHaveLength(3);
    status.joints.forEach((joint, jointIndex) => {
      expect(joint.homed).toBe(linuxcncFixture.joints[jointIndex].homed);
    });
    expect(status.tool?.toolInSpindle).toBe(linuxcncFixture.tool.tool_in_spindle);
  });

  it('LinuxCNCService.GetServerInfo returns the mock versions', async () => {
    const serverInfo = await client.linuxcnc.getServerInfo({}, { timeoutMs: 5000 });

    expect(serverInfo.serverVersion).toBe('0.0.0-mock');
    expect(serverInfo.linuxcncConnected).toBe(true);
    expect(serverInfo.linuxcncVersion).toBe('2.9.0-mock');
  });

  it('HalService.GetSystemStatus returns the fixture', async () => {
    const status = await client.hal.getSystemStatus({}, { timeoutMs: 5000 });

    expect(status.isSim).toBe(halFixture.is_sim);
    expect(status.isUserspace).toBe(halFixture.is_userspace);
    expect(status.kernelVersion).toBe(halFixture.kernel_version);
    expect(status.pins).toHaveLength(halFixture.pins.length);
    expect(status.signals).toHaveLength(halFixture.signals.length);
    expect(status.components).toHaveLength(halFixture.components.length);
  });

  it('a stream yields updates and is cancelled when the loop is left', async () => {
    const statusStream = client.linuxcnc.streamStatus({ intervalMs: 20 });
    let receivedUpdates = 0;
    for await (const update of statusStream) {
      expect(update.task?.taskState).toBe(TaskState.STATE_ON);
      receivedUpdates += 1;
      if (receivedUpdates === 3) {
        break;
      }
    }
    expect(receivedUpdates).toBe(3);

    // The connection carries on after the cancel.
    const status = await client.linuxcnc.getStatus({}, { timeoutMs: 5000 });
    expect(status.task?.taskMode).toBe(TaskMode.MODE_MANUAL);
  });

  it('a stream is cancelled by an AbortSignal', async () => {
    const abortController = new AbortController();
    const statusStream = client.hal.streamStatus({ intervalMs: 20 }, { signal: abortController.signal });
    const iterator = statusStream[Symbol.asyncIterator]();
    expect((await iterator.next()).done).toBe(false);

    abortController.abort();
    await expectRpcError(iterator.next(), GrpcStatusCode.CANCELLED);
  });

  it('passes an error status through: WatchValues with no names is INVALID_ARGUMENT', async () => {
    const watchStream = client.hal.watchValues({ names: [] }, { timeoutMs: 5000 });
    const error = await expectRpcError(
      watchStream[Symbol.asyncIterator]().next(),
      GrpcStatusCode.INVALID_ARGUMENT
    );
    expect(error.details).not.toBe('');
  });

  it('an unknown method is UNIMPLEMENTED', async () => {
    await expectRpcError(
      client.callUnary('/linuxcnc.LinuxCNCService/NoSuchMethod', new Uint8Array(), { timeoutMs: 5000 }),
      GrpcStatusCode.UNIMPLEMENTED
    );
  });

  it('answers a unary call while a stream is open on the same socket', async () => {
    const statusStream = client.linuxcnc.streamStatus({ intervalMs: 20 });
    const iterator = statusStream[Symbol.asyncIterator]();
    expect((await iterator.next()).done).toBe(false);

    const pins = await client.hal.queryPins({ pattern: '*' }, { timeoutMs: 5000 });
    expect(pins.success).toBe(true);
    expect(pins.pins.length).toBeGreaterThan(0);

    expect((await iterator.next()).done).toBe(false);
    await iterator.return?.();
  });

  it('a deadline that passes is DEADLINE_EXCEEDED', async () => {
    const watchStream = client.hal.watchValues(
      { names: [halFixture.pins[0].name] },
      { timeoutMs: 200 }
    );
    await expectRpcError(watchStream[Symbol.asyncIterator]().next(), GrpcStatusCode.DEADLINE_EXCEEDED);
  });

  it('a request larger than the bridge takes fails alone, and the connection stays open', async () => {
    const statusStream = client.linuxcnc.streamStatus({ intervalMs: 50 });
    const iterator = statusStream[Symbol.asyncIterator]();
    expect((await iterator.next()).done).toBe(false);
    // 4 Mi characters, under the server's upload cap in characters, but 12 MiB of UTF-8.
    const upload = client.linuxcnc.uploadFile({ filename: 'too-large.ngc', content: '\u20ac'.repeat(4 * 1024 * 1024) });
    const error = await expectRpcError(upload, GrpcStatusCode.RESOURCE_EXHAUSTED);
    expect(error.details).toMatch(/Nothing was sent/);
    expect((await iterator.next()).done).toBe(false);
    const serverInfo = await client.linuxcnc.getServerInfo({}, { timeoutMs: 5000 });
    expect(serverInfo.serverVersion).not.toBe('');
    expect(client.isClosed).toBe(false);
    await iterator.return?.();
  });
});

describe('LinuxCNCWebSocketClient when the server goes away', () => {
  let mockServer: ChildProcess | undefined;

  afterAll(() => {
    mockServer?.kill('SIGKILL');
  });

  it('fails the running calls and later calls with UNAVAILABLE', async () => {
    const runningMockServer = await startMockServerWithBridge();
    mockServer = runningMockServer.process;
    const client = new LinuxCNCWebSocketClient(`ws://127.0.0.1:${runningMockServer.websocketPort}`);
    await client.opened();

    const statusStream = client.linuxcnc.streamStatus({ intervalMs: 20 });
    const iterator = statusStream[Symbol.asyncIterator]();
    expect((await iterator.next()).done).toBe(false);
    // An accepted stream that never sends anything, so its read is still waiting.
    const silentWatch = client.hal.watchValues({ names: [halFixture.pins[0].name] });
    const waitingWatchRead = silentWatch[Symbol.asyncIterator]().next();

    mockServer.kill('SIGKILL');

    await expectRpcError(waitingWatchRead, GrpcStatusCode.UNAVAILABLE);
    // The stream may still hand out updates that arrived before the close.
    for (;;) {
      const nextRead = iterator.next();
      const outcome = await nextRead.then(
        (result) => ({ result }),
        (failure: unknown) => ({ failure })
      );
      if ('failure' in outcome) {
        expect(outcome.failure).toBeInstanceOf(WebSocketRpcError);
        expect((outcome.failure as WebSocketRpcError).code).toBe(GrpcStatusCode.UNAVAILABLE);
        break;
      }
      expect(outcome.result.done).toBe(false);
    }
    const closedError = await expectRpcError(client.linuxcnc.getStatus(), GrpcStatusCode.UNAVAILABLE);
    // A transport failure carries no reason from the server.
    expect(closedError.reason).toBe('');
    expect(client.isClosed).toBe(true);
  }, STARTUP_TIMEOUT_MS + 5000);
});

describe('LinuxCNCWebSocketClient against a mock server waiting for LinuxCNC', () => {
  let mockServer: ChildProcess | undefined;
  let client: LinuxCNCWebSocketClient;

  beforeAll(async () => {
    const runningMockServer = await startMockServerWithBridge(['--disconnected']);
    mockServer = runningMockServer.process;
    client = new LinuxCNCWebSocketClient(`ws://127.0.0.1:${runningMockServer.websocketPort}`);
    await client.opened();
  }, STARTUP_TIMEOUT_MS + 2000);

  afterAll(() => {
    client?.close();
    mockServer?.kill();
  });

  it('a unary call carries the not-connected reason of the trailing metadata', async () => {
    const error = await expectRpcError(client.linuxcnc.getStatus({}, { timeoutMs: 5000 }), GrpcStatusCode.UNAVAILABLE);
    expect(error.reason).toBe('not-connected');
  });

  it('a stream carries it too', async () => {
    const stream = client.linuxcnc.streamStatus({ intervalMs: 20 }, { timeoutMs: 5000 });
    const error = await expectRpcError(stream[Symbol.asyncIterator]().next(), GrpcStatusCode.UNAVAILABLE);
    expect(error.reason).toBe('not-connected');
  });

  it('a call that needs no LinuxCNC still answers, and a refused one has no reason', async () => {
    const serverInfo = await client.linuxcnc.getServerInfo({}, { timeoutMs: 5000 });
    expect(serverInfo.linuxcncConnected).toBe(false);
    const refusal = await expectRpcError(
      client.callUnary('/linuxcnc.LinuxCNCService/NoSuchMethod', new Uint8Array(0), { timeoutMs: 5000 }),
      GrpcStatusCode.UNIMPLEMENTED
    );
    expect(refusal.reason).toBe('');
  });
});
