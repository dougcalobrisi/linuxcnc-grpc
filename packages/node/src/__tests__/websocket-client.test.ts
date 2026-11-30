/**
 * The browser client's framing, against a fake WebSocket: what it sends for
 * each call, how it routes the server's frames by call id, cancellation,
 * errors and the connection going away. No server is needed; the live tests
 * against the mock server's bridge are in websocket.test.ts.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  GetStatusRequest,
  HalSystemStatus,
  JogType,
  LinuxCNCCommand,
  LinuxCNCStatus,
  SpindleCommand,
  TaskMode,
  TaskState,
} from '../browser';
import {
  DEFAULT_MAX_BUFFERED_STREAM_MESSAGES,
  DEFAULT_MAX_MESSAGE_BYTES,
  GrpcStatusCode,
  LOCAL_DEADLINE_MARGIN_MS,
  LinuxCNCWebSocketClient,
  OUTGOING_BUFFER_THRESHOLD_BYTES,
  OUTGOING_QUEUE_POLL_INTERVAL_MS,
  WEBSOCKET_SUBPROTOCOL,
  WebSocketLike,
  WebSocketRpcError,
  type DeepPartial,
} from '../browser/client';
import { ClientFrame, ServerFrame } from '../browser/websocket';

type SocketEventListener = (event: any) => void;

/** Records what the client sends and lets a test play the server. */
class FakeWebSocket implements WebSocketLike {
  static createdSockets: FakeWebSocket[] = [];

  binaryType = 'blob';
  readyState = 0;
  readonly sentFrames: ClientFrame[] = [];
  readonly closeCalls: Array<{ code?: number; reason?: string }> = [];
  /** Runs inside send(), after the frame is recorded, as a reentrant adapter or listener could. */
  duringSend: ((sentFrame: ClientFrame) => void) | undefined;
  private readonly listenersByType = new Map<string, SocketEventListener[]>();

  constructor(
    readonly url: string,
    readonly protocols?: string | string[]
  ) {
    FakeWebSocket.createdSockets.push(this);
  }

  addEventListener(type: string, listener: SocketEventListener): void {
    const listeners = this.listenersByType.get(type) ?? [];
    listeners.push(listener);
    this.listenersByType.set(type, listeners);
  }

  send(data: Uint8Array): void {
    if (this.readyState !== 1) {
      throw new Error('InvalidStateError: send() while not open');
    }
    const sentFrame = ClientFrame.decode(data);
    this.sentFrames.push(sentFrame);
    this.duringSend?.(sentFrame);
  }

  close(code?: number, reason?: string): void {
    this.closeCalls.push({ code, reason });
    this.readyState = 2;
  }

  // --- the server's side ---

  acceptConnection(): void {
    this.readyState = 1;
    this.emit('open', {});
  }

  deliverFrame(frame: DeepPartial<ServerFrame>): void {
    const frameBytes = ServerFrame.encode(ServerFrame.fromPartial(frame)).finish();
    // As a browser delivers it with binaryType 'arraybuffer'.
    this.deliverRaw(frameBytes.buffer.slice(frameBytes.byteOffset, frameBytes.byteOffset + frameBytes.byteLength));
  }

  deliverRaw(data: unknown): void {
    this.emit('message', { data });
  }

  closeFromServer(code = 1006, reason = ''): void {
    this.readyState = 3;
    this.emit('close', { code, reason });
  }

  private emit(type: string, event: unknown): void {
    for (const listener of this.listenersByType.get(type) ?? []) {
      listener(event);
    }
  }
}

function connectedClient(): { client: LinuxCNCWebSocketClient; socket: FakeWebSocket } {
  const client = new LinuxCNCWebSocketClient('ws://bridge.test:50052', { WebSocket: FakeWebSocket });
  const socket = FakeWebSocket.createdSockets[FakeWebSocket.createdSockets.length - 1];
  socket.acceptConnection();
  return { client, socket };
}

function encodedStatus(taskMode: TaskMode): Uint8Array {
  return LinuxCNCStatus.encode(LinuxCNCStatus.fromPartial({ task: { taskMode } })).finish();
}

/** Lets queued promise callbacks and microtasks run. */
function settleMicrotasks(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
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

afterEach(() => {
  FakeWebSocket.createdSockets = [];
  vi.unstubAllGlobals();
});

describe('connecting', () => {
  it('asks for the subprotocol and binary messages as ArrayBuffer', () => {
    const { socket } = connectedClient();
    expect(socket.url).toBe('ws://bridge.test:50052');
    expect(socket.protocols).toBe(WEBSOCKET_SUBPROTOCOL);
    expect(WEBSOCKET_SUBPROTOCOL).toBe('linuxcnc-grpc.v1');
    expect(socket.binaryType).toBe('arraybuffer');
  });

  it('uses the global WebSocket by default', () => {
    vi.stubGlobal('WebSocket', FakeWebSocket);
    new LinuxCNCWebSocketClient('ws://default.test');
    expect(FakeWebSocket.createdSockets.map((socket) => socket.url)).toEqual(['ws://default.test']);
  });

  it('says so when there is no WebSocket', () => {
    vi.stubGlobal('WebSocket', undefined);
    expect(() => new LinuxCNCWebSocketClient('ws://none.test')).toThrow(/options\.WebSocket/);
  });

  it('holds calls made before the connection is open and sends them in order on open', async () => {
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: FakeWebSocket });
    const socket = FakeWebSocket.createdSockets[0];
    const firstCall = client.linuxcnc.getStatus();
    const secondCall = client.hal.getSystemStatus();
    expect(socket.sentFrames).toEqual([]);

    socket.acceptConnection();
    await client.opened();
    expect(socket.sentFrames.map((frame) => frame.start?.method)).toEqual([
      '/linuxcnc.LinuxCNCService/GetStatus',
      '/hal.HalService/GetSystemStatus',
    ]);

    socket.deliverFrame({ callId: socket.sentFrames[0].callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId: socket.sentFrames[0].callId, end: { statusCode: 0 } });
    socket.deliverFrame({
      callId: socket.sentFrames[1].callId,
      message: HalSystemStatus.encode(HalSystemStatus.fromPartial({ isSim: true })).finish(),
    });
    socket.deliverFrame({ callId: socket.sentFrames[1].callId, end: { statusCode: 0 } });
    expect((await firstCall).task?.taskMode).toBe(TaskMode.MODE_AUTO);
    expect((await secondCall).isSim).toBe(true);
  });

  it('fails opened() and the waiting calls with UNAVAILABLE when the connection never opens', async () => {
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: FakeWebSocket });
    const socket = FakeWebSocket.createdSockets[0];
    const waitingCall = client.linuxcnc.getStatus();
    socket.closeFromServer(1006);
    await expectRpcError(client.opened(), GrpcStatusCode.UNAVAILABLE);
    const error = await expectRpcError(waitingCall, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toContain('1006');
  });
});

describe('unary calls', () => {
  it('send the method, the encoded request and no timeout unless one is given', () => {
    const { client, socket } = connectedClient();
    void client.linuxcnc.getStatus().catch(() => {});
    void client.linuxcnc.getStatus({}, { timeoutMs: 2500 }).catch(() => {});

    const [withoutTimeout, withTimeout] = socket.sentFrames;
    expect(withoutTimeout.start?.method).toBe('/linuxcnc.LinuxCNCService/GetStatus');
    expect(GetStatusRequest.decode(withoutTimeout.start!.request)).toEqual(GetStatusRequest.create());
    expect(withoutTimeout.start?.timeoutMs).toBeUndefined();
    expect(withTimeout.start?.timeoutMs).toBe(2500);
    client.close();
  });

  it('encode the request fields given as an object literal', () => {
    const { client, socket } = connectedClient();
    void client.hal.queryPins({ pattern: 'axis.*' });
    expect(socket.sentFrames[0].start?.method).toBe('/hal.HalService/QueryPins');
    // QueryPinsCommand.pattern is field 1, a string.
    expect(Array.from(socket.sentFrames[0].start!.request)).toEqual([
      10,
      6,
      ...new TextEncoder().encode('axis.*'),
    ]);
  });

  it('resolve with the decoded response', async () => {
    const { client, socket } = connectedClient();
    const statusCall = client.linuxcnc.getStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverFrame({ callId, headers: {} });
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_MDI) });
    socket.deliverFrame({ callId, end: { statusCode: 0, statusMessage: '' } });
    expect((await statusCall).task?.taskMode).toBe(TaskMode.MODE_MDI);
  });

  it('reject with the status code and details of the end frame', async () => {
    const { client, socket } = connectedClient();
    const uploadCall = client.linuxcnc.uploadFile({ filename: '../escape.ngc', content: 'G0' });
    socket.deliverFrame({
      callId: socket.sentFrames[0].callId,
      end: { statusCode: GrpcStatusCode.INVALID_ARGUMENT, statusMessage: 'path traversal' },
    });
    const error = await expectRpcError(uploadCall, GrpcStatusCode.INVALID_ARGUMENT);
    expect(error.details).toBe('path traversal');
    expect(error).toBeInstanceOf(Error);
    expect(error.message).toBe('INVALID_ARGUMENT: path traversal');
  });

  it('reject with INTERNAL when the server ends OK without a response', async () => {
    const { client, socket } = connectedClient();
    const statusCall = client.linuxcnc.getStatus();
    socket.deliverFrame({ callId: socket.sentFrames[0].callId, end: { statusCode: 0 } });
    await expectRpcError(statusCall, GrpcStatusCode.INTERNAL);
  });

  it('refuse a timeout CallStart.timeout_ms cannot carry, sending nothing', async () => {
    const { client, socket } = connectedClient();
    for (const badTimeout of [-1, 1.5, Number.NaN, Number.POSITIVE_INFINITY, 2 ** 32]) {
      await expect(client.linuxcnc.getStatus({}, { timeoutMs: badTimeout })).rejects.toBeInstanceOf(RangeError);
    }
    void client.linuxcnc.getStatus({}, { timeoutMs: 2 ** 32 - 1 }).catch(() => {});
    expect(socket.sentFrames.map((frame) => frame.start?.timeoutMs)).toEqual([2 ** 32 - 1]);
    client.close();
  });

  it('are cancelled by an AbortSignal: CANCELLED at once, one cancel frame, listener removed', async () => {
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    const removeListenerSpy = vi.spyOn(abortController.signal, 'removeEventListener');
    const waitCall = client.linuxcnc.waitComplete({}, { signal: abortController.signal });
    const callId = socket.sentFrames[0].callId;

    abortController.abort();
    await expectRpcError(waitCall, GrpcStatusCode.CANCELLED);
    expect(socket.sentFrames[1]).toEqual({ callId, start: undefined, cancel: {} });
    expect(removeListenerSpy).toHaveBeenCalledWith('abort', expect.any(Function));

    // The server's own end for the call changes nothing and sends nothing.
    socket.deliverFrame({ callId, end: { statusCode: GrpcStatusCode.CANCELLED } });
    expect(socket.sentFrames).toHaveLength(2);
  });

  it('with an AbortSignal that has already fired are not started', async () => {
    const { client, socket } = connectedClient();
    await expectRpcError(
      client.linuxcnc.getStatus({}, { signal: AbortSignal.abort() }),
      GrpcStatusCode.CANCELLED
    );
    expect(socket.sentFrames).toEqual([]);
  });

  it('remove their abort listener when they finish', async () => {
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    const removeListenerSpy = vi.spyOn(abortController.signal, 'removeEventListener');
    const statusCall = client.linuxcnc.getStatus({}, { signal: abortController.signal });
    const callId = socket.sentFrames[0].callId;
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_MANUAL) });
    socket.deliverFrame({ callId, end: { statusCode: 0 } });
    await statusCall;
    expect(removeListenerSpy).toHaveBeenCalledWith('abort', expect.any(Function));
    abortController.abort();
    expect(socket.sentFrames).toHaveLength(1);
  });

  it('by method name answer with the raw response bytes', async () => {
    const { client, socket } = connectedClient();
    const rawCall = client.callUnary('/grpc.health.v1.Health/Check', new Uint8Array([10, 0]));
    expect(socket.sentFrames[0].start?.method).toBe('/grpc.health.v1.Health/Check');
    expect(Array.from(socket.sentFrames[0].start!.request)).toEqual([10, 0]);
    socket.deliverFrame({ callId: socket.sentFrames[0].callId, message: new Uint8Array([8, 1]) });
    socket.deliverFrame({ callId: socket.sentFrames[0].callId, end: { statusCode: 0 } });
    expect(Array.from(await rawCall)).toEqual([8, 1]);
  });
});

