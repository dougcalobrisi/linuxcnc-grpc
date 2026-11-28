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
  LinuxCNCStatus,
  TaskMode,
} from '../browser';
import {
  DEFAULT_MAX_BUFFERED_STREAM_MESSAGES,
  GrpcStatusCode,
  LinuxCNCWebSocketClient,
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
    this.sentFrames.push(ClientFrame.decode(data));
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
    void client.linuxcnc.getStatus();
    void client.linuxcnc.getStatus({}, { timeoutMs: 2500 });
    void client.linuxcnc.getStatus({}, { timeoutMs: 0 });

    const [withoutTimeout, withTimeout, withZeroTimeout] = socket.sentFrames;
    expect(withoutTimeout.start?.method).toBe('/linuxcnc.LinuxCNCService/GetStatus');
    expect(GetStatusRequest.decode(withoutTimeout.start!.request)).toEqual(GetStatusRequest.create());
    expect(withoutTimeout.start?.timeoutMs).toBeUndefined();
    expect(withTimeout.start?.timeoutMs).toBe(2500);
    expect(withZeroTimeout.start?.timeoutMs).toBe(0);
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
    void client.linuxcnc.getStatus({}, { timeoutMs: 2 ** 32 - 1 });
    expect(socket.sentFrames.map((frame) => frame.start?.timeoutMs)).toEqual([2 ** 32 - 1]);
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
