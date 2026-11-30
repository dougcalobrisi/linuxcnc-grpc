/**
 * The browser client against a fake WebSocket whose send() can be made to
 * throw, and against server frames built byte by byte:
 *
 * - A send() that throws (on the flush at open, for a start after the open,
 *   or for a cancel) ends the connection: nothing more is sent, the socket is
 *   closed with 4001, opened() and every outstanding call settle with
 *   UNAVAILABLE, and a cancelled call still reports its own outcome.
 * - A ServerFrame's `kind` oneof is read as protobuf parsers read it (the
 *   last member on the wire wins, repeated `end` members merge), so the
 *   browser client and Python's WhichOneof agree on every frame.
 * - The client's list of stops (stop-commands.ts) gives the answers of the
 *   server's only_stops_things on the shared vectors in
 *   tests/fixtures/stop_command_vectors.json, hand-built requests included.
 */

import * as fs from 'fs';
import * as path from 'path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  GetStatusRequest,
  LinuxCNCCommand,
  LinuxCNCStatus,
  TaskMode,
  TaskState,
} from '../browser';
import {
  GrpcStatusCode,
  LinuxCNCWebSocketClient,
  WebSocketLike,
  WebSocketRpcError,
  type AbortSignalLike,
} from '../browser/client';
import { callOnlyStopsThings, encodedCommandOnlyStopsThings } from '../browser/stop-commands';
import { ClientFrame } from '../browser/websocket';

type SocketEventListener = (event: any) => void;

class ThrowingWebSocket implements WebSocketLike {
  static createdSockets: ThrowingWebSocket[] = [];

  binaryType = 'blob';
  readyState = 0;
  /** How many more send() calls succeed before every later one throws. Infinity: never throws. */
  sendsBeforeFailure = Infinity;
  sendAttempts = 0;
  /** What a failing send() throws. */
  failureValue: unknown = new Error('send exploded');
  readonly sentFrames: ClientFrame[] = [];
  readonly closeCalls: Array<{ code?: number; reason?: string }> = [];
  private readonly listenersByType = new Map<string, SocketEventListener[]>();

  constructor(readonly url: string) {
    ThrowingWebSocket.createdSockets.push(this);
  }

  addEventListener(type: string, listener: SocketEventListener): void {
    const listeners = this.listenersByType.get(type) ?? [];
    listeners.push(listener);
    this.listenersByType.set(type, listeners);
  }

  send(data: Uint8Array): void {
    this.sendAttempts += 1;
    if (this.sendsBeforeFailure <= 0) {
      throw this.failureValue;
    }
    this.sendsBeforeFailure -= 1;
    this.sentFrames.push(ClientFrame.decode(data));
  }

  close(code?: number, reason?: string): void {
    this.closeCalls.push({ code, reason });
    this.readyState = 2;
  }

  acceptConnection(): void {
    this.readyState = 1;
    this.emit('open', {});
  }

  deliverBytes(frameBytes: Uint8Array): void {
    this.emit('message', {
      data: frameBytes.buffer.slice(frameBytes.byteOffset, frameBytes.byteOffset + frameBytes.byteLength),
    });
  }

  private emit(type: string, event: unknown): void {
    for (const listener of this.listenersByType.get(type) ?? []) {
      listener(event);
    }
  }
}

/** An AbortSignal that counts its listeners. */
class CountingSignal implements AbortSignalLike {
  aborted = false;
  readonly listeners = new Set<() => void>();
  addEventListener(_type: 'abort', listener: () => void): void {
    this.listeners.add(listener);
  }
  removeEventListener(_type: 'abort', listener: () => void): void {
    this.listeners.delete(listener);
  }
  abort(): void {
    this.aborted = true;
    for (const listener of [...this.listeners]) {
      listener();
    }
  }
}

function newClient(): { client: LinuxCNCWebSocketClient; socket: ThrowingWebSocket } {
  const client = new LinuxCNCWebSocketClient('ws://bridge.test', { WebSocket: ThrowingWebSocket });
  const socket = ThrowingWebSocket.createdSockets[ThrowingWebSocket.createdSockets.length - 1];
  return { client, socket };
}