describe('server-streaming calls', () => {
  it('yield each message and end when the server ends OK', async () => {
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus({ intervalMs: 50 });
    const callId = socket.sentFrames[0].callId;
    expect(socket.sentFrames[0].start?.method).toBe('/linuxcnc.LinuxCNCService/StreamStatus');

    socket.deliverFrame({ callId, headers: {} });
    await statusStream.accepted;
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_MANUAL) });
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId, end: { statusCode: 0 } });

    const receivedModes: Array<TaskMode | undefined> = [];
    for await (const status of statusStream) {
      receivedModes.push(status.task?.taskMode);
    }
    expect(receivedModes).toEqual([TaskMode.MODE_MANUAL, TaskMode.MODE_AUTO]);
  });

  it('yield the messages before a failure and then throw it', async () => {
    const { client, socket } = connectedClient();
    const watchStream = client.hal.watchValues({ names: ['a'] });
    const callId = socket.sentFrames[0].callId;
    socket.deliverFrame({ callId, message: new Uint8Array() });
    socket.deliverFrame({
      callId,
      end: { statusCode: GrpcStatusCode.INTERNAL, statusMessage: 'too many failed polls' },
    });

    const iterator = watchStream[Symbol.asyncIterator]();
    expect((await iterator.next()).done).toBe(false);
    const error = await expectRpcError(iterator.next(), GrpcStatusCode.INTERNAL);
    expect(error.details).toBe('too many failed polls');
    expect((await iterator.next()).done).toBe(true);
  });

  it('send one cancel frame when the consumer leaves the loop, and keep the call id until the end frame', async () => {
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus();
    const streamCallId = socket.sentFrames[0].callId;
    socket.deliverFrame({ callId: streamCallId, message: encodedStatus(TaskMode.MODE_MANUAL) });

    for await (const status of statusStream) {
      expect(status.task?.taskMode).toBe(TaskMode.MODE_MANUAL);
      break;
    }
    expect(socket.sentFrames[1]).toEqual({ callId: streamCallId, start: undefined, cancel: {} });
    statusStream.cancel();
    expect(socket.sentFrames).toHaveLength(2);

    // A late message for the cancelled call is dropped, and a new call gets another id.
    socket.deliverFrame({ callId: streamCallId, message: encodedStatus(TaskMode.MODE_AUTO) });
    const statusCall = client.linuxcnc.getStatus();
    const unaryCallId = socket.sentFrames[2].callId;
    expect(unaryCallId).not.toBe(streamCallId);

    socket.deliverFrame({ callId: streamCallId, end: { statusCode: GrpcStatusCode.CANCELLED } });
    socket.deliverFrame({ callId: unaryCallId, message: encodedStatus(TaskMode.MODE_MDI) });
    socket.deliverFrame({ callId: unaryCallId, end: { statusCode: 0 } });
    expect((await statusCall).task?.taskMode).toBe(TaskMode.MODE_MDI);
  });

  it('are cancelled by an AbortSignal: a waiting reader gets CANCELLED', async () => {
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    const errorStream = client.linuxcnc.streamErrors({}, { signal: abortController.signal });
    const iterator = errorStream[Symbol.asyncIterator]();
    const waitingRead = iterator.next();

    abortController.abort();
    await expectRpcError(waitingRead, GrpcStatusCode.CANCELLED);
    expect(socket.sentFrames.map((frame) => frame.cancel !== undefined)).toEqual([false, true]);
  });

  it('send no cancel frame after the call has ended', async () => {
    const { client, socket } = connectedClient();
    const statusStream = client.hal.streamStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverFrame({ callId, end: { statusCode: 0 } });
    for await (const _status of statusStream) {
      throw new Error('no message was sent');
    }
    statusStream.cancel();
    expect(socket.sentFrames).toHaveLength(1);
  });

  it('report accepted on the headers frame, and its failure when the call fails first', async () => {
    const { client, socket } = connectedClient();
    const acceptedStream = client.linuxcnc.streamErrors();
    const refusedStream = client.linuxcnc.streamErrors();
    socket.deliverFrame({ callId: socket.sentFrames[0].callId, headers: {} });
    socket.deliverFrame({
      callId: socket.sentFrames[1].callId,
      end: { statusCode: GrpcStatusCode.FAILED_PRECONDITION, statusMessage: 'error channel off' },
    });
    await acceptedStream.accepted;
    await expectRpcError(refusedStream.accepted, GrpcStatusCode.FAILED_PRECONDITION);
    acceptedStream.cancel();
  });

  it('can be iterated only once', () => {
    const { client } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus();
    statusStream[Symbol.asyncIterator]();
    expect(() => statusStream[Symbol.asyncIterator]()).toThrow(/only once/);
  });

  it('with a bad timeout fail on the first read and send nothing', async () => {
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus({}, { timeoutMs: -5 });
    await expect(statusStream[Symbol.asyncIterator]().next()).rejects.toBeInstanceOf(RangeError);
    expect(socket.sentFrames).toEqual([]);
  });
});

/** A client whose socket is still connecting. */
function connectingClient(options: { maxBufferedStreamMessages?: number } = {}): {
  client: LinuxCNCWebSocketClient;
  socket: FakeWebSocket;
} {
  const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: FakeWebSocket, ...options });
  const socket = FakeWebSocket.createdSockets[FakeWebSocket.createdSockets.length - 1];
  return { client, socket };
}

describe('calls cancelled before the connection is open', () => {
  it('a unary call aborted while connecting is never sent', async () => {
    const { client, socket } = connectingClient();
    const abortController = new AbortController();
    const commandCall = client.linuxcnc.sendCommand(
      { mdi: { command: 'G0 X10' } },
      { signal: abortController.signal }
    );
    abortController.abort();
    await expectRpcError(commandCall, GrpcStatusCode.CANCELLED);

    socket.acceptConnection();
    await client.opened();
    expect(socket.sentFrames).toEqual([]);
  });

  it('a stream cancelled, or left, while connecting is never sent', async () => {
    const { client, socket } = connectingClient();
    const cancelledStream = client.linuxcnc.streamStatus();
    cancelledStream.cancel();
    const leftStream = client.hal.streamStatus();
    await leftStream[Symbol.asyncIterator]().return?.();
    const abortController = new AbortController();
    const abortedStream = client.linuxcnc.streamErrors({}, { signal: abortController.signal });
    abortController.abort();
    await expectRpcError(abortedStream[Symbol.asyncIterator]().next(), GrpcStatusCode.CANCELLED);

    socket.acceptConnection();
    await client.opened();
    expect(socket.sentFrames).toEqual([]);
  });

  it('only the calls not cancelled are sent, in order, and a cancelled call id is free again', async () => {
    const { client, socket } = connectingClient();
    const abortController = new AbortController();
    const firstCall = client.linuxcnc.getStatus();
    const cancelledCall = client.linuxcnc.sendCommand(
      { mdi: { command: 'G0 X10' } },
      { signal: abortController.signal }
    );
    const thirdCall = client.hal.getSystemStatus();
    abortController.abort();
    await expectRpcError(cancelledCall, GrpcStatusCode.CANCELLED);
    const activeCallIds = () => [...(client as unknown as { activeCalls: Map<number, unknown> }).activeCalls.keys()];
    expect(activeCallIds()).toEqual([1, 3]);

    socket.acceptConnection();
    await client.opened();
    expect(socket.sentFrames.map((frame) => frame.start?.method)).toEqual([
      '/linuxcnc.LinuxCNCService/GetStatus',
      '/hal.HalService/GetSystemStatus',
    ]);
    expect(socket.sentFrames.every((frame) => frame.cancel === undefined)).toBe(true);

    // Nothing is waiting on the cancelled call's id: an end frame for it is ignored.
    socket.deliverFrame({ callId: 2, end: { statusCode: 0 } });
    for (const sentFrame of socket.sentFrames) {
      socket.deliverFrame({ callId: sentFrame.callId, message: encodedStatus(TaskMode.MODE_AUTO) });
      socket.deliverFrame({ callId: sentFrame.callId, end: { statusCode: 0 } });
    }
    await firstCall;
    await thirdCall;
  });

  it('a signal that has already fired, or a bad timeout, sends nothing on open', async () => {
    const { client, socket } = connectingClient();
    await expectRpcError(client.linuxcnc.sendCommand({}, { signal: AbortSignal.abort() }), GrpcStatusCode.CANCELLED);
    await expect(client.linuxcnc.sendCommand({}, { timeoutMs: -1 })).rejects.toBeInstanceOf(RangeError);
    const abortedStream = client.linuxcnc.streamStatus({}, { signal: AbortSignal.abort() });
    await expectRpcError(abortedStream[Symbol.asyncIterator]().next(), GrpcStatusCode.CANCELLED);
    const badTimeoutStream = client.linuxcnc.streamStatus({}, { timeoutMs: 1.5 });
    await expect(badTimeoutStream[Symbol.asyncIterator]().next()).rejects.toBeInstanceOf(RangeError);

    socket.acceptConnection();
    await client.opened();
    expect(socket.sentFrames).toEqual([]);
  });

  it('a call cancelled after its start was sent still sends one cancel frame', async () => {
    const { client, socket } = connectingClient();
    const abortController = new AbortController();
    const waitCall = client.linuxcnc.waitComplete({}, { signal: abortController.signal });
    socket.acceptConnection();
    await client.opened();
    abortController.abort();
    await expectRpcError(waitCall, GrpcStatusCode.CANCELLED);
    expect(socket.sentFrames.map((frame) => (frame.start !== undefined ? 'start' : 'cancel'))).toEqual([
      'start',
      'cancel',
    ]);
  });

  it('a held call cancelled from inside send() on open is never sent', async () => {
    const { client, socket } = connectingClient();
    const firstCall = client.linuxcnc.getStatus();
    const abortController = new AbortController();
    const cancelledCall = client.linuxcnc.sendCommand(
      { mdi: { command: 'G0 X10' } },
      { signal: abortController.signal }
    );
    // The flush at open sends the first start; the adapter cancels the second meanwhile.
    socket.duringSend = (sentFrame) => {
      if (sentFrame.callId === 1) {
        abortController.abort();
      }
    };
    socket.acceptConnection();
    await client.opened();
    await expectRpcError(cancelledCall, GrpcStatusCode.CANCELLED);
    expect(socket.sentFrames.map((frame) => [frame.callId, frame.start !== undefined ? 'start' : 'cancel'])).toEqual([
      [1, 'start'],
    ]);
    const activeCallIds = [...(client as unknown as { activeCalls: Map<number, unknown> }).activeCalls.keys()];
    expect(activeCallIds).toEqual([1]);
    socket.deliverFrame({ callId: 1, message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId: 1, end: { statusCode: 0 } });
    await firstCall;
  });

  it('close() while connecting sends nothing, even if the socket opens late', async () => {
    const { client, socket } = connectingClient();
    const statusCall = client.linuxcnc.getStatus();
    const statusStream = client.linuxcnc.streamStatus();
    client.close();
    await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    await expectRpcError(statusStream[Symbol.asyncIterator]().next(), GrpcStatusCode.UNAVAILABLE);
    await expectRpcError(client.opened(), GrpcStatusCode.UNAVAILABLE);
    expect(socket.closeCalls).toEqual([{ code: 1000, reason: '' }]);

    socket.acceptConnection();
    expect(socket.sentFrames).toEqual([]);
  });

  it('a connection that never opens fails the waiting calls and streams, and sends nothing', async () => {
    const { client, socket } = connectingClient();
    const statusCall = client.linuxcnc.getStatus();
    const statusStream = client.linuxcnc.streamStatus();
    const waitingRead = statusStream[Symbol.asyncIterator]().next();
    socket.closeFromServer(1006);
    await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    await expectRpcError(waitingRead, GrpcStatusCode.UNAVAILABLE);
    await expectRpcError(statusStream.accepted, GrpcStatusCode.UNAVAILABLE);
    expect(socket.sentFrames).toEqual([]);
  });
});

describe('several reads waiting on one stream', () => {
  function streamWithTwoWaitingReads() {
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus();
    const callId = socket.sentFrames[0].callId;
    const iterator = statusStream[Symbol.asyncIterator]();
    const firstRead = iterator.next();
    const secondRead = iterator.next();
    return { socket, statusStream, callId, iterator, firstRead, secondRead };
  }

  it('get the messages in the order they asked', async () => {
    const { socket, callId, firstRead, secondRead } = streamWithTwoWaitingReads();
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_MANUAL) });
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    expect((await firstRead).value?.task?.taskMode).toBe(TaskMode.MODE_MANUAL);
    expect((await secondRead).value?.task?.taskMode).toBe(TaskMode.MODE_AUTO);
  });

  it('all end when the server ends the call OK', async () => {
    const { socket, callId, firstRead, secondRead } = streamWithTwoWaitingReads();
    socket.deliverFrame({ callId, end: { statusCode: 0 } });
    expect(await firstRead).toEqual({ done: true, value: undefined });
    expect(await secondRead).toEqual({ done: true, value: undefined });
  });

  it('the first gets the error and the others end', async () => {
    const { socket, callId, firstRead, secondRead } = streamWithTwoWaitingReads();
    socket.deliverFrame({ callId, end: { statusCode: GrpcStatusCode.INTERNAL, statusMessage: 'broken' } });
    await expectRpcError(firstRead, GrpcStatusCode.INTERNAL);
    expect(await secondRead).toEqual({ done: true, value: undefined });
  });

  it('settle on cancel()', async () => {
    const { statusStream, firstRead, secondRead } = streamWithTwoWaitingReads();
    statusStream.cancel();
    await expectRpcError(firstRead, GrpcStatusCode.CANCELLED);
    expect(await secondRead).toEqual({ done: true, value: undefined });
  });

  it('settle when the connection closes', async () => {
    const { socket, firstRead, secondRead } = streamWithTwoWaitingReads();
    socket.closeFromServer(1006);
    await expectRpcError(firstRead, GrpcStatusCode.UNAVAILABLE);
    expect(await secondRead).toEqual({ done: true, value: undefined });
  });

  it('all end on return()', async () => {
    const { iterator, firstRead, secondRead } = streamWithTwoWaitingReads();
    await iterator.return?.();
    expect(await firstRead).toEqual({ done: true, value: undefined });
    expect(await secondRead).toEqual({ done: true, value: undefined });
  });
});

describe('a stream whose reader falls behind', () => {
  function cancelFrameCount(socket: FakeWebSocket): number {
    return socket.sentFrames.filter((frame) => frame.cancel !== undefined).length;
  }

  it('buffers up to the bound, then cancels the call and fails with RESOURCE_EXHAUSTED after the buffered messages', async () => {
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus({}, { maxBufferedMessages: 3 });
    const callId = socket.sentFrames[0].callId;
    const deliveredModes = [TaskMode.MODE_MANUAL, TaskMode.MODE_AUTO, TaskMode.MODE_MDI];
    for (const taskMode of deliveredModes) {
      socket.deliverFrame({ callId, message: encodedStatus(taskMode) });
    }
    expect(cancelFrameCount(socket)).toBe(0);
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    expect(socket.sentFrames[1]).toEqual({ callId, start: undefined, cancel: {} });
    // More messages before the server's end change nothing.
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId, end: { statusCode: GrpcStatusCode.CANCELLED } });

    const iterator = statusStream[Symbol.asyncIterator]();
    const receivedModes: Array<TaskMode | undefined> = [];
    for (let readNumber = 0; readNumber < deliveredModes.length; readNumber += 1) {
      receivedModes.push((await iterator.next()).value?.task?.taskMode);
    }
    expect(receivedModes).toEqual(deliveredModes);
    const error = await expectRpcError(iterator.next(), GrpcStatusCode.RESOURCE_EXHAUSTED);
    expect(error.details).toMatch(/fell behind/);
    expect(error.details).toContain('3');
    expect(await iterator.next()).toEqual({ done: true, value: undefined });
    expect(cancelFrameCount(socket)).toBe(1);
  });

  it('is not hit by a reader that keeps up', async () => {
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus({}, { maxBufferedMessages: 1 });
    const callId = socket.sentFrames[0].callId;
    const iterator = statusStream[Symbol.asyncIterator]();
    for (let messageNumber = 0; messageNumber < 5; messageNumber += 1) {
      const waitingRead = iterator.next();
      socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
      expect((await waitingRead).done).toBe(false);
    }
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    expect((await iterator.next()).done).toBe(false);
    expect(cancelFrameCount(socket)).toBe(0);
  });

  it('defaults to DEFAULT_MAX_BUFFERED_STREAM_MESSAGES', async () => {
    expect(DEFAULT_MAX_BUFFERED_STREAM_MESSAGES).toBe(1024);
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus();
    const callId = socket.sentFrames[0].callId;
    for (let messageNumber = 0; messageNumber < DEFAULT_MAX_BUFFERED_STREAM_MESSAGES; messageNumber += 1) {
      socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    }
    expect(cancelFrameCount(socket)).toBe(0);
    socket.deliverFrame({ callId, message: encodedStatus(TaskMode.MODE_AUTO) });
    expect(cancelFrameCount(socket)).toBe(1);
    statusStream.cancel();
  });

  it('takes the bound from the client options, and a call option overrides it', () => {
    const { client, socket } = connectingClient({ maxBufferedStreamMessages: 2 });
    socket.acceptConnection();
    const clientBoundStream = client.linuxcnc.streamStatus();
    const callBoundStream = client.linuxcnc.streamStatus({}, { maxBufferedMessages: 4 });
    const [clientBoundCallId, callBoundCallId] = socket.sentFrames.map((frame) => frame.callId);
    for (let messageNumber = 0; messageNumber < 3; messageNumber += 1) {
      socket.deliverFrame({ callId: clientBoundCallId, message: encodedStatus(TaskMode.MODE_AUTO) });
      socket.deliverFrame({ callId: callBoundCallId, message: encodedStatus(TaskMode.MODE_AUTO) });
    }
    expect(socket.sentFrames.filter((frame) => frame.cancel !== undefined).map((frame) => frame.callId)).toEqual([
      clientBoundCallId,
    ]);
    clientBoundStream.cancel();
    callBoundStream.cancel();
  });

  it('refuses a bound that is not a whole number of at least 1', async () => {
    for (const badBound of [0, -1, 1.5, Number.NaN, Number.POSITIVE_INFINITY]) {
      expect(
        () => new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: FakeWebSocket, maxBufferedStreamMessages: badBound })
      ).toThrow(RangeError);
    }
    const { client, socket } = connectedClient();
    for (const badBound of [0, -1, 1.5, Number.NaN]) {
      const statusStream = client.linuxcnc.streamStatus({}, { maxBufferedMessages: badBound });
      await expect(statusStream[Symbol.asyncIterator]().next()).rejects.toBeInstanceOf(RangeError);
    }
    expect(socket.sentFrames).toEqual([]);
  });
});