function settleMicrotasks(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

async function rejectionOf(promise: Promise<unknown>): Promise<unknown> {
  return promise.then(
    () => {
      throw new Error('expected a rejection');
    },
    (failure: unknown) => failure
  );
}

async function expectRpcError(promise: Promise<unknown>, code: number): Promise<WebSocketRpcError> {
  const error = await rejectionOf(promise);
  expect(error).toBeInstanceOf(WebSocketRpcError);
  expect((error as WebSocketRpcError).code).toBe(code);
  return error as WebSocketRpcError;
}

/** A stream's outcome: the messages it yielded and the error it ended with, if any. */
async function drain(stream: AsyncIterable<unknown>): Promise<{ messages: unknown[]; error: unknown }> {
  const messages: unknown[] = [];
  try {
    for await (const message of stream) {
      messages.push(message);
    }
    return { messages, error: undefined };
  } catch (error) {
    return { messages, error };
  }
}

afterEach(() => {
  ThrowingWebSocket.createdSockets = [];
});

describe('a send() that throws', () => {
  it('on the flush at open: stops flushing, closes with 4001 and fails opened() and every call', async () => {
    const { client, socket } = newClient();
    const firstCall = client.linuxcnc.getStatus();
    const secondCall = client.linuxcnc.getStatus();
    const stream = client.linuxcnc.streamStatus();
    socket.sendsBeforeFailure = 1;
    socket.acceptConnection();

    expect(socket.sentFrames).toHaveLength(1);
    expect(socket.sendAttempts).toBe(2);
    expect(socket.closeCalls).toEqual([{ code: 4001, reason: 'send failed' }]);
    expect(client.isClosed).toBe(true);
    await expectRpcError(client.opened(), GrpcStatusCode.UNAVAILABLE);
    const firstError = await expectRpcError(firstCall, GrpcStatusCode.UNAVAILABLE);
    expect(firstError.details).toContain('send exploded');
    await expectRpcError(secondCall, GrpcStatusCode.UNAVAILABLE);
    const streamOutcome = await drain(stream);
    expect((streamOutcome.error as WebSocketRpcError).code).toBe(GrpcStatusCode.UNAVAILABLE);

    await expectRpcError(client.linuxcnc.getStatus(), GrpcStatusCode.UNAVAILABLE);
    expect(socket.sendAttempts).toBe(2);
  });

  it('for a start after the open: the call fails asynchronously, the others now, and nothing more is sent', async () => {
    const { client, socket } = newClient();
    socket.acceptConnection();
    await client.opened();
    const runningCall = client.linuxcnc.getStatus();
    const runningStream = client.linuxcnc.streamStatus();
    socket.sendsBeforeFailure = 0;

    const signal = new CountingSignal();
    let failingCall: Promise<unknown> | undefined;
    expect(() => {
      failingCall = client.linuxcnc.getStatus({}, { signal });
    }).not.toThrow();
    let failingStream: AsyncIterable<unknown> | undefined;
    expect(() => {
      failingStream = client.linuxcnc.streamStatus();
    }).not.toThrow();

    expect(socket.closeCalls).toEqual([{ code: 4001, reason: 'send failed' }]);
    await expectRpcError(failingCall as Promise<unknown>, GrpcStatusCode.UNAVAILABLE);
    expect(signal.listeners.size).toBe(0);
    expect(((await drain(failingStream as AsyncIterable<unknown>)).error as WebSocketRpcError).code).toBe(
      GrpcStatusCode.UNAVAILABLE
    );
    await expectRpcError(runningCall, GrpcStatusCode.UNAVAILABLE);
    expect(((await drain(runningStream)).error as WebSocketRpcError).code).toBe(GrpcStatusCode.UNAVAILABLE);
    // Only the first failing start reached send(); the second call found the connection closed.
    expect(socket.sendAttempts).toBe(3);
  });

  it('that cannot be turned into text still ends the connection, with a fixed detail', async () => {
    const { client, socket } = newClient();
    const call = client.linuxcnc.getStatus();
    socket.failureValue = Object.create(null);
    socket.sendsBeforeFailure = 0;
    socket.acceptConnection();
    expect(socket.closeCalls).toEqual([{ code: 4001, reason: 'send failed' }]);
    await expectRpcError(client.opened(), GrpcStatusCode.UNAVAILABLE);
    const error = await expectRpcError(call, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toContain('a value that cannot be shown as text');
  });

  it('for a unary start, then an abort in the same turn: the call stays UNAVAILABLE', async () => {
    const { client, socket } = newClient();
    socket.acceptConnection();
    await client.opened();
    socket.sendsBeforeFailure = 0;
    const signal = new CountingSignal();
    const call = client.linuxcnc.getStatus({}, { signal });
    signal.abort();
    await expectRpcError(call, GrpcStatusCode.UNAVAILABLE);
    expect(signal.listeners.size).toBe(0);
    expect(socket.closeCalls).toEqual([{ code: 4001, reason: 'send failed' }]);
  });

  it('for a stream start, then cancel() in the same turn: the stream stays UNAVAILABLE', async () => {
    const { client, socket } = newClient();
    socket.acceptConnection();
    await client.opened();
    socket.sendsBeforeFailure = 0;
    const signal = new CountingSignal();
    const stream = client.linuxcnc.streamStatus({}, { signal });
    expect(socket.sendAttempts).toBe(1);
    stream.cancel();
    signal.abort();
    await expectRpcError(stream.accepted, GrpcStatusCode.UNAVAILABLE);
    expect(((await drain(stream)).error as WebSocketRpcError).code).toBe(GrpcStatusCode.UNAVAILABLE);
    expect(signal.listeners.size).toBe(0);
    expect(socket.closeCalls).toEqual([{ code: 4001, reason: 'send failed' }]);
  });

  describe('for a cancel: the cancelled call keeps its own outcome and the others get UNAVAILABLE', () => {
    async function openClientWithRunningCalls() {
      const { client, socket } = newClient();
      socket.acceptConnection();
      await client.opened();
      const otherCall = client.linuxcnc.getStatus();
      return { client, socket, otherCall };
    }

    async function expectConnectionEnded(socket: ThrowingWebSocket, otherCall: Promise<unknown>) {
      expect(socket.closeCalls).toEqual([{ code: 4001, reason: 'send failed' }]);
      await expectRpcError(otherCall, GrpcStatusCode.UNAVAILABLE);
    }

    it('a unary call aborted by its signal is CANCELLED', async () => {
      const { client, socket, otherCall } = await openClientWithRunningCalls();
      const signal = new CountingSignal();
      const call = client.linuxcnc.getStatus({}, { signal });
      socket.sendsBeforeFailure = 0;
      signal.abort();
      await expectRpcError(call, GrpcStatusCode.CANCELLED);
      await expectConnectionEnded(socket, otherCall);
    });

    it('a stream cancelled with cancel() is CANCELLED', async () => {
      const { client, socket, otherCall } = await openClientWithRunningCalls();
      const stream = client.linuxcnc.streamStatus();
      const iterator = stream[Symbol.asyncIterator]();
      const pendingRead = iterator.next();
      socket.sendsBeforeFailure = 0;
      stream.cancel();
      await expectRpcError(pendingRead, GrpcStatusCode.CANCELLED);
      await expectConnectionEnded(socket, otherCall);
    });

    it('a stream whose loop is left ends without an error', async () => {
      const { client, socket, otherCall } = await openClientWithRunningCalls();
      const stream = client.linuxcnc.streamStatus();
      const iterator = stream[Symbol.asyncIterator]();
      socket.sendsBeforeFailure = 0;
      await iterator.return?.();
      expect(await iterator.next()).toEqual({ done: true, value: undefined });
      await expectConnectionEnded(socket, otherCall);
    });

    it('a stream whose reader fell behind is RESOURCE_EXHAUSTED after its kept messages', async () => {
      const { client, socket, otherCall } = await openClientWithRunningCalls();
      const stream = client.linuxcnc.streamStatus({}, { maxBufferedMessages: 1 });
      const streamCallId = socket.sentFrames[socket.sentFrames.length - 1].callId;
      const statusBytes = LinuxCNCStatus.encode(
        LinuxCNCStatus.fromPartial({ task: { taskMode: TaskMode.MODE_MDI } })
      ).finish();
      socket.sendsBeforeFailure = 0;
      socket.deliverBytes(messageFrame(streamCallId, statusBytes));
      socket.deliverBytes(messageFrame(streamCallId, statusBytes));
      const outcome = await drain(stream);
      expect(outcome.messages).toHaveLength(1);
      expect((outcome.error as WebSocketRpcError).code).toBe(GrpcStatusCode.RESOURCE_EXHAUSTED);
      await expectConnectionEnded(socket, otherCall);
    });
  });
});

// --- ServerFrame bytes, field by field (proto/websocket.proto) ---

function varint(value: number): number[] {
  const bytes: number[] = [];
  let remaining = value >>> 0;
  while (remaining >= 0x80) {
    bytes.push((remaining & 0x7f) | 0x80);
    remaining >>>= 7;
  }
  bytes.push(remaining);
  return bytes;
}

function lengthDelimited(fieldNumber: number, payload: Uint8Array | number[]): number[] {
  return [...varint((fieldNumber << 3) | 2), ...varint(payload.length), ...payload];
}

const callIdField = (callId: number) => [0x08, ...varint(callId)];
const headersField = () => lengthDelimited(2, []);
const messageField = (messageBytes: Uint8Array) => lengthDelimited(3, messageBytes);
const endField = (statusCode?: number, statusMessage?: string, reason?: string) =>
  lengthDelimited(4, [
    ...(statusCode === undefined ? [] : [0x08, ...varint(statusCode)]),
    ...(statusMessage === undefined ? [] : lengthDelimited(2, new TextEncoder().encode(statusMessage))),
    ...(reason === undefined ? [] : lengthDelimited(3, new TextEncoder().encode(reason))),
  ]);

function frame(...fields: number[][]): Uint8Array {
  return new Uint8Array(fields.flat());
}

function messageFrame(callId: number, messageBytes: Uint8Array): Uint8Array {
  return frame(callIdField(callId), messageField(messageBytes));
}

describe('a ServerFrame with more than one member of its oneof', () => {
  async function openClient() {
    const { client, socket } = newClient();
    socket.acceptConnection();
    await client.opened();
    return { client, socket };
  }

  const statusBytes = LinuxCNCStatus.encode(
    LinuxCNCStatus.fromPartial({ task: { taskMode: TaskMode.MODE_AUTO } })
  ).finish();

  it('end then message is a message, as Python reads it: the call goes on', async () => {
    const { client, socket } = await openClient();
    const call = client.linuxcnc.getStatus(GetStatusRequest.fromPartial({}));
    const callId = socket.sentFrames[0].callId;
    // Python: ServerFrame.FromString(...).WhichOneof('kind') == 'message'.
    socket.deliverBytes(frame(callIdField(callId), endField(), messageField(statusBytes)));
    socket.deliverBytes(frame(callIdField(callId), endField()));
    const status = await call;
    expect(status.task?.taskMode).toBe(TaskMode.MODE_AUTO);
  });

  it('message then end is an end: the message is not delivered', async () => {
    const { client, socket } = await openClient();
    const stream = client.linuxcnc.streamStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverBytes(frame(callIdField(callId), messageField(statusBytes), endField()));
    expect(await drain(stream)).toEqual({ messages: [], error: undefined });
  });

  it('headers then message is a message, and message then headers is headers', async () => {
    const { client, socket } = await openClient();
    const stream = client.linuxcnc.streamStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverBytes(frame(callIdField(callId), headersField(), messageField(statusBytes)));
    socket.deliverBytes(frame(callIdField(callId), messageField(statusBytes), headersField()));
    socket.deliverBytes(frame(callIdField(callId), endField()));
    const outcome = await drain(stream);
    expect(outcome.messages).toHaveLength(1);
    expect(outcome.error).toBeUndefined();
  });

  it('two end members merge: the status code of one and the details of the other', async () => {
    const { client, socket } = await openClient();
    const call = client.linuxcnc.getStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverBytes(frame(callIdField(callId), endField(GrpcStatusCode.INTERNAL), endField(undefined, 'boom')));
    const error = await expectRpcError(call, GrpcStatusCode.INTERNAL);
    expect(error.details).toBe('boom');
  });

  it('an end carries its reason, and two end members merge it field by field', async () => {
    const { client, socket } = await openClient();
    const firstCall = client.linuxcnc.getStatus();
    const secondCall = client.linuxcnc.getStatus();
    const [firstCallId, secondCallId] = socket.sentFrames.map((sentFrame) => sentFrame.callId);
    socket.deliverBytes(frame(callIdField(firstCallId), endField(GrpcStatusCode.UNAVAILABLE, 'down', 'not-connected')));
    socket.deliverBytes(
      frame(
        callIdField(secondCallId),
        endField(GrpcStatusCode.UNAVAILABLE, undefined, 'linuxcnc-gone'),
        endField(undefined, 'gone'),
        endField(undefined, undefined, 'not-connected')
      )
    );
    const firstError = await expectRpcError(firstCall, GrpcStatusCode.UNAVAILABLE);
    expect([firstError.details, firstError.reason]).toEqual(['down', 'not-connected']);
    const secondError = await expectRpcError(secondCall, GrpcStatusCode.UNAVAILABLE);
    expect([secondError.details, secondError.reason]).toEqual(['gone', 'not-connected']);
  });

  it('an end without a reason gives an error whose reason is empty', async () => {
    const { client, socket } = await openClient();
    const call = client.linuxcnc.getStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverBytes(frame(callIdField(callId), endField(GrpcStatusCode.UNAVAILABLE, 'down')));
    const error = await expectRpcError(call, GrpcStatusCode.UNAVAILABLE);
    expect(error.reason).toBe('');
    expect(new WebSocketRpcError(GrpcStatusCode.INTERNAL, 'x').reason).toBe('');
  });

  it('a leading byte order mark in a string is kept, as protobuf keeps it', async () => {
    const { client, socket } = await openClient();
    const call = client.linuxcnc.getStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverBytes(
      frame(callIdField(callId), endField(GrpcStatusCode.UNAVAILABLE, '﻿down', '﻿')),
    );
    const error = await expectRpcError(call, GrpcStatusCode.UNAVAILABLE);
    expect([error.details, error.reason]).toEqual(['﻿down', '﻿']);
  });

  it('an end, another member, then an end does not merge across the other member', async () => {
    const { client, socket } = await openClient();
    const call = client.linuxcnc.getStatus();
    const callId = socket.sentFrames[0].callId;
    socket.deliverBytes(
      frame(callIdField(callId), endField(GrpcStatusCode.INTERNAL), messageField(statusBytes), endField(undefined, 'later'))
    );
    // The second end alone: status 0, so OK with no message.
    const error = await expectRpcError(call, GrpcStatusCode.INTERNAL);
    expect(error.details).toContain('0 response messages');
  });

  it('the last of two message members is the one delivered, and unknown fields are skipped', async () => {
    const { client, socket } = await openClient();
    const call = client.linuxcnc.getStatus();
    const callId = socket.sentFrames[0].callId;
    const firstStatusBytes = LinuxCNCStatus.encode(
      LinuxCNCStatus.fromPartial({ task: { taskMode: TaskMode.MODE_MANUAL } })
    ).finish();
    socket.deliverBytes(
      frame(callIdField(callId), messageField(firstStatusBytes), [0x28, 0x07], lengthDelimited(9, [1, 2]), messageField(statusBytes))
    );
    socket.deliverBytes(frame(callIdField(callId), endField()));
    expect((await call).task?.taskMode).toBe(TaskMode.MODE_AUTO);
    await settleMicrotasks();
    expect(client.isClosed).toBe(false);
  });
});

describe('a ServerFrame that protobuf parsers refuse', () => {
  function hexBytes(hex: string): Uint8Array {
    const digits = hex.replace(/\s+/g, '');
    return new Uint8Array((digits.match(/../g) ?? []).map((pair) => parseInt(pair, 16)));
  }

  // Each is refused by Python's ServerFrame.FromString as well (checked with the repo's websocket_pb2).
  const refusedFrames: Array<[string, string]> = [
    ['two invalid end payloads that would join into an OK end', '0801 2201 08 2201 00'],
    ['headers whose payload is a truncated varint', '0801 1201 80'],
    ['a stray end-group tag at the top level, before an end', '0801 2c 2200'],
    ['an unknown group closed by another field number', '0801 2b 34 2200'],
    ['a length of 2^32', '0801 1a 8080808010'],
    ['a status message that is not UTF-8', '0801 2204 1202fffe'],
    ['a reason that is not UTF-8', '0801 2206 080e 1a02fffe'],
    ['field number 0', '0801 02 00'],
    ['wire type 6', '0801 2e 2200'],
    ['a truncated fixed64 field', '0801 29 0102'],
    ['the end tag written in six bytes (protobuf reads a tag from at most five)', '0801 a28080808000 00'],
  ];

  it.each(refusedFrames)('%s closes the connection with 4000 and fails the call', async (_name, hex) => {
    const { client, socket } = newClient();
    socket.acceptConnection();
    await client.opened();
    const call = client.linuxcnc.getStatus();
    expect(socket.sentFrames[0].callId).toBe(1);
    socket.deliverBytes(hexBytes(hex));
    expect(socket.closeCalls).toEqual([{ code: 4000, reason: 'protocol error' }]);
    const error = await expectRpcError(call, GrpcStatusCode.UNAVAILABLE);
    expect(error.details).toContain('could not be decoded');
  });

  it('the end tag written in five bytes is read as the end', async () => {
    const { client, socket } = newClient();
    socket.acceptConnection();
    await client.opened();
    const call = client.linuxcnc.getStatus();
    // end{} (an OK end without a message) whose tag 0x22 is written in five bytes.
    socket.deliverBytes(hexBytes('0801 a280808000 00'));
    await expectRpcError(call, GrpcStatusCode.INTERNAL);
    expect(socket.closeCalls).toEqual([]);
  });

  it('an unknown group closed by its own field number is skipped', async () => {
    const { client, socket } = newClient();
    socket.acceptConnection();
    await client.opened();
    const call = client.linuxcnc.getStatus();
    // A group of field 5 holding a varint, then end{status_code 13, status_message ""}.
    socket.deliverBytes(hexBytes('0801 2b 0801 2c 2204 080d 1200'));
    const error = await expectRpcError(call, GrpcStatusCode.INTERNAL);
    expect(error.details).toBe('');
    expect(socket.closeCalls).toEqual([]);
  });
});

describe('which SendCommand requests only stop things (only_stops_things in stop_commands.py)', () => {
  // The same vectors tests/test_stop_command_vectors.py runs through only_stops_things.
  interface StopCommandVector {
    name: string;
    /** The request as proto3 JSON; absent for hand-built bytes. */
    command?: unknown;
    /** The request's encoding by linuxcnc_pb2 (or the hand-built bytes). */
    hex: string;
    /** What the server decides, always. */
    only_stops_things: boolean;
    /** Present only where the browser client's answer is documented to differ; then `divergence` says why. */
    browser_client_answers?: boolean;
    divergence?: string;
  }
  const vectors: StopCommandVector[] = JSON.parse(
    fs.readFileSync(path.join(__dirname, '../../../../tests/fixtures/stop_command_vectors.json'), 'utf-8')
  ).cases;
  const cases = vectors.map((vector): [string, StopCommandVector] => [vector.name, vector]);
  const typedCases = cases.filter(([, vector]) => vector.command !== undefined);

  function hexBytes(hex: string): Uint8Array {
    return new Uint8Array((hex.match(/../g) ?? []).map((pair) => parseInt(pair, 16)));
  }

  function hexOf(bytes: Uint8Array): string {
    return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
  }

  it('the vectors hold stops and other commands', () => {
    expect(vectors.some((vector) => vector.only_stops_things)).toBe(true);
    expect(vectors.some((vector) => !vector.only_stops_things)).toBe(true);
  });

  it.each(cases)('%s', (_name, vector) => {
    const expected = vector.browser_client_answers ?? vector.only_stops_things;
    expect(encodedCommandOnlyStopsThings(hexBytes(vector.hex))).toBe(expected);
    expect(callOnlyStopsThings('/linuxcnc.LinuxCNCService/SendCommand', hexBytes(vector.hex))).toBe(expected);
  });

  it('no vector is a stop for the server and not for the browser client', () => {
    // The safe direction only: a divergence may make the browser client treat
    // more requests as stops (the server then refuses them), never fewer.
    const missed = vectors.filter(
      (vector) => vector.only_stops_things && !encodedCommandOnlyStopsThings(hexBytes(vector.hex))
    );
    expect(missed.map((vector) => vector.name)).toEqual([]);
    for (const vector of vectors.filter((each) => each.browser_client_answers !== undefined)) {
      expect(vector.only_stops_things).toBe(false);
      expect(vector.browser_client_answers).toBe(true);
      expect(vector.divergence).toMatch(/\S/);
    }
  });

  it.each(typedCases)('%s: the client encodes it as linuxcnc_pb2 does', (_name, vector) => {
    expect(hexOf(LinuxCNCCommand.encode(LinuxCNCCommand.fromJSON(vector.command)).finish())).toBe(vector.hex);
  });

  it('only on LinuxCNCService.SendCommand', () => {
    const estop = LinuxCNCCommand.encode(
      LinuxCNCCommand.fromPartial({ state: { state: TaskState.STATE_ESTOP } })
    ).finish();
    expect(callOnlyStopsThings('/linuxcnc.LinuxCNCService/SendCommand', estop)).toBe(true);
    expect(callOnlyStopsThings('/hal.HalService/SendCommand', estop)).toBe(false);
    expect(callOnlyStopsThings('/linuxcnc.LinuxCNCService/WaitComplete', estop)).toBe(false);
  });
});