describe('several calls on one connection', () => {
  it('get distinct call ids while in flight', () => {
    const { client, socket } = connectedClient();
    for (let callNumber = 0; callNumber < 20; callNumber += 1) {
      void client.linuxcnc.getStatus();
    }
    const callIds = socket.sentFrames.map((frame) => frame.callId);
    expect(new Set(callIds).size).toBe(20);
    expect(callIds.every((callId) => callId > 0)).toBe(true);
  });

  it('never start a call on the id of a call given up locally, until its end frame', async () => {
    // The bridge closes the connection (1008) on a start whose call_id is in use.
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    const abortedCall = client.linuxcnc.sendCommand({}, { signal: abortController.signal });
    const cancelledStream = client.linuxcnc.streamStatus();
    const overflowedStream = client.linuxcnc.streamStatus({}, { maxBufferedMessages: 1 });
    const undecodableStream = client.linuxcnc.streamStatus();
    const givenUpCallIds = socket.sentFrames.map((frame) => frame.callId);

    abortController.abort();
    await expectRpcError(abortedCall, GrpcStatusCode.CANCELLED);
    cancelledStream.cancel();
    socket.deliverFrame({ callId: givenUpCallIds[2], message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId: givenUpCallIds[2], message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId: givenUpCallIds[3], message: new Uint8Array([0xff]) });
    expect(socket.sentFrames.filter((frame) => frame.cancel !== undefined)).toHaveLength(4);

    // Point the id counter at the given-up ids, as after a wrap-around.
    const clientInternals = client as unknown as { nextCallId: number };
    clientInternals.nextCallId = givenUpCallIds[0];
    void client.linuxcnc.getStatus();
    const newCallId = socket.sentFrames[socket.sentFrames.length - 1].callId;
    expect(givenUpCallIds).not.toContain(newCallId);

    // Once the server has ended a call, its id may be used again.
    socket.deliverFrame({ callId: givenUpCallIds[0], end: { statusCode: GrpcStatusCode.CANCELLED } });
    clientInternals.nextCallId = givenUpCallIds[0];
    void client.linuxcnc.getStatus();
    expect(socket.sentFrames[socket.sentFrames.length - 1].callId).toBe(givenUpCallIds[0]);
  });

  it('a unary call is answered while a stream runs', async () => {
    const { client, socket } = connectedClient();
    const statusStream = client.linuxcnc.streamStatus();
    const statusCall = client.hal.getSystemStatus();
    const [streamCallId, unaryCallId] = socket.sentFrames.map((frame) => frame.callId);

    socket.deliverFrame({ callId: streamCallId, message: encodedStatus(TaskMode.MODE_MANUAL) });
    socket.deliverFrame({
      callId: unaryCallId,
      message: HalSystemStatus.encode(HalSystemStatus.fromPartial({ isRt: true })).finish(),
    });
    socket.deliverFrame({ callId: unaryCallId, end: { statusCode: 0 } });
    socket.deliverFrame({ callId: streamCallId, message: encodedStatus(TaskMode.MODE_AUTO) });

    expect((await statusCall).isRt).toBe(true);
    const iterator = statusStream[Symbol.asyncIterator]();
    expect((await iterator.next()).value?.task?.taskMode).toBe(TaskMode.MODE_MANUAL);
    expect((await iterator.next()).value?.task?.taskMode).toBe(TaskMode.MODE_AUTO);
    await iterator.return?.();
  });

  it('accept a message delivered as a Uint8Array view', async () => {
    const { client, socket } = connectedClient();
    const statusCall = client.linuxcnc.getStatus();
    const callId = socket.sentFrames[0].callId;
    const padded = new Uint8Array(64);
    const messageFrame = ServerFrame.encode({ callId, message: encodedStatus(TaskMode.MODE_AUTO) }).finish();
    padded.set(messageFrame, 7);
    socket.deliverRaw(padded.subarray(7, 7 + messageFrame.length));
    socket.deliverFrame({ callId, end: { statusCode: 0 } });
    expect((await statusCall).task?.taskMode).toBe(TaskMode.MODE_AUTO);
  });
});

describe('the connection going away', () => {
  it('fails every running call with UNAVAILABLE, and every later call too', async () => {
    const { client, socket } = connectedClient();
    const statusCall = client.linuxcnc.getStatus();
    const statusStream = client.linuxcnc.streamStatus();
    const iterator = statusStream[Symbol.asyncIterator]();
    const waitingRead = iterator.next();
    // A stream nobody is reading when the connection closes.
    const unreadStream = client.hal.streamStatus();

    socket.closeFromServer(1001, 'going away');
    const error = await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toBe('The WebSocket connection closed (code 1001: going away)');
    await expectRpcError(waitingRead, GrpcStatusCode.UNAVAILABLE);
    await settleMicrotasks();
    await expectRpcError(unreadStream[Symbol.asyncIterator]().next(), GrpcStatusCode.UNAVAILABLE);

    expect(client.isClosed).toBe(true);
    await expectRpcError(client.hal.getSystemStatus(), GrpcStatusCode.UNAVAILABLE);
    expect(socket.sentFrames).toHaveLength(3);
  });

  it('close() fails running calls at once and closes the socket normally', async () => {
    const { client, socket } = connectedClient();
    const statusCall = client.linuxcnc.getStatus();
    client.close();
    await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(socket.closeCalls).toEqual([{ code: 1000, reason: '' }]);
  });

  it('a text frame from the server closes the connection', async () => {
    const { client, socket } = connectedClient();
    const statusCall = client.linuxcnc.getStatus();
    socket.deliverRaw('not binary');
    const error = await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toMatch(/not binary/);
    expect(socket.closeCalls).toEqual([{ code: 4000, reason: 'protocol error' }]);
  });

  it('a frame that does not decode closes the connection', async () => {
    const { client, socket } = connectedClient();
    const statusCall = client.linuxcnc.getStatus();
    socket.deliverRaw(new Uint8Array([0xff, 0xff, 0xff]).buffer);
    const error = await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toMatch(/could not be decoded/);
    expect(socket.closeCalls).toEqual([{ code: 4000, reason: 'protocol error' }]);
  });
});

/** A FakeWebSocket with a bufferedAmount: send() adds the frame's size, as a browser does; a test lowers it. */
class BufferingFakeWebSocket extends FakeWebSocket {
  bufferedAmount = 0;

  override send(data: Uint8Array): void {
    super.send(data);
    this.bufferedAmount += data.byteLength;
  }
}

describe('the outgoing queue', () => {
  const SEND_COMMAND = '/linuxcnc.LinuxCNCService/SendCommand';

  afterEach(() => {
    vi.useRealTimers();
  });

  /** An open client whose socket has a bufferedAmount, with fake timers. */
  async function bufferingClient(): Promise<{ client: LinuxCNCWebSocketClient; socket: BufferingFakeWebSocket }> {
    vi.useFakeTimers();
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: BufferingFakeWebSocket });
    const socket = FakeWebSocket.createdSockets[FakeWebSocket.createdSockets.length - 1] as BufferingFakeWebSocket;
    socket.acceptConnection();
    await client.opened();
    return { client, socket };
  }

  /** Starts an upload larger than the threshold; the socket's buffer is then over it. */
  function startLargeUpload(client: LinuxCNCWebSocketClient): Promise<unknown> {
    const upload = client.linuxcnc.uploadFile({
      filename: 'large.ngc',
      content: 'G0 X0\n'.repeat(Math.ceil((OUTGOING_BUFFER_THRESHOLD_BYTES + 1024) / 6)),
    });
    upload.catch(() => {});
    return upload;
  }

  function describeSent(socket: FakeWebSocket): string[] {
    return socket.sentFrames.map((frame) => {
      if (frame.cancel !== undefined) {
        return `cancel ${frame.callId}`;
      }
      const method = frame.start?.method ?? '';
      if (method !== SEND_COMMAND) {
        return method.slice(method.lastIndexOf('/') + 1);
      }
      const command = LinuxCNCCommand.decode(frame.start?.request ?? new Uint8Array());
      return command.jog !== undefined
        ? `jog ${command.jog.type === JogType.JOG_STOP ? 'stop' : 'start'}`
        : command.state !== undefined
          ? 'estop'
          : 'other command';
    });
  }

  it('is 256 KiB', () => {
    expect(OUTGOING_BUFFER_THRESHOLD_BYTES).toBe(256 * 1024);
  });

  it('a stop goes ahead of what waits, and takes out the commands it overtakes, unsent', async () => {
    const { client, socket } = await bufferingClient();
    startLargeUpload(client);
    expect(socket.bufferedAmount).toBeGreaterThanOrEqual(OUTGOING_BUFFER_THRESHOLD_BYTES);
    const statusCall = client.linuxcnc.getStatus();
    statusCall.catch(() => {});
    const jogStart = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_CONTINUOUS, index: 0, velocity: 1 } });
    const halCommand = client.hal.sendCommand({});
    halCommand.catch(() => {});
    const jogStop = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } });
    jogStop.catch(() => {});
    expect(describeSent(socket)).toEqual(['UploadFile']);

    // The jog start was never sent: the server would have run it after the stop.
    const overtaken = await expectRpcError(jogStart, GrpcStatusCode.ABORTED);
    expect(overtaken.details).toMatch(/not sent/);
    const activeCallIds = [...(client as unknown as { activeCalls: Map<number, unknown> }).activeCalls.keys()];
    expect(activeCallIds.sort()).toEqual([1, 2, 4, 5]);

    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(describeSent(socket)).toEqual(['UploadFile', 'jog stop', 'GetStatus', 'SendCommand']);
    expect(socket.sentFrames.map((frame) => frame.callId)).toEqual([1, 5, 2, 4]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a cancel goes ahead of what waits', async () => {
    const { client, socket } = await bufferingClient();
    const statusStream = client.linuxcnc.streamStatus();
    startLargeUpload(client);
    const statusCall = client.linuxcnc.getStatus();
    statusCall.catch(() => {});
    statusStream.cancel();
    expect(describeSent(socket)).toEqual(['StreamStatus', 'UploadFile']);

    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(describeSent(socket)).toEqual(['StreamStatus', 'UploadFile', 'cancel 1', 'GetStatus']);
  });

  it('a call cancelled while its start waits is never sent, and its id is free again', async () => {
    const { client, socket } = await bufferingClient();
    startLargeUpload(client);
    const abortController = new AbortController();
    const statusCall = client.linuxcnc.getStatus({}, { signal: abortController.signal });
    abortController.abort();
    await expectRpcError(statusCall, GrpcStatusCode.CANCELLED);
    expect(vi.getTimerCount()).toBe(1);

    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(describeSent(socket)).toEqual(['UploadFile']);
    expect(vi.getTimerCount()).toBe(0);
    const activeCallIds = [...(client as unknown as { activeCalls: Map<number, unknown> }).activeCalls.keys()];
    expect(activeCallIds).toEqual([1]);
  });

  it('keeps the order among stops and among the other frames, and takes out nothing but commands', async () => {
    const { client, socket } = await bufferingClient();
    startLargeUpload(client);
    for (const call of [
      client.linuxcnc.getStatus(),
      client.linuxcnc.waitComplete(),
      client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } }),
      client.linuxcnc.listFiles(),
      client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } }),
      client.hal.getSystemStatus(),
    ]) {
      call.catch(() => {});
    }
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(describeSent(socket)).toEqual([
      'UploadFile',
      'jog stop',
      'estop',
      'GetStatus',
      'WaitComplete',
      'ListFiles',
      'GetSystemStatus',
    ]);
  });

  it('waits while bufferedAmount stays at the threshold, and polls only while frames wait', async () => {
    const { client, socket } = await bufferingClient();
    startLargeUpload(client);
    client.linuxcnc.getStatus().catch(() => {});
    client.linuxcnc.listFiles().catch(() => {});
    socket.bufferedAmount = OUTGOING_BUFFER_THRESHOLD_BYTES;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS * 5);
    expect(describeSent(socket)).toEqual(['UploadFile']);
    expect(vi.getTimerCount()).toBe(1);

    // Below the threshold one frame goes; it raises bufferedAmount over it again.
    socket.bufferedAmount = OUTGOING_BUFFER_THRESHOLD_BYTES - 1;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(describeSent(socket)).toEqual(['UploadFile', 'GetStatus']);
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(describeSent(socket)).toEqual(['UploadFile', 'GetStatus', 'ListFiles']);
    expect(vi.getTimerCount()).toBe(0);

    // With room, a call is sent at once, with no timer.
    client.linuxcnc.getServerInfo().catch(() => {});
    expect(describeSent(socket)).toHaveLength(4);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a stop with nothing waiting goes at once and takes out nothing', async () => {
    const { client, socket } = await bufferingClient();
    client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_CONTINUOUS, index: 0, velocity: 1 } }).catch(() => {});
    client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } }).catch(() => {});
    expect(describeSent(socket)).toEqual(['jog start', 'jog stop']);
  });

  it('while connecting, a stop goes first and takes out the commands held before it', async () => {
    const { client, socket } = connectingClient();
    const statusCall = client.linuxcnc.getStatus();
    const mdiCall = client.linuxcnc.sendCommand({ mdi: { command: 'G0 X10' } });
    const estopCall = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    await expectRpcError(mdiCall, GrpcStatusCode.ABORTED);
    socket.acceptConnection();
    await client.opened();
    expect(describeSent(socket)).toEqual(['estop', 'GetStatus']);
    statusCall.catch(() => {});
    estopCall.catch(() => {});
  });

  it('when the connection closes, what waits is dropped, its calls fail and the timer stops', async () => {
    const { client, socket } = await bufferingClient();
    const upload = startLargeUpload(client);
    const statusCall = client.linuxcnc.getStatus();
    const jogStop = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } });
    const statusStream = client.linuxcnc.streamStatus();
    expect(vi.getTimerCount()).toBe(1);

    socket.closeFromServer(1006);
    await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    await expectRpcError(jogStop, GrpcStatusCode.UNAVAILABLE);
    await expectRpcError(upload, GrpcStatusCode.UNAVAILABLE);
    await expectRpcError(statusStream[Symbol.asyncIterator]().next(), GrpcStatusCode.UNAVAILABLE);
    expect(vi.getTimerCount()).toBe(0);
    socket.readyState = 1;
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS * 3);
    expect(describeSent(socket)).toEqual(['UploadFile']);
  });

  it('close() drops what waits and stops the timer', async () => {
    const { client, socket } = await bufferingClient();
    startLargeUpload(client);
    const statusCall = client.linuxcnc.getStatus();
    client.close();
    await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(vi.getTimerCount()).toBe(0);
    expect(describeSent(socket)).toEqual(['UploadFile']);
  });

  it('an adapter without bufferedAmount gets every frame at once, as before', async () => {
    vi.useFakeTimers();
    const { client, socket } = connectedClient();
    startLargeUpload(client);
    client.linuxcnc.getStatus().catch(() => {});
    client.linuxcnc.sendCommand({ mdi: { command: 'G0 X1' } }).catch(() => {});
    client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } }).catch(() => {});
    expect(describeSent(socket)).toEqual(['UploadFile', 'GetStatus', 'other command', 'jog stop']);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a call cancelled from inside send() while the queue drains is never sent', async () => {
    const { client, socket } = await bufferingClient();
    startLargeUpload(client);
    const statusCall = client.linuxcnc.getStatus();
    statusCall.catch(() => {});
    const abortController = new AbortController();
    const listCall = client.linuxcnc.listFiles({}, { signal: abortController.signal });
    listCall.catch(() => {});
    socket.duringSend = (sentFrame) => {
      if (sentFrame.start?.method === '/linuxcnc.LinuxCNCService/GetStatus') {
        abortController.abort();
      }
    };
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    await expectRpcError(listCall, GrpcStatusCode.CANCELLED);
    expect(describeSent(socket)).toEqual(['UploadFile', 'GetStatus']);
  });
});

/** The ids of the calls the client still holds. */
function activeCallIdsOf(client: LinuxCNCWebSocketClient): number[] {
  return [...(client as unknown as { activeCalls: Map<number, unknown> }).activeCalls.keys()].sort();
}

describe('deadlines', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  /** An open client with fake timers; its socket has a bufferedAmount if `buffering`. */
  async function clientWithFakeTimers(buffering = true): Promise<{ client: LinuxCNCWebSocketClient; socket: BufferingFakeWebSocket }> {
    vi.useFakeTimers();
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', {
      WebSocket: buffering ? BufferingFakeWebSocket : FakeWebSocket,
    });
    const socket = FakeWebSocket.createdSockets[FakeWebSocket.createdSockets.length - 1] as BufferingFakeWebSocket;
    socket.acceptConnection();
    await client.opened();
    return { client, socket };
  }

  /** Puts the socket's buffer over the threshold, as a large upload does. */
  function fillSocketBuffer(client: LinuxCNCWebSocketClient, socket: BufferingFakeWebSocket): void {
    client.linuxcnc
      .uploadFile({ filename: 'large.ngc', content: 'G0 X0\n'.repeat(Math.ceil((OUTGOING_BUFFER_THRESHOLD_BYTES + 1024) / 6)) })
      .catch(() => {});
    expect(socket.bufferedAmount).toBeGreaterThanOrEqual(OUTGOING_BUFFER_THRESHOLD_BYTES);
  }

  const sentMethods = (socket: FakeWebSocket) =>
    socket.sentFrames.map((frame) => (frame.cancel !== undefined ? `cancel ${frame.callId}` : frame.start?.method));

  it('the local margin is 1 s', () => {
    expect(LOCAL_DEADLINE_MARGIN_MS).toBe(1000);
  });

  it('a timeout of 0 fails with DEADLINE_EXCEEDED and sends nothing, for every call that is not a stop', async () => {
    const { client, socket } = connectedClient();
    const statusError = await expectRpcError(client.linuxcnc.getStatus({}, { timeoutMs: 0 }), GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(statusError.details).toMatch(/Nothing was sent/);
    await expectRpcError(
      client.linuxcnc.sendCommand({ mdi: { command: 'G0 X1' } }, { timeoutMs: 0 }),
      GrpcStatusCode.DEADLINE_EXCEEDED
    );
    await expectRpcError(
      client.linuxcnc.streamStatus({}, { timeoutMs: 0 })[Symbol.asyncIterator]().next(),
      GrpcStatusCode.DEADLINE_EXCEEDED
    );
    expect(socket.sentFrames).toEqual([]);
    expect(activeCallIdsOf(client)).toEqual([]);
  });

  it('a stop with a timeout of 0 is sent, carrying timeout_ms 0, and its answer within the margin is reported', async () => {
    const { client, socket } = await clientWithFakeTimers(false);
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } }, { timeoutMs: 0 });
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/SendCommand']);
    expect(socket.sentFrames[0].start?.timeoutMs).toBe(0);
    expect(activeCallIdsOf(client)).toEqual([1]);
    // The 0 ms timer finds the start sent and gives the server the local margin.
    await vi.advanceTimersByTimeAsync(LOCAL_DEADLINE_MARGIN_MS - 1);
    socket.deliverFrame({ callId: 1, message: new Uint8Array() });
    socket.deliverFrame({ callId: 1, end: { statusCode: GrpcStatusCode.OK } });
    await expect(estop).resolves.toBeDefined();
    expect(activeCallIdsOf(client)).toEqual([]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a stop with a timeout of 0 and no answer within the margin is DEADLINE_EXCEEDED, sent, and sends no cancel', async () => {
    const { client, socket } = await clientWithFakeTimers(false);
    const jogStop = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } }, { timeoutMs: 0 });
    jogStop.catch(() => {});
    await vi.advanceTimersByTimeAsync(LOCAL_DEADLINE_MARGIN_MS);
    const error = await expectRpcError(jogStop, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(error.details).toMatch(/may have been carried out/);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/SendCommand']);
    expect(socket.sentFrames[0].start?.timeoutMs).toBe(0);
    // The id stays taken until the server's end.
    expect(activeCallIdsOf(client)).toEqual([1]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a stop with a timeout of 0 queued behind a full buffer is DEADLINE_EXCEEDED "still sent", and is sent', async () => {
    const { client, socket } = await clientWithFakeTimers();
    fillSocketBuffer(client, socket);
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } }, { timeoutMs: 0 });
    estop.catch(() => {});
    await vi.advanceTimersByTimeAsync(0);
    const error = await expectRpcError(estop, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(error.details).toMatch(/it is still sent/);
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(sentMethods(socket)).toEqual([
      '/linuxcnc.LinuxCNCService/UploadFile',
      '/linuxcnc.LinuxCNCService/SendCommand',
    ]);
    expect(socket.sentFrames[1].start?.timeoutMs).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a start still queued at its deadline is never sent: DEADLINE_EXCEEDED, id free, no timer left', async () => {
    const { client, socket } = await clientWithFakeTimers();
    fillSocketBuffer(client, socket);
    const jogStart = client.linuxcnc.sendCommand(
      { jog: { type: JogType.JOG_CONTINUOUS, index: 0, velocity: 1 } },
      { timeoutMs: 100 }
    );
    jogStart.catch(() => {});
    const statusStream = client.linuxcnc.streamStatus({}, { timeoutMs: 100 });
    const streamRead = statusStream[Symbol.asyncIterator]().next();
    streamRead.catch(() => {});
    await vi.advanceTimersByTimeAsync(99);
    expect(activeCallIdsOf(client)).toEqual([1, 2, 3]);

    await vi.advanceTimersByTimeAsync(1);
    const jogError = await expectRpcError(jogStart, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(jogError.details).toMatch(/Nothing was sent/);
    await expectRpcError(streamRead, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(activeCallIdsOf(client)).toEqual([1]);

    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS * 3);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/UploadFile']);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a call made while connecting fails at its deadline and is not sent when the connection opens', async () => {
    vi.useFakeTimers();
    const { client, socket } = connectingClient();
    const statusCall = client.linuxcnc.getStatus({}, { timeoutMs: 100 });
    statusCall.catch(() => {});
    const laterCall = client.linuxcnc.getStatus({}, { timeoutMs: 5000 });
    laterCall.catch(() => {});
    await vi.advanceTimersByTimeAsync(100);
    const error = await expectRpcError(statusCall, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(error.details).toMatch(/Nothing was sent/);

    socket.acceptConnection();
    await client.opened();
    expect(socket.sentFrames.map((frame) => [frame.callId, frame.start?.timeoutMs])).toEqual([[2, 4900]]);
    client.close();
  });

  it('the deadline is checked when the start leaves the queue, also if its timer has not run', async () => {
    const { client, socket } = await clientWithFakeTimers();
    fillSocketBuffer(client, socket);
    const statusCall = client.linuxcnc.getStatus({}, { timeoutMs: 100 });
    statusCall.catch(() => {});
    // As a page in the background whose timers run late: the call's own timer never fires.
    const deadlineTimers = (client as unknown as { callDeadlineTimers: Map<number, ReturnType<typeof setTimeout>> })
      .callDeadlineTimers;
    clearTimeout(deadlineTimers.get(2));
    deadlineTimers.delete(2);
    vi.advanceTimersByTime(150);
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);

    const error = await expectRpcError(statusCall, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(error.details).toMatch(/Nothing was sent/);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/UploadFile']);
    expect(activeCallIdsOf(client)).toEqual([1]);
  });

  it('a start that waited is sent with the time that is left', async () => {
    const { client, socket } = await clientWithFakeTimers();
    fillSocketBuffer(client, socket);
    const statusCall = client.linuxcnc.getStatus({}, { timeoutMs: 1000 });
    await vi.advanceTimersByTimeAsync(300);
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    const statusStart = socket.sentFrames[1];
    expect(statusStart.start?.method).toBe('/linuxcnc.LinuxCNCService/GetStatus');
    expect(statusStart.start?.timeoutMs).toBe(1000 - 300 - OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(GetStatusRequest.decode(statusStart.start!.request)).toEqual(GetStatusRequest.create());

    socket.deliverFrame({ callId: statusStart.callId, message: encodedStatus(TaskMode.MODE_MDI) });
    socket.deliverFrame({ callId: statusStart.callId, end: { statusCode: 0 } });
    expect((await statusCall).task?.taskMode).toBe(TaskMode.MODE_MDI);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a stop still queued at its deadline fails, but is sent later with its whole timeout', async () => {
    const { client, socket } = await clientWithFakeTimers();
    fillSocketBuffer(client, socket);
    const jogStop = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } }, { timeoutMs: 100 });
    jogStop.catch(() => {});
    await vi.advanceTimersByTimeAsync(100);
    const error = await expectRpcError(jogStop, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(error.details).toMatch(/still sent/);
    expect(activeCallIdsOf(client)).toEqual([1, 2]);

    await vi.advanceTimersByTimeAsync(5000);
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(sentMethods(socket)).toEqual([
      '/linuxcnc.LinuxCNCService/UploadFile',
      '/linuxcnc.LinuxCNCService/SendCommand',
    ]);
    expect(socket.sentFrames[1].start?.timeoutMs).toBe(100);
    // Its id stays taken until its end, which is ignored; nothing cancels it.
    socket.deliverFrame({ callId: 2, end: { statusCode: GrpcStatusCode.DEADLINE_EXCEEDED } });
    expect(activeCallIdsOf(client)).toEqual([1]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a stop that waited keeps its whole timeout, also with time left', async () => {
    const { client, socket } = await clientWithFakeTimers();
    fillSocketBuffer(client, socket);
    client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } }, { timeoutMs: 1000 }).catch(() => {});
    await vi.advanceTimersByTimeAsync(400);
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
    expect(socket.sentFrames[1].start?.timeoutMs).toBe(1000);
  });

  it('a sent call with no answer is given up LOCAL_DEADLINE_MARGIN_MS after its deadline, and cancelled', async () => {
    const { client, socket } = await clientWithFakeTimers(false);
    const statusCall = client.linuxcnc.getStatus({}, { timeoutMs: 100 });
    let outcome: unknown;
    statusCall.then(
      () => (outcome = 'resolved'),
      (failure) => (outcome = failure)
    );
    await vi.advanceTimersByTimeAsync(100 + LOCAL_DEADLINE_MARGIN_MS - 1);
    expect(outcome).toBeUndefined();
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/GetStatus']);

    await vi.advanceTimersByTimeAsync(1);
    const error = await expectRpcError(statusCall, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(error.details).toMatch(/may have been carried out/);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/GetStatus', 'cancel 1']);
    // The id stays taken until the server's end, which no longer reaches the call.
    expect(activeCallIdsOf(client)).toEqual([1]);
    socket.deliverFrame({ callId: 1, message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId: 1, end: { statusCode: 0 } });
    expect(activeCallIdsOf(client)).toEqual([]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a sent stop with no answer is given up too, but not cancelled', async () => {
    const { client, socket } = await clientWithFakeTimers(false);
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } }, { timeoutMs: 100 });
    estop.catch(() => {});
    await vi.advanceTimersByTimeAsync(100 + LOCAL_DEADLINE_MARGIN_MS);
    await expectRpcError(estop, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/SendCommand']);
    expect(activeCallIdsOf(client)).toEqual([1]);
  });

  it('a stream with no end is given up the same way', async () => {
    const { client, socket } = await clientWithFakeTimers(false);
    const statusStream = client.linuxcnc.streamStatus({}, { timeoutMs: 200 });
    const iterator = statusStream[Symbol.asyncIterator]();
    socket.deliverFrame({ callId: 1, message: encodedStatus(TaskMode.MODE_AUTO) });
    expect((await iterator.next()).done).toBe(false);
    const waitingRead = iterator.next();
    waitingRead.catch(() => {});
    await vi.advanceTimersByTimeAsync(200 + LOCAL_DEADLINE_MARGIN_MS);
    await expectRpcError(waitingRead, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/StreamStatus', 'cancel 1']);
  });

  it('the server answer, a cancel, a stop that overtakes and the close each stop the timer', async () => {
    const { client, socket } = await clientWithFakeTimers();
    const answered = client.linuxcnc.getStatus({}, { timeoutMs: 5000 });
    socket.deliverFrame({ callId: 1, message: encodedStatus(TaskMode.MODE_AUTO) });
    socket.deliverFrame({ callId: 1, end: { statusCode: 0 } });
    await answered;
    expect(vi.getTimerCount()).toBe(0);

    const abortController = new AbortController();
    const aborted = client.linuxcnc.getStatus({}, { timeoutMs: 5000, signal: abortController.signal });
    abortController.abort();
    await expectRpcError(aborted, GrpcStatusCode.CANCELLED);
    expect(vi.getTimerCount()).toBe(0);

    fillSocketBuffer(client, socket);
    const overtaken = client.linuxcnc.sendCommand({ mdi: { command: 'G0 X1' } }, { timeoutMs: 5000 });
    client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } }).catch(() => {});
    await expectRpcError(overtaken, GrpcStatusCode.ABORTED);
    // Only the outgoing queue's poll is left.
    expect(vi.getTimerCount()).toBe(1);

    const closed = client.linuxcnc.getStatus({}, { timeoutMs: 5000 });
    client.close();
    await expectRpcError(closed, GrpcStatusCode.UNAVAILABLE);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a timeout beyond what setTimeout can wait is waited out in steps', async () => {
    const { client, socket } = await clientWithFakeTimers(false);
    const longCall = client.linuxcnc.getStatus({}, { timeoutMs: 2 ** 32 - 1 });
    let outcome: unknown;
    longCall.then(
      () => (outcome = 'resolved'),
      (failure) => (outcome = failure)
    );
    await vi.advanceTimersByTimeAsync(2 ** 31);
    expect(outcome).toBeUndefined();
    expect(vi.getTimerCount()).toBe(1);
    await vi.advanceTimersByTimeAsync(2 ** 32 - 1 - 2 ** 31 + LOCAL_DEADLINE_MARGIN_MS);
    await expectRpcError(longCall, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/GetStatus', 'cancel 1']);
  });
});

describe('the message size limit', () => {
  it('is the bridge default, 11,535,360 bytes', () => {
    expect(DEFAULT_MAX_MESSAGE_BYTES).toBe(11_535_360);
  });

  it('a request over the limit fails alone with RESOURCE_EXHAUSTED and nothing is sent', async () => {
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: FakeWebSocket, maxMessageBytes: 200 });
    const socket = FakeWebSocket.createdSockets[0];
    socket.acceptConnection();
    const statusStream = client.linuxcnc.streamStatus();
    const upload = client.linuxcnc.uploadFile({ filename: 'big.ngc', content: 'G0 X1\n'.repeat(40) });
    const error = await expectRpcError(upload, GrpcStatusCode.RESOURCE_EXHAUSTED);
    expect(error.details).toMatch(/limit is 200\. Nothing was sent/);
    const stopBehind = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    expect(socket.sentFrames.map((frame) => frame.start?.method)).toEqual([
      '/linuxcnc.LinuxCNCService/StreamStatus',
      '/linuxcnc.LinuxCNCService/SendCommand',
    ]);
    expect(client.isClosed).toBe(false);
    expect(activeCallIdsOf(client)).toEqual([1, 3]);
    statusStream.cancel();
    stopBehind.catch(() => {});
    client.close();
  });

  it('a frame of exactly the limit is sent', () => {
    const probeFrame = ClientFrame.encode({
      callId: 1,
      start: { method: '/linuxcnc.LinuxCNCService/GetStatus', request: new Uint8Array(), timeoutMs: undefined },
    }).finish();
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', {
      WebSocket: FakeWebSocket,
      maxMessageBytes: probeFrame.length,
    });
    const socket = FakeWebSocket.createdSockets[0];
    socket.acceptConnection();
    client.linuxcnc.getStatus().catch(() => {});
    expect(socket.sentFrames).toHaveLength(1);
    client.close();
  });

  it('refuses a limit that is not a whole number of at least 1', () => {
    for (const badLimit of [0, -1, 1.5, Number.NaN]) {
      expect(() => new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: FakeWebSocket, maxMessageBytes: badLimit })).toThrow(
        RangeError
      );
    }
  });
});

describe('a stop is sent whatever its caller does', () => {
  const SEND_COMMAND = '/linuxcnc.LinuxCNCService/SendCommand';
  const ESTOP_BYTES = LinuxCNCCommand.encode(
    LinuxCNCCommand.fromPartial({ state: { state: TaskState.STATE_ESTOP } })
  ).finish();

  afterEach(() => {
    vi.useRealTimers();
  });

  async function bufferingClient(): Promise<{ client: LinuxCNCWebSocketClient; socket: BufferingFakeWebSocket }> {
    vi.useFakeTimers();
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: BufferingFakeWebSocket });
    const socket = FakeWebSocket.createdSockets[FakeWebSocket.createdSockets.length - 1] as BufferingFakeWebSocket;
    socket.acceptConnection();
    await client.opened();
    return { client, socket };
  }

  function fillSocketBuffer(client: LinuxCNCWebSocketClient, socket: BufferingFakeWebSocket): void {
    client.linuxcnc
      .uploadFile({ filename: 'large.ngc', content: 'G0 X0\n'.repeat(Math.ceil((OUTGOING_BUFFER_THRESHOLD_BYTES + 1024) / 6)) })
      .catch(() => {});
    expect(socket.bufferedAmount).toBeGreaterThanOrEqual(OUTGOING_BUFFER_THRESHOLD_BYTES);
  }

  async function drainSocketBuffer(socket: BufferingFakeWebSocket): Promise<void> {
    socket.bufferedAmount = 0;
    await vi.advanceTimersByTimeAsync(OUTGOING_QUEUE_POLL_INTERVAL_MS);
  }

  const sentMethods = (socket: FakeWebSocket) =>
    socket.sentFrames.map((frame) => (frame.cancel !== undefined ? `cancel ${frame.callId}` : frame.start?.method));

  async function expectStopCancelled(promise: Promise<unknown>): Promise<void> {
    const error = await expectRpcError(promise, GrpcStatusCode.CANCELLED);
    expect(error.details).toMatch(/a stop is not taken back: it is still sent/);
  }

  it('a stop aborted before the open is sent at the open, rejects CANCELLED at the abort, and is never cancelled', async () => {
    const { client, socket } = connectingClient();
    const abortController = new AbortController();
    const jogStop = client.linuxcnc.sendCommand(
      { jog: { type: JogType.JOG_STOP, index: 0 } },
      { signal: abortController.signal }
    );
    abortController.abort();
    await expectStopCancelled(jogStop);
    // The id stays taken although the start has not been sent.
    expect(activeCallIdsOf(client)).toEqual([1]);

    socket.acceptConnection();
    await client.opened();
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
    expect(socket.sentFrames[0].callId).toBe(1);
    socket.deliverFrame({ callId: 1, end: { statusCode: GrpcStatusCode.OK } });
    expect(activeCallIdsOf(client)).toEqual([]);
  });

  it('a stop aborted while it waits behind a full buffer is sent, ahead of the other lane, with no cancel', async () => {
    const { client, socket } = await bufferingClient();
    fillSocketBuffer(client, socket);
    const statusCall = client.linuxcnc.getStatus();
    statusCall.catch(() => {});
    const jogStart = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_CONTINUOUS, index: 0, velocity: 1 } });
    const abortController = new AbortController();
    const jogStop = client.linuxcnc.sendCommand(
      { jog: { type: JogType.JOG_STOP, index: 0 } },
      { signal: abortController.signal, timeoutMs: 5000 }
    );
    abortController.abort();
    await expectStopCancelled(jogStop);
    // The commands it overtook stay taken out, unsent.
    await expectRpcError(jogStart, GrpcStatusCode.ABORTED);
    expect(activeCallIdsOf(client)).toEqual([1, 2, 4]);
    // Its deadline timer went with the abort; only the queue's poll is left.
    expect(vi.getTimerCount()).toBe(1);

    await drainSocketBuffer(socket);
    expect(sentMethods(socket)).toEqual([
      '/linuxcnc.LinuxCNCService/UploadFile',
      SEND_COMMAND,
      '/linuxcnc.LinuxCNCService/GetStatus',
    ]);
    expect(socket.sentFrames[1].callId).toBe(4);
    expect(socket.sentFrames[1].start?.timeoutMs).toBe(5000);
    await vi.advanceTimersByTimeAsync(10000);
    expect(sentMethods(socket)).toHaveLength(3);
    expect(vi.getTimerCount()).toBe(0);
    expect(activeCallIdsOf(client)).toEqual([1, 2, 4]);
  });

  it('a stop aborted after it was sent sends no cancel, keeps its id until the end, and ignores the end', async () => {
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    const estop = client.linuxcnc.sendCommand(
      { state: { state: TaskState.STATE_ESTOP } },
      { signal: abortController.signal }
    );
    abortController.abort();
    await expectStopCancelled(estop);
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
    expect(activeCallIdsOf(client)).toEqual([1]);
    // The next call gets another id, and the id is not handed out again
    // while the stop holds it, even once the counter comes round.
    client.linuxcnc.getStatus().catch(() => {});
    expect(socket.sentFrames[1].callId).toBe(2);
    (client as unknown as { nextCallId: number }).nextCallId = 1;
    client.linuxcnc.getStatus().catch(() => {});
    expect(socket.sentFrames[2].callId).toBe(3);

    socket.deliverFrame({ callId: 1, end: { statusCode: GrpcStatusCode.OK } });
    expect(activeCallIdsOf(client)).toEqual([2, 3]);
    expect(sentMethods(socket).filter((method) => method?.startsWith('cancel'))).toEqual([]);
  });

  it("a stop's start is never withdrawn from the queue, by any caller", async () => {
    const { client, socket } = connectingClient();
    client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } }).catch(() => {});
    client.linuxcnc.getStatus().catch(() => {});
    const internals = client as unknown as { withdrawQueuedStart(callId: number): boolean };
    expect(internals.withdrawQueuedStart(1)).toBe(false);
    expect(internals.withdrawQueuedStart(2)).toBe(true);
    socket.acceptConnection();
    await client.opened();
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
  });

  it('a stop aborted, then its deadline: nothing more happens', async () => {
    vi.useFakeTimers();
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    const estop = client.linuxcnc.sendCommand(
      { state: { state: TaskState.STATE_ESTOP } },
      { signal: abortController.signal, timeoutMs: 100 }
    );
    estop.catch(() => {});
    expect(vi.getTimerCount()).toBe(1);
    abortController.abort();
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(100 + LOCAL_DEADLINE_MARGIN_MS + 1000);
    await expectStopCancelled(estop);
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
    expect(activeCallIdsOf(client)).toEqual([1]);
  });

  it('a stop made with a signal that has already fired is sent; any other call is not', async () => {
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    abortController.abort();
    const statusCall = client.linuxcnc.getStatus({}, { signal: abortController.signal });
    await expectRpcError(statusCall, GrpcStatusCode.CANCELLED);
    const mdiCall = client.linuxcnc.sendCommand({ mdi: { command: 'G0 X1' } }, { signal: abortController.signal });
    await expectRpcError(mdiCall, GrpcStatusCode.CANCELLED);
    expect(sentMethods(socket)).toEqual([]);

    const jogStop = client.linuxcnc.sendCommand(
      { jog: { type: JogType.JOG_STOP, index: 0 } },
      { signal: abortController.signal }
    );
    await expectStopCancelled(jogStop);
    const rawEstop = client.callUnary(SEND_COMMAND, ESTOP_BYTES, { signal: abortController.signal });
    await expectStopCancelled(rawEstop);
    const estopStream = client.callStream(SEND_COMMAND, ESTOP_BYTES, { signal: abortController.signal });
    await expectStopCancelled(estopStream[Symbol.asyncIterator]().next());
    expect(sentMethods(socket)).toEqual([SEND_COMMAND, SEND_COMMAND, SEND_COMMAND]);
    expect(socket.sentFrames.map((frame) => frame.cancel)).toEqual([undefined, undefined, undefined]);
    expect(activeCallIdsOf(client)).toEqual([1, 2, 3]);
  });

  it('a stop with a fired signal and timeoutMs 0 is sent; one that cannot be sent (the connection is over) fails with why', async () => {
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    abortController.abort();
    const zeroTimeoutStop = client.linuxcnc.sendCommand(
      { state: { state: TaskState.STATE_ESTOP } },
      { signal: abortController.signal, timeoutMs: 0 }
    );
    await expectStopCancelled(zeroTimeoutStop);
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
    expect(socket.sentFrames[0].start?.timeoutMs).toBe(0);
    client.close();
    const lateStop = client.linuxcnc.sendCommand(
      { state: { state: TaskState.STATE_ESTOP } },
      { signal: abortController.signal }
    );
    const error = await expectRpcError(lateStop, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toMatch(/This stop was not sent$/);
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
  });

  it('a stop made with callStream: cancel() sends no cancel, and the id stays taken until the end', async () => {
    const { client, socket } = connectedClient();
    const estopStream = client.callStream(SEND_COMMAND, ESTOP_BYTES);
    const reading = estopStream[Symbol.asyncIterator]().next();
    estopStream.cancel();
    await expectStopCancelled(reading);
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
    expect(activeCallIdsOf(client)).toEqual([1]);
    socket.deliverFrame({ callId: 1, end: { statusCode: GrpcStatusCode.OK } });
    expect(activeCallIdsOf(client)).toEqual([]);
  });

  it('a stop made with callStream and cancelled while connecting is still sent at the open', async () => {
    const { client, socket } = connectingClient();
    const estopStream = client.callStream(SEND_COMMAND, ESTOP_BYTES);
    estopStream.cancel();
    await expectStopCancelled(estopStream[Symbol.asyncIterator]().next());
    socket.acceptConnection();
    await client.opened();
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
  });

  it('a stop made with callStream whose loop is left early sends no cancel', async () => {
    const { client, socket } = connectedClient();
    const estopStream = client.callStream(SEND_COMMAND, ESTOP_BYTES);
    socket.deliverFrame({ callId: 1, message: new Uint8Array([8, 1]) });
    for await (const _message of estopStream) {
      break;
    }
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
    expect(activeCallIdsOf(client)).toEqual([1]);
  });

  it('a stop made with callStream whose reader falls behind sends no cancel', async () => {
    const { client, socket } = connectedClient();
    const estopStream = client.callStream(SEND_COMMAND, ESTOP_BYTES, { maxBufferedMessages: 1 });
    socket.deliverFrame({ callId: 1, message: new Uint8Array([8, 1]) });
    socket.deliverFrame({ callId: 1, message: new Uint8Array([8, 2]) });
    const iterator = estopStream[Symbol.asyncIterator]();
    expect((await iterator.next()).done).toBe(false);
    const overflow = await expectRpcError(iterator.next(), GrpcStatusCode.RESOURCE_EXHAUSTED);
    expect(overflow.details).toMatch(/a stop is still sent/);
    expect(sentMethods(socket)).toEqual([SEND_COMMAND]);
    expect(activeCallIdsOf(client)).toEqual([1]);
  });

  it('close() on an open socket first hands the queued stops to send(), whatever bufferedAmount says', async () => {
    const { client, socket } = await bufferingClient();
    fillSocketBuffer(client, socket);
    const statusCall = client.linuxcnc.getStatus();
    const abortController = new AbortController();
    const jogStop = client.linuxcnc.sendCommand(
      { jog: { type: JogType.JOG_STOP, index: 0 } },
      { signal: abortController.signal }
    );
    abortController.abort();
    await expectStopCancelled(jogStop);
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    client.close();
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/UploadFile', SEND_COMMAND, SEND_COMMAND]);
    expect(socket.closeCalls).toEqual([{ code: 1000, reason: '' }]);
    // The E-stop was sent, so it is not reported as unsent; GetStatus was not sent.
    const estopError = await expectRpcError(estop, GrpcStatusCode.UNAVAILABLE);
    expect(estopError.details).not.toMatch(/not sent/);
    await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('close() before the open sends nothing, and a queued stop fails with "This stop was not sent"', async () => {
    const { client, socket } = connectingClient();
    const statusCall = client.linuxcnc.getStatus();
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    client.close();
    const estopError = await expectRpcError(estop, GrpcStatusCode.UNAVAILABLE);
    expect(estopError.details).toBe('The client closed the WebSocket connection. This stop was not sent');
    const statusError = await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(statusError.details).toBe('The client closed the WebSocket connection');
    socket.readyState = 1;
    expect(sentMethods(socket)).toEqual([]);
  });

  it('a connection that closes with a stop still queued fails it with "This stop was not sent"', async () => {
    const { client, socket } = await bufferingClient();
    fillSocketBuffer(client, socket);
    // Both wait: the buffer is over the threshold.
    const queuedEstop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    const queuedJogStop = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } });
    const statusCall = client.linuxcnc.getStatus();
    socket.closeFromServer(1006);
    for (const queuedStop of [queuedEstop, queuedJogStop]) {
      const queuedError = await expectRpcError(queuedStop, GrpcStatusCode.UNAVAILABLE);
      expect(queuedError.details).toBe('The WebSocket connection closed (code 1006). This stop was not sent');
    }
    const statusError = await expectRpcError(statusCall, GrpcStatusCode.UNAVAILABLE);
    expect(statusError.details).toBe('The WebSocket connection closed (code 1006)');
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/UploadFile']);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a stop sent before the connection closed is not reported as unsent', async () => {
    const { client, socket } = connectedClient();
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    socket.closeFromServer(1006);
    const error = await expectRpcError(estop, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toBe('The WebSocket connection closed (code 1006)');
  });
});

describe('an abort inside send(), and a call that was never started', () => {
  const SEND_COMMAND = '/linuxcnc.LinuxCNCService/SendCommand';
  const ESTOP_BYTES = LinuxCNCCommand.encode(
    LinuxCNCCommand.fromPartial({ state: { state: TaskState.STATE_ESTOP } })
  ).finish();

  afterEach(() => {
    vi.useRealTimers();
  });

  /** An open client whose socket's send() aborts the controller when the start of call 1 goes out. */
  function clientAbortingInsideSend(): {
    client: LinuxCNCWebSocketClient;
    socket: FakeWebSocket;
    abortController: AbortController;
  } {
    vi.useFakeTimers();
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    socket.duringSend = (sentFrame) => {
      if (sentFrame.start !== undefined && sentFrame.callId === 1) {
        abortController.abort();
      }
    };
    return { client, socket, abortController };
  }

  const sentFrameKinds = (socket: FakeWebSocket) =>
    socket.sentFrames.map((frame) => `${frame.cancel !== undefined ? 'cancel' : 'start'} ${frame.callId}`);

  it('unary, not a stop: CANCELLED, the start then a cancel, and the id kept until the end', async () => {
    const { client, socket, abortController } = clientAbortingInsideSend();
    const statusCall = client.linuxcnc.getStatus({}, { signal: abortController.signal, timeoutMs: 5000 });
    const error = await expectRpcError(statusCall, GrpcStatusCode.CANCELLED);
    expect(error.details).toBe('The call was cancelled by the client');
    expect(sentFrameKinds(socket)).toEqual(['start 1', 'cancel 1']);
    expect(activeCallIdsOf(client)).toEqual([1]);
    client.linuxcnc.getStatus().catch(() => {});
    expect(socket.sentFrames[2].callId).toBe(2);
    socket.deliverFrame({ callId: 1, end: { statusCode: GrpcStatusCode.CANCELLED } });
    expect(activeCallIdsOf(client)).toEqual([2]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('unary stop: CANCELLED "still sent", and the start is the only frame', async () => {
    const { client, socket, abortController } = clientAbortingInsideSend();
    const estop = client.linuxcnc.sendCommand(
      { state: { state: TaskState.STATE_ESTOP } },
      { signal: abortController.signal, timeoutMs: 5000 }
    );
    const error = await expectRpcError(estop, GrpcStatusCode.CANCELLED);
    expect(error.details).toMatch(/a stop is not taken back: it is still sent/);
    expect(sentFrameKinds(socket)).toEqual(['start 1']);
    expect(activeCallIdsOf(client)).toEqual([1]);
    expect(vi.getTimerCount()).toBe(0);
    socket.deliverFrame({ callId: 1, end: { statusCode: GrpcStatusCode.OK } });
    expect(activeCallIdsOf(client)).toEqual([]);
  });

  it('stream, not a stop: CANCELLED, the start then a cancel, a later message reaches nobody, the end frees the id', async () => {
    const { client, socket, abortController } = clientAbortingInsideSend();
    const statusStream = client.linuxcnc.streamStatus({}, { signal: abortController.signal });
    const iterator = statusStream[Symbol.asyncIterator]();
    const error = await expectRpcError(iterator.next(), GrpcStatusCode.CANCELLED);
    expect(error.details).toBe('The call was cancelled by the client');
    expect(sentFrameKinds(socket)).toEqual(['start 1', 'cancel 1']);
    socket.deliverFrame({ callId: 1, message: encodedStatus(TaskMode.MODE_AUTO) });
    expect((await iterator.next()).done).toBe(true);
    expect(activeCallIdsOf(client)).toEqual([1]);
    socket.deliverFrame({ callId: 1, end: { statusCode: GrpcStatusCode.CANCELLED } });
    expect(activeCallIdsOf(client)).toEqual([]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('stream stop: CANCELLED "still sent", and no cancel frame', async () => {
    const { client, socket, abortController } = clientAbortingInsideSend();
    const estopStream = client.callStream(SEND_COMMAND, ESTOP_BYTES, { signal: abortController.signal });
    const error = await expectRpcError(estopStream[Symbol.asyncIterator]().next(), GrpcStatusCode.CANCELLED);
    expect(error.details).toMatch(/a stop is not taken back: it is still sent/);
    expect(sentFrameKinds(socket)).toEqual(['start 1']);
    expect(activeCallIdsOf(client)).toEqual([1]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a stop that cannot be started, aborted at once, fails with "This stop was not sent", not CANCELLED', async () => {
    const { client, socket } = connectedClient();
    client.close();
    const unaryController = new AbortController();
    const estop = client.linuxcnc.sendCommand(
      { state: { state: TaskState.STATE_ESTOP } },
      { signal: unaryController.signal }
    );
    unaryController.abort();
    const unaryError = await expectRpcError(estop, GrpcStatusCode.UNAVAILABLE);
    expect(unaryError.details).toBe('The client closed the WebSocket connection. This stop was not sent');

    const streamController = new AbortController();
    const estopStream = client.callStream(SEND_COMMAND, ESTOP_BYTES, { signal: streamController.signal });
    streamController.abort();
    const streamError = await expectRpcError(estopStream[Symbol.asyncIterator]().next(), GrpcStatusCode.UNAVAILABLE);
    expect(streamError.details).toBe('The client closed the WebSocket connection. This stop was not sent');

    // An explicit cancel() of a stream that was never started does not hide the reason either.
    const cancelledStream = client.callStream(SEND_COMMAND, ESTOP_BYTES);
    cancelledStream.cancel();
    const cancelledError = await expectRpcError(
      cancelledStream[Symbol.asyncIterator]().next(),
      GrpcStatusCode.UNAVAILABLE
    );
    expect(cancelledError.details).toMatch(/This stop was not sent$/);
    expect(socket.sentFrames).toEqual([]);
  });

  it('a call that is not a stop with timeoutMs 0, aborted at once, fails with DEADLINE_EXCEEDED, unsent', async () => {
    const { client, socket } = connectedClient();
    const abortController = new AbortController();
    const statusCall = client.linuxcnc.getStatus({}, { signal: abortController.signal, timeoutMs: 0 });
    const statusStream = client.linuxcnc.streamStatus({}, { signal: abortController.signal, timeoutMs: 0 });
    abortController.abort();
    const unaryError = await expectRpcError(statusCall, GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(unaryError.details).toMatch(/Nothing was sent/);
    await expectRpcError(statusStream[Symbol.asyncIterator]().next(), GrpcStatusCode.DEADLINE_EXCEEDED);
    expect(socket.sentFrames).toEqual([]);
  });
});

describe('a frame from the server that cannot be read, with stops queued', () => {
  const SEND_COMMAND = '/linuxcnc.LinuxCNCService/SendCommand';

  afterEach(() => {
    vi.useRealTimers();
  });

  /** An open client whose buffer is over the threshold, and whose close() records how many frames went before it. */
  async function fullBufferClient(): Promise<{
    client: LinuxCNCWebSocketClient;
    socket: BufferingFakeWebSocket;
    framesSentBeforeClose: number[];
  }> {
    vi.useFakeTimers();
    const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: BufferingFakeWebSocket });
    const socket = FakeWebSocket.createdSockets[FakeWebSocket.createdSockets.length - 1] as BufferingFakeWebSocket;
    socket.acceptConnection();
    await client.opened();
    client.linuxcnc
      .uploadFile({ filename: 'large.ngc', content: 'G0 X0\n'.repeat(Math.ceil((OUTGOING_BUFFER_THRESHOLD_BYTES + 1024) / 6)) })
      .catch(() => {});
    expect(socket.bufferedAmount).toBeGreaterThanOrEqual(OUTGOING_BUFFER_THRESHOLD_BYTES);
    const framesSentBeforeClose: number[] = [];
    const closeSocket = socket.close.bind(socket);
    socket.close = (code?: number, reason?: string) => {
      framesSentBeforeClose.push(socket.sentFrames.length);
      closeSocket(code, reason);
    };
    return { client, socket, framesSentBeforeClose };
  }

  const sentMethods = (socket: FakeWebSocket) => socket.sentFrames.map((frame) => frame.start?.method);

  it.each([
    ['a text frame', 'not binary', /not binary/],
    ['a frame that does not decode', new Uint8Array([0xff, 0xff, 0xff]).buffer, /could not be decoded/],
  ])('%s: the queued stops are sent before the close, the other calls are not', async (_kind, rawFrame, problem) => {
    const { client, socket, framesSentBeforeClose } = await fullBufferClient();
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    const jogStop = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } });
    // A stop whose caller has already been answered (CANCELLED) is flushed too.
    const abortController = new AbortController();
    const abortedSpindleOff = client.linuxcnc.sendCommand(
      { spindle: { command: SpindleCommand.SPINDLE_CMD_OFF, spindle: 0 } },
      { signal: abortController.signal }
    );
    abortController.abort();
    await expectRpcError(abortedSpindleOff, GrpcStatusCode.CANCELLED);
    // Made after the stops, so not overtaken: they wait in the other lane.
    const mdiCall = client.linuxcnc.sendCommand({ mdi: { command: 'G0 X1' } });
    const statusCall = client.linuxcnc.getStatus();
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/UploadFile']);

    socket.deliverRaw(rawFrame);
    expect(sentMethods(socket)).toEqual([
      '/linuxcnc.LinuxCNCService/UploadFile',
      SEND_COMMAND,
      SEND_COMMAND,
      SEND_COMMAND,
    ]);
    expect(socket.sentFrames.slice(1).map((frame) => frame.callId)).toEqual([2, 3, 4]);
    expect(LinuxCNCCommand.decode(socket.sentFrames[3].start!.request).spindle?.command).toBe(
      SpindleCommand.SPINDLE_CMD_OFF
    );
    expect(framesSentBeforeClose).toEqual([4]);
    expect(socket.closeCalls).toEqual([{ code: 4000, reason: 'protocol error' }]);
    for (const sentStop of [estop, jogStop]) {
      const stopError = await expectRpcError(sentStop, GrpcStatusCode.UNAVAILABLE);
      expect(stopError.details).toMatch(problem);
      expect(stopError.details).not.toMatch(/not sent/);
    }
    for (const unsentCall of [mdiCall, statusCall]) {
      const callError = await expectRpcError(unsentCall, GrpcStatusCode.UNAVAILABLE);
      expect(callError.details).toMatch(problem);
    }
    expect(vi.getTimerCount()).toBe(0);
  });

  it('a send() that throws during the flush ends the connection with it, and the stops after it were not sent', async () => {
    const { client, socket } = await fullBufferClient();
    const estop = client.linuxcnc.sendCommand({ state: { state: TaskState.STATE_ESTOP } });
    const jogStop = client.linuxcnc.sendCommand({ jog: { type: JogType.JOG_STOP, index: 0 } });
    socket.send = () => {
      throw new Error('send exploded');
    };
    socket.deliverRaw('not binary');
    expect(socket.closeCalls).toEqual([{ code: 4001, reason: 'send failed' }]);
    const estopError = await expectRpcError(estop, GrpcStatusCode.UNAVAILABLE);
    expect(estopError.details).toMatch(/send exploded/);
    const jogStopError = await expectRpcError(jogStop, GrpcStatusCode.UNAVAILABLE);
    expect(jogStopError.details).toMatch(/send exploded\. This stop was not sent$/);
    expect(sentMethods(socket)).toEqual(['/linuxcnc.LinuxCNCService/UploadFile']);
  });
});
