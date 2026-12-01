/**
 * Client for the server's WebSocket bridge, for browsers and other runtimes
 * with a WebSocket (Node 22 and later have one built in).
 *
 * The bridge carries the gRPC API over one WebSocket; the frame format is
 * described in proto/websocket.proto. This module imports nothing from
 * @grpc/grpc-js or from Node, so it can be bundled for a web page.
 *
 * @example
 * ```typescript
 * import { LinuxCNCWebSocketClient } from 'linuxcnc-grpc/browser';
 *
 * const client = new LinuxCNCWebSocketClient('ws://localhost:8080');
 * const status = await client.linuxcnc.getStatus({}, { timeoutMs: 5000 });
 * for await (const update of client.linuxcnc.streamStatus({ intervalMs: 200 })) {
 *   console.log(update.position?.actualPosition);
 * }
 * client.close();
 * ```
 */

import { BinaryReader, BinaryWriter } from '@bufbuild/protobuf/wire';
import {
  CommandResponse,
  DeleteFileRequest,
  DeleteFileResponse,
  ErrorMessage,
  GetMachineConfigRequest,
  GetServerInfoRequest,
  GetStatusRequest,
  LinuxCNCCommand,
  LinuxCNCStatus,
  ListFilesRequest,
  ListFilesResponse,
  MachineConfig,
  ReadFileRequest,
  ReadFileResponse,
  ResolveFileRequest,
  ResolveFileResponse,
  ServerInfo,
  StreamErrorsRequest,
  StreamStatusRequest,
  UploadFileRequest,
  UploadFileResponse,
  WaitCompleteRequest,
} from './linuxcnc';
import {
  GetSystemStatusRequest,
  GetValueCommand,
  GetValueResponse,
  HalCommand,
  HalCommandResponse,
  HalStreamStatusRequest,
  HalSystemStatus,
  QueryComponentsCommand,
  QueryComponentsResponse,
  QueryParamsCommand,
  QueryParamsResponse,
  QueryPinsCommand,
  QueryPinsResponse,
  QuerySignalsCommand,
  QuerySignalsResponse,
  ValueChangeBatch,
  WatchRequest,
} from './hal';
import { ClientFrame } from './websocket';
import { callOnlyStopsThings, SEND_COMMAND_METHOD } from './stop-commands';
import { StrictWireReader, WIRE_TYPE_LENGTH_DELIMITED, WIRE_TYPE_VARINT } from './wire-reader';

/** The WebSocket subprotocol the bridge speaks. */
export const WEBSOCKET_SUBPROTOCOL = 'linuxcnc-grpc.v1';

export const LINUXCNC_SERVICE_NAME = 'linuxcnc.LinuxCNCService';
export const HAL_SERVICE_NAME = 'hal.HalService';

/** gRPC status codes (https://grpc.github.io/grpc/core/md_doc_statuscodes.html). */
export const GrpcStatusCode = {
  OK: 0,
  CANCELLED: 1,
  UNKNOWN: 2,
  INVALID_ARGUMENT: 3,
  DEADLINE_EXCEEDED: 4,
  NOT_FOUND: 5,
  ALREADY_EXISTS: 6,
  PERMISSION_DENIED: 7,
  RESOURCE_EXHAUSTED: 8,
  FAILED_PRECONDITION: 9,
  ABORTED: 10,
  OUT_OF_RANGE: 11,
  UNIMPLEMENTED: 12,
  INTERNAL: 13,
  UNAVAILABLE: 14,
  DATA_LOSS: 15,
  UNAUTHENTICATED: 16,
} as const;

/** Largest value of CallStart.timeout_ms, a uint32. */
const MAX_TIMEOUT_MS = 0xffffffff;

/**
 * How long after its deadline a call that was sent is given up locally, in
 * milliseconds, if no answer has come (as LOCAL_DEADLINE_MARGIN_SECONDS in
 * the Python client). The server ends a call at its deadline, so its own
 * answer normally arrives first; this is for a connection that no longer
 * carries anything (a peer gone without closing).
 */
export const LOCAL_DEADLINE_MARGIN_MS = 1000;

/** The longest delay setTimeout keeps; a longer one fires at once. */
const MAX_TIMER_DELAY_MS = 2 ** 31 - 1;

/**
 * The largest ClientFrame the client sends, in bytes, unless the client
 * option maxMessageBytes says otherwise: the bridge's default message limit
 * (the server's 10 MiB upload cap plus 1 MiB, plus 1 KiB for the frame
 * around the request; DEFAULT_MAX_MESSAGE_BYTES in websocket_bridge.py). The
 * bridge closes the whole connection (code 1009) on a larger message, so a
 * call whose frame is larger fails alone, with RESOURCE_EXHAUSTED, and
 * nothing is sent.
 */
export const DEFAULT_MAX_MESSAGE_BYTES = 10 * 1024 * 1024 + 1024 * 1024 + 1024;

/**
 * How many received messages a stream keeps for a reader that has not read
 * them yet, unless CallOptions.maxBufferedMessages or the client option
 * maxBufferedStreamMessages says otherwise. One more and the stream fails
 * with RESOURCE_EXHAUSTED (see ServerStream).
 */
export const DEFAULT_MAX_BUFFERED_STREAM_MESSAGES = 1024;

/** Close code the client uses for a frame it cannot read (4000-4999 are free for applications). */
const PROTOCOL_ERROR_CLOSE_CODE = 4000;
/** Close code the client uses when the socket's send() threw. */
const SEND_FAILED_CLOSE_CODE = 4001;
const NORMAL_CLOSE_CODE = 1000;

// WebSocket.readyState value.
const SOCKET_OPEN = 1;

/**
 * The client hands a frame to the socket only while the socket's
 * `bufferedAmount` is below this many bytes (256 KiB); otherwise the frame
 * waits in the client's own outgoing queue, where a cancel or a stop can
 * still go ahead of it. Once handed to the socket, a frame is sent in turn:
 * nothing can overtake it there.
 */
export const OUTGOING_BUFFER_THRESHOLD_BYTES = 256 * 1024;

/**
 * How often, in milliseconds, the client looks at `bufferedAmount` again
 * while frames wait in its outgoing queue. A WebSocket has no event for its
 * buffer draining, so the client polls, and only while frames wait.
 */
export const OUTGOING_QUEUE_POLL_INTERVAL_MS = 10;

/** A failed call: the gRPC status code and details the server (or the client) gave. */
export class WebSocketRpcError extends Error {
  /** gRPC status code, see GrpcStatusCode. */
  readonly code: number;
  /** The status details. */
  readonly details: string;
  /**
   * The server's `linuxcnc-grpc-reason` trailing metadata, as the bridge
   * passed it on in `CallEnd.reason`, `''` when the server set none:
   * `'not-connected'` (the server is waiting for LinuxCNC), `'linuxcnc-gone'`
   * (the LinuxCNC it was attached to has gone) and `'status-unreadable'`
   * (LinuxCNC is connected, but its status cannot be read right now) with
   * UNAVAILABLE, and `'ini-not-read-in-cycle'` (GetMachineConfig before the
   * server has read the INI file) with FAILED_PRECONDITION. Only the first
   * two mean LinuxCNC is not there. A closed connection, a local abort or
   * cancel, and a refusal by the bridge never set it.
   */
  readonly reason: string;

  constructor(code: number, details: string, reason = '') {
    super(`${grpcStatusName(code)}: ${details}`);
    this.name = 'WebSocketRpcError';
    this.code = code;
    this.details = details;
    this.reason = reason;
  }
}

function grpcStatusName(code: number): string {
  for (const [statusName, statusNumber] of Object.entries(GrpcStatusCode)) {
    if (statusNumber === code) {
      return statusName;
    }
  }
  return `status ${code}`;
}

/** The parts of a WebSocket the client uses. Browser, Node 22 and `ws` sockets all fit. */
export interface WebSocketLike {
  binaryType: string;
  readonly readyState: number;
  /**
   * Bytes handed to send() and not yet sent. Without it (an adapter that
   * has none) the client hands every frame to send() at once.
   */
  readonly bufferedAmount?: number;
  send(data: Uint8Array): void;
  close(code?: number, reason?: string): void;
  addEventListener(type: 'open' | 'message' | 'close' | 'error', listener: (event: any) => void): void;
}

/** A WebSocket constructor, such as the global `WebSocket` or the one of the `ws` package. */
export type WebSocketConstructorLike = new (url: string, protocols?: string | string[]) => WebSocketLike;

/** The parts of an AbortSignal the client uses. */
export interface AbortSignalLike {
  readonly aborted: boolean;
  addEventListener(type: 'abort', listener: () => void): void;
  removeEventListener(type: 'abort', listener: () => void): void;
}

export interface LinuxCNCWebSocketClientOptions {
  /** WebSocket constructor to use. Defaults to the global `WebSocket`. */
  WebSocket?: WebSocketConstructorLike;
  /**
   * The default bound on unread messages for this client's streams, a whole
   * number of at least 1. Defaults to DEFAULT_MAX_BUFFERED_STREAM_MESSAGES.
   * CallOptions.maxBufferedMessages overrides it for one call.
   */
  maxBufferedStreamMessages?: number;
  /**
   * The largest ClientFrame this client sends, in bytes, a whole number of
   * at least 1. Defaults to DEFAULT_MAX_MESSAGE_BYTES, the bridge's default;
   * set it to the bridge's limit if that was changed. A call whose start
   * frame is larger fails with RESOURCE_EXHAUSTED and nothing is sent.
   */
  maxMessageBytes?: number;
}

export interface CallOptions {
  /**
   * Deadline in milliseconds, counted from when the method is called. A
   * whole number from 0 to 4294967295; unset means no deadline.
   *
   * The time a call's start frame waits in the client (for the connection to
   * open, or in the outgoing queue behind a large frame) counts: the frame
   * carries the time that is left as CallStart.timeout_ms, and the server
   * ends the call with DEADLINE_EXCEEDED when that passes. A start still
   * waiting when the deadline passes is never sent: the call fails with
   * DEADLINE_EXCEEDED ("Nothing was sent"). 0 always ends there, except
   * for a stop (below).
   *
   * A call that was sent and has no answer LOCAL_DEADLINE_MARGIN_MS after
   * its deadline (a connection that no longer carries anything) is given up
   * locally: it fails with DEADLINE_EXCEEDED and a cancel frame is sent; it
   * may have been carried out all the same.
   *
   * A linuxcnc.sendCommand that only stops something (see
   * LinuxCNCWebSocketClient) is never withdrawn or cancelled over its
   * deadline, since sending a stop late is safe and dropping it is not. Its
   * start always carries the whole timeoutMs. If it still waits in the client
   * at its deadline, the call fails with DEADLINE_EXCEEDED then and the stop
   * is still sent once the connection lets it through; if it was sent, the
   * call is given up as above but no cancel frame is sent. The bridge does
   * not apply timeout_ms to a stop, so a timeoutMs of 0 sends it too: the
   * caller gets the answer if it comes within LOCAL_DEADLINE_MARGIN_MS, else
   * DEADLINE_EXCEEDED (at once, "still sent", if the start still waits).
   */
  timeoutMs?: number;
  /**
   * Cancels the call. The call then fails with CANCELLED at once. A call
   * cancelled while its start frame still waits in the client (before the
   * connection is open, or in the outgoing queue) is never sent; one already
   * sent may have been carried out all the same, since the server hands a
   * LinuxCNCService.SendCommand on as soon as it arrives, and other calls
   * when it has room for them.
   *
   * A stop (a SendCommand that only stops something) is the exception: it
   * is still sent, also when the signal had already fired when the call was
   * made, and no cancel frame is sent for it; the call fails with CANCELLED
   * all the same. An abort that fires inside the WebSocket's send() of the
   * start is heard like any other. A call the client could not start (the
   * connection is over, too large, a timeoutMs of 0 for a call that is not a
   * stop) fails with its own reason, also if the signal fires before that
   * failure arrives.
   */
  signal?: AbortSignalLike;
  /**
   * Streams only: how many received messages may wait to be read, a whole
   * number of at least 1. One more cancels the call and fails the stream
   * with RESOURCE_EXHAUSTED. Defaults to the client's
   * maxBufferedStreamMessages. Ignored by unary calls.
   */
  maxBufferedMessages?: number;
}

type Builtin = Date | Function | Uint8Array | string | number | boolean | undefined;

/** A request given as an object literal: every field is optional, as in `Message.fromPartial`. */
export type DeepPartial<T> = T extends Builtin
  ? T
  : T extends Array<infer U>
    ? Array<DeepPartial<U>>
    : T extends ReadonlyArray<infer U>
      ? ReadonlyArray<DeepPartial<U>>
      : T extends {}
        ? { [K in keyof T]?: DeepPartial<T[K]> }
        : Partial<T>;

/** What the client needs of a generated message. */
interface MessageCodec<T> {
  encode(message: T, writer?: BinaryWriter): BinaryWriter;
  decode(input: BinaryReader | Uint8Array, length?: number): T;
  fromPartial(object: any): T;
}

/** How a running call hears about the frames of its call_id. */
interface CallListener {
  onHeaders(): void;
  onMessage(messageBytes: Uint8Array): void;
  /** Called exactly once: on the server's `end` frame, or when the connection goes away. */
  onEnd(error: Error | undefined): void;
}

/** The client's side of a call that has been started. */
interface CallHandle {
  /**
   * Gives up on the call, at most once, and only while it has not ended:
   * sends a cancel frame, or takes a start that still waits out of the
   * queue. For a stop it only stops listening (see startCall).
   */
  cancel(): void;
  /** A stop the client has taken to send: cancel() never takes it back. */
  readonly isStop: boolean;
}

/** The handle of a call that was never started (it has failed, or will fail, on its own). */
const NOT_STARTED_HANDLE: CallHandle = { cancel: () => {}, isStop: false };

function cancelledError(): WebSocketRpcError {
  return new WebSocketRpcError(GrpcStatusCode.CANCELLED, 'The call was cancelled by the client');
}

/** What the caller of a stop hears when it aborts or cancels: the stop is still sent. */
function stopCancelledError(): WebSocketRpcError {
  return new WebSocketRpcError(
    GrpcStatusCode.CANCELLED,
    'The call was cancelled; a stop is not taken back: it is still sent (or was sent), ' +
      'and its answer will not be reported'
  );
}

/** The error of a stop that cannot be sent: the connection is over. */
function stopNotSentError(connectionError: WebSocketRpcError): WebSocketRpcError {
  return new WebSocketRpcError(
    connectionError.code,
    `${connectionError.details}. This stop was not sent`,
    connectionError.reason
  );
}

function overtakenByAStopError(): WebSocketRpcError {
  return new WebSocketRpcError(
    GrpcStatusCode.ABORTED,
    'A stop made after this command went ahead of it in the client, so this command was not sent'
  );
}

/** Listens to a call whose caller has given up on it: the caller reports the outcome itself. */
const IGNORING_LISTENER: CallListener = {
  onHeaders: () => {},
  onMessage: () => {},
  onEnd: () => {},
};

/** A frame waiting in the client's outgoing queue. */
interface OutgoingFrame {
  callId: number;
  frameBytes: Uint8Array;
  /** A start frame; a cancel frame otherwise. */
  isStart: boolean;
  /**
   * The start of a stop. Nothing withdraws it: only sendQueuedFrames (and
   * closeOpenSocket, for close() and an unreadable frame) send it, and only
   * shutDown drops it, when nothing can be sent.
   */
  isStop: boolean;
  /**
   * The start of a LinuxCNCService.SendCommand that is not a stop: a stop
   * that goes ahead of it takes it out of the queue (see startCall).
   */
  isCommandAStopWouldOvertake: boolean;
  /**
   * A start whose call has a deadline and is not a stop: when the deadline
   * passes (on the client's clock, see now()) and what the frame is made of,
   * so that it can be sent with the time that is left (see sendQueuedFrames).
   */
  timedStart?: { deadline: number; method: string; request: Uint8Array; timeoutMs: number };
}

/** A monotonic clock in milliseconds. */
function now(): number {
  return globalThis.performance?.now?.() ?? Date.now();
}

function deadlinePassedBeforeSendingError(timeoutMs: number): WebSocketRpcError {
  return new WebSocketRpcError(
    GrpcStatusCode.DEADLINE_EXCEEDED,
    `The timeout (${timeoutMs} ms) passed while the request waited in the client to be sent. Nothing was sent`
  );
}

/** Returns an error for a timeoutMs that CallStart.timeout_ms cannot carry, or undefined. */
function invalidTimeoutError(timeoutMs: number | undefined): Error | undefined {
  if (timeoutMs === undefined) {
    return undefined;
  }
  if (!Number.isInteger(timeoutMs) || timeoutMs < 0 || timeoutMs > MAX_TIMEOUT_MS) {
    return new RangeError(
      `timeoutMs must be a whole number from 0 to ${MAX_TIMEOUT_MS}, got ${timeoutMs}`
    );
  }
  return undefined;
}

/** Returns an error for a buffer bound that is not a whole number of at least 1, or undefined. */
function invalidBufferBoundError(optionName: string, maxBufferedMessages: number | undefined): Error | undefined {
  if (maxBufferedMessages === undefined) {
    return undefined;
  }
  if (!Number.isSafeInteger(maxBufferedMessages) || maxBufferedMessages < 1) {
    return new RangeError(`${optionName} must be a whole number of at least 1, got ${maxBufferedMessages}`);
  }
  return undefined;
}

/** Calls onAbort when the signal fires; returns the function that stops listening. */
function listenForAbort(signal: AbortSignalLike | undefined, onAbort: () => void): () => void {
  if (signal === undefined) {
    return () => {};
  }
  signal.addEventListener('abort', onAbort);
  return () => signal.removeEventListener('abort', onAbort);
}

/** The bytes of a binary WebSocket message, or undefined for a text message or anything else. */
function binaryMessageBytes(data: unknown): Uint8Array | undefined {
  if (data instanceof ArrayBuffer || Object.prototype.toString.call(data) === '[object ArrayBuffer]') {
    return new Uint8Array(data as ArrayBuffer);
  }
  if (ArrayBuffer.isView(data)) {
    return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
  }
  return undefined;
}

/** A ServerFrame's CallEnd. */
interface ReceivedCallEnd {
  statusCode: number;
  statusMessage: string;
  reason: string;
}

/** What a ServerFrame says, with its `kind` oneof as protobuf parsers read it. */
type ReceivedServerFrame =
  | { callId: number; kind: 'headers' }
  | { callId: number; kind: 'message'; messageBytes: Uint8Array }
  | { callId: number; kind: 'end'; end: ReceivedCallEnd }
  | { callId: number; kind: undefined };

/** The fields of ServerFrame and CallEnd (proto/websocket.proto). */
const SERVER_FRAME_CALL_ID_FIELD = 1;
const SERVER_FRAME_KIND_FIELDS: Record<number, 'headers' | 'message' | 'end'> = {
  2: 'headers',
  3: 'message',
  4: 'end',
};
const CALL_END_STATUS_CODE_FIELD = 1;
const CALL_END_STATUS_MESSAGE_FIELD = 2;
const CALL_END_REASON_FIELD = 3;

const strictUtf8Decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });

/** Parses one occurrence of an embedded CallEnd, giving only the fields it holds. */
function parseCallEndOccurrence(occurrenceBytes: Uint8Array): Partial<ReceivedCallEnd> {
  const reader = new StrictWireReader(occurrenceBytes);
  const fieldsFound: Partial<ReceivedCallEnd> = {};
  while (!reader.atEnd) {
    const { fieldNumber, wireType } = reader.tag();
    if (fieldNumber === CALL_END_STATUS_CODE_FIELD && wireType === WIRE_TYPE_VARINT) {
      fieldsFound.statusCode = reader.varint().low32 | 0;
    } else if (fieldNumber === CALL_END_STATUS_MESSAGE_FIELD && wireType === WIRE_TYPE_LENGTH_DELIMITED) {
      fieldsFound.statusMessage = strictUtf8Decoder.decode(reader.lengthDelimited());
    } else if (fieldNumber === CALL_END_REASON_FIELD && wireType === WIRE_TYPE_LENGTH_DELIMITED) {
      fieldsFound.reason = strictUtf8Decoder.decode(reader.lengthDelimited());
    } else {
      reader.skipField(fieldNumber, wireType);
    }
  }
  return fieldsFound;
}

/** Checks one occurrence of an embedded CallHeaders, which has no fields. */
function parseCallHeadersOccurrence(occurrenceBytes: Uint8Array): void {
  const reader = new StrictWireReader(occurrenceBytes);
  while (!reader.atEnd) {
    const { fieldNumber, wireType } = reader.tag();
    reader.skipField(fieldNumber, wireType);
  }
}

/**
 * Decodes a ServerFrame the way protobuf parsers do (Python's included), not
 * the way the generated ServerFrame.decode does: of the `kind` oneof, the
 * member that comes last on the wire is the one set, and several occurrences
 * of the same message member merge (each field takes its last value). The
 * generated decoder keeps every member it sees and replaces an embedded
 * message instead of merging it. Each embedded occurrence is parsed on its
 * own, so an invalid one is refused even where joining it to another would
 * read as valid. Unknown fields are skipped; anything protobuf parsers refuse
 * throws (see StrictWireReader). The stock bridge sends one member per frame.
 */
function decodeServerFrame(frameBytes: Uint8Array): ReceivedServerFrame {
  const reader = new StrictWireReader(frameBytes);
  let callId = 0;
  let kind: 'headers' | 'message' | 'end' | undefined;
  let messageBytes: Uint8Array = new Uint8Array(0);
  let mergedEnd: ReceivedCallEnd = { statusCode: 0, statusMessage: '', reason: '' };
  while (!reader.atEnd) {
    const { fieldNumber, wireType } = reader.tag();
    if (fieldNumber === SERVER_FRAME_CALL_ID_FIELD && wireType === WIRE_TYPE_VARINT) {
      callId = reader.varint().low32;
      continue;
    }
    const kindOfField = SERVER_FRAME_KIND_FIELDS[fieldNumber];
    if (kindOfField === undefined || wireType !== WIRE_TYPE_LENGTH_DELIMITED) {
      reader.skipField(fieldNumber, wireType);
      continue;
    }
    const fieldBytes = reader.lengthDelimited();
    if (kindOfField !== kind) {
      // Another member of the oneof: it replaces the one before.
      kind = kindOfField;
      mergedEnd = { statusCode: 0, statusMessage: '', reason: '' };
    }
    if (kindOfField === 'message') {
      messageBytes = fieldBytes;
    } else if (kindOfField === 'end') {
      mergedEnd = { ...mergedEnd, ...parseCallEndOccurrence(fieldBytes) };
    } else {
      parseCallHeadersOccurrence(fieldBytes);
    }
  }
  switch (kind) {
    case 'headers':
      return { callId, kind };
    case 'message':
      return { callId, kind, messageBytes };
    case 'end':
      return { callId, kind, end: mergedEnd };
    default:
      return { callId, kind: undefined };
  }
}

/** String(value), or a fixed text for a value that cannot be turned into one. */
function describeThrownValue(thrownValue: unknown): string {
  try {
    return String(thrownValue);
  } catch {
    return 'a value that cannot be shown as text';
  }
}

/**
 * A server-streaming call. Iterate it with `for await`; leaving the loop
 * early (break, return, an exception) cancels the call (a stop made with
 * callStream is still sent; only its answer is no longer read). If the call fails,
 * the iteration throws a WebSocketRpcError after the messages that came
 * before the failure.
 *
 * The call starts when the method is called, not when iteration starts.
 * Messages that arrive before they are read are kept in memory, up to a
 * bound (CallOptions.maxBufferedMessages, by default
 * DEFAULT_MAX_BUFFERED_STREAM_MESSAGES). A message beyond the bound cancels
 * the call on the server, and the stream then fails with RESOURCE_EXHAUSTED
 * after the messages already kept; nothing is dropped without that error.
 * A stream can be iterated once.
 *
 * `next()` may be called again before an earlier call has settled; the
 * reads are answered in order. When the stream ends, every waiting read
 * settles: on an error the first one rejects with it and the others resolve
 * `done`, as with an async generator.
 */
export class ServerStream<T> implements AsyncIterable<T> {
  /**
   * Resolves when the server has accepted the call (its headers frame or
   * its first message), or when the call ends without error before either.
   * Rejects with the call's error if it fails first. For StreamErrors it
   * means the subscription is live.
   */
  readonly accepted: Promise<void>;

  /** Messages not read yet. Never non-empty while a read is waiting. */
  private readonly bufferedMessages: T[] = [];
  private readonly maxBufferedMessages: number;
  private finished = false;
  private pendingError: Error | undefined;
  /** Reads waiting for a message, oldest first. */
  private readonly waitingReaders: Array<{
    resolve: (result: IteratorResult<T>) => void;
    reject: (error: Error) => void;
  }> = [];
  private iterationStarted = false;
  private callHandle: CallHandle | undefined;
  private stopListeningForAbort: () => void = () => {};
  private acceptedSettled = false;
  private resolveAccepted: () => void = () => {};
  private rejectAccepted: (error: Error) => void = () => {};

  /** @internal Use the client's stream methods. */
  constructor(
    startCall: (listener: CallListener) => CallHandle,
    private readonly decodeMessage: (messageBytes: Uint8Array) => T,
    options: CallOptions,
    defaultMaxBufferedMessages: number = DEFAULT_MAX_BUFFERED_STREAM_MESSAGES,
    callIsAStop = false
  ) {
    this.accepted = new Promise<void>((resolve, reject) => {
      this.resolveAccepted = resolve;
      this.rejectAccepted = reject;
    });
    // Nobody has to look at `accepted`; its rejection must not count as unhandled.
    this.accepted.catch(() => {});
    this.maxBufferedMessages = options.maxBufferedMessages ?? defaultMaxBufferedMessages;

    const optionError =
      invalidTimeoutError(options.timeoutMs) ??
      invalidBufferBoundError('maxBufferedMessages', options.maxBufferedMessages);
    if (optionError !== undefined) {
      this.finish(optionError);
      return;
    }
    const alreadyAborted = options.signal?.aborted === true;
    if (alreadyAborted && !callIsAStop) {
      this.finish(cancelledError());
      return;
    }
    this.callHandle = startCall({
      onHeaders: () => this.settleAccepted(undefined),
      onMessage: (messageBytes) => this.receiveMessage(messageBytes),
      onEnd: (error) => this.finish(error),
    });
    if (this.finished || this.callHandle === NOT_STARTED_HANDLE) {
      // Ended inside startCall (a send() threw), or never started: its
      // reason arrives by microtask, "This stop was not sent" included, and
      // no abort may replace it.
      return;
    }
    // Looked at again after startCall, not only before: the signal may have
    // fired before the call (a stop is sent whatever its caller does) or
    // inside a synchronous send() of the start. Either way the call is
    // cancelled like any aborted call: a cancel frame for a call that is
    // not a stop, CANCELLED with "still sent" for a stop.
    if (options.signal?.aborted === true) {
      this.cancel();
      return;
    }
    this.stopListeningForAbort = listenForAbort(options.signal, () => this.cancel());
  }

  /**
   * Cancels the call. A reader waiting for the next message gets CANCELLED.
   * A stop is not taken back: it is still sent, only its answer is not reported.
   * A call that could not be started is not changed: it fails with its own
   * reason ("This stop was not sent" for a stop).
   */
  cancel(): void {
    if (this.finished || this.callHandle === NOT_STARTED_HANDLE) {
      // A call that was never started fails on its own, in a microtask,
      // with the reason it was not started.
      return;
    }
    this.callHandle?.cancel();
    this.bufferedMessages.length = 0;
    this.finish(this.callHandle?.isStop ? stopCancelledError() : cancelledError());
  }

  [Symbol.asyncIterator](): AsyncIterator<T> {
    if (this.iterationStarted) {
      throw new Error('A ServerStream can be iterated only once');
    }
    this.iterationStarted = true;
    return {
      next: () => this.next(),
      return: async () => {
        this.stopReading();
        return { done: true, value: undefined };
      },
    };
  }

  private next(): Promise<IteratorResult<T>> {
    if (this.bufferedMessages.length > 0) {
      return Promise.resolve({ done: false, value: this.bufferedMessages.shift() as T });
    }
    if (this.finished) {
      const errorToReport = this.pendingError;
      this.pendingError = undefined;
      return errorToReport === undefined
        ? Promise.resolve({ done: true, value: undefined })
        : Promise.reject(errorToReport);
    }
    return new Promise((resolve, reject) => {
      this.waitingReaders.push({ resolve, reject });
    });
  }

  /** The consumer left the loop: cancel if still running, drop what is left. */
  private stopReading(): void {
    if (!this.finished) {
      this.callHandle?.cancel();
    }
    this.bufferedMessages.length = 0;
    this.finish(undefined);
    this.pendingError = undefined;
  }

  private receiveMessage(messageBytes: Uint8Array): void {
    if (this.finished) {
      return;
    }
    if (this.waitingReaders.length === 0 && this.bufferedMessages.length >= this.maxBufferedMessages) {
      // Not this.cancel(): that empties the buffer, and its messages are still to be read.
      this.callHandle?.cancel();
      this.finish(
        new WebSocketRpcError(
          GrpcStatusCode.RESOURCE_EXHAUSTED,
          `The stream's consumer fell behind: ${this.maxBufferedMessages} messages were waiting ` +
            'to be read when another arrived, so ' +
            (this.callHandle?.isStop ? 'its answer is no longer read (a stop is still sent)' : 'the call was cancelled')
        )
      );
      return;
    }
    let decodedMessage: T;
    try {
      decodedMessage = this.decodeMessage(messageBytes);
    } catch (decodeError) {
      this.callHandle?.cancel();
      this.finish(
        new WebSocketRpcError(
          GrpcStatusCode.INTERNAL,
          `Could not decode a response message: ${describeThrownValue(decodeError)}`
        )
      );
      return;
    }
    this.settleAccepted(undefined);
    const reader = this.waitingReaders.shift();
    if (reader !== undefined) {
      reader.resolve({ done: false, value: decodedMessage });
    } else {
      this.bufferedMessages.push(decodedMessage);
    }
  }

  private finish(error: Error | undefined): void {
    if (this.finished) {
      return;
    }
    this.finished = true;
    this.stopListeningForAbort();
    this.settleAccepted(error);
    const readersToSettle = this.waitingReaders.splice(0);
    if (readersToSettle.length === 0) {
      // Kept for the next read, never a rejected promise nobody holds.
      this.pendingError = error;
      return;
    }
    // The error goes to the first waiting read only; the later ones see the end.
    readersToSettle.forEach((reader, readerIndex) => {
      if (error !== undefined && readerIndex === 0) {
        reader.reject(error);
      } else {
        reader.resolve({ done: true, value: undefined });
      }
    });
  }

  private settleAccepted(error: Error | undefined): void {
    if (this.acceptedSettled) {
      return;
    }
    this.acceptedSettled = true;
    if (error === undefined) {
      this.resolveAccepted();
    } else {
      this.rejectAccepted(error);
    }
  }
}

/** The LinuxCNCService RPCs. */
export interface LinuxCNCServiceWebSocketMethods {
  getStatus(request?: DeepPartial<GetStatusRequest>, options?: CallOptions): Promise<LinuxCNCStatus>;
  sendCommand(request?: DeepPartial<LinuxCNCCommand>, options?: CallOptions): Promise<CommandResponse>;
  waitComplete(request?: DeepPartial<WaitCompleteRequest>, options?: CallOptions): Promise<CommandResponse>;
  streamStatus(request?: DeepPartial<StreamStatusRequest>, options?: CallOptions): ServerStream<LinuxCNCStatus>;
  streamErrors(request?: DeepPartial<StreamErrorsRequest>, options?: CallOptions): ServerStream<ErrorMessage>;
  uploadFile(request?: DeepPartial<UploadFileRequest>, options?: CallOptions): Promise<UploadFileResponse>;
  listFiles(request?: DeepPartial<ListFilesRequest>, options?: CallOptions): Promise<ListFilesResponse>;
  deleteFile(request?: DeepPartial<DeleteFileRequest>, options?: CallOptions): Promise<DeleteFileResponse>;
  readFile(request?: DeepPartial<ReadFileRequest>, options?: CallOptions): Promise<ReadFileResponse>;
  resolveFile(request?: DeepPartial<ResolveFileRequest>, options?: CallOptions): Promise<ResolveFileResponse>;
  getMachineConfig(request?: DeepPartial<GetMachineConfigRequest>, options?: CallOptions): Promise<MachineConfig>;
  getServerInfo(request?: DeepPartial<GetServerInfoRequest>, options?: CallOptions): Promise<ServerInfo>;
}

/** The HalService RPCs. */
export interface HalServiceWebSocketMethods {
  getSystemStatus(request?: DeepPartial<GetSystemStatusRequest>, options?: CallOptions): Promise<HalSystemStatus>;
  sendCommand(request?: DeepPartial<HalCommand>, options?: CallOptions): Promise<HalCommandResponse>;
  getValue(request?: DeepPartial<GetValueCommand>, options?: CallOptions): Promise<GetValueResponse>;
  queryPins(request?: DeepPartial<QueryPinsCommand>, options?: CallOptions): Promise<QueryPinsResponse>;
  querySignals(request?: DeepPartial<QuerySignalsCommand>, options?: CallOptions): Promise<QuerySignalsResponse>;
  queryParams(request?: DeepPartial<QueryParamsCommand>, options?: CallOptions): Promise<QueryParamsResponse>;
  queryComponents(
    request?: DeepPartial<QueryComponentsCommand>,
    options?: CallOptions
  ): Promise<QueryComponentsResponse>;
  streamStatus(request?: DeepPartial<HalStreamStatusRequest>, options?: CallOptions): ServerStream<HalSystemStatus>;
  watchValues(request?: DeepPartial<WatchRequest>, options?: CallOptions): ServerStream<ValueChangeBatch>;
}

/**
 * One WebSocket connection to the bridge, carrying any number of calls at
 * once. The connection opens when the client is constructed; calls made
 * before it is open are sent once it is, unless they are cancelled or their
 * deadline passes first (then they are never sent; see CallOptions.timeoutMs).
 *
 * Outgoing frames wait in the client's own queue before the connection is
 * open, and while the socket has OUTGOING_BUFFER_THRESHOLD_BYTES or more
 * waiting to be sent (after a large UploadFile, for example). Cancel frames
 * and the starts of linuxcnc.sendCommand calls that only stop something
 * (E-stop, machine off, jog stop, spindle off, program abort or pause: the
 * server's list) go ahead of the other waiting frames; each kind keeps its
 * own order. A stop that goes ahead of a waiting linuxcnc.sendCommand that
 * is not a stop takes that command out of the queue and fails it with
 * ABORTED, unsent, as the server refuses what a stop overtakes there;
 * nothing else is taken out. A frame already handed to the socket cannot be
 * overtaken, so a stop can still wait behind one large frame on a slow link
 * (use a second client for stops while uploading large files).
 *
 * The client does not reconnect. When the connection closes, for any
 * reason, every running call fails with UNAVAILABLE, and so does every call
 * made afterwards; construct a new client to connect again.
 *
 * However the connection ends (the client closes it, it drops, the server
 * shuts down or closes it for a protocol violation or for not reading), the
 * bridge cancels its streams but still carries out the unary calls whose
 * `start` it had received, a SendCommand for example; their answers are
 * lost. So a unary call that failed with UNAVAILABLE may have run. Closing
 * never stops a jog or a running program.
 *
 * A call keeps its call_id until the server's `end` for it arrives, also
 * after the caller cancelled it or stopped reading it: the bridge closes the
 * connection (code 1008) on a `start` whose call_id is still in use.
 */
export class LinuxCNCWebSocketClient {
  /** LinuxCNCService RPCs. */
  readonly linuxcnc: LinuxCNCServiceWebSocketMethods;
  /** HalService RPCs. */
  readonly hal: HalServiceWebSocketMethods;

  private readonly socket: WebSocketLike;
  private readonly activeCalls = new Map<number, CallListener>();
  /**
   * The outgoing queue: frames not yet handed to the socket, because it is
   * still connecting or has OUTGOING_BUFFER_THRESHOLD_BYTES or more waiting.
   * Cancels and the starts of stops, oldest first; they go first.
   */
  private readonly priorityOutgoingFrames: OutgoingFrame[] = [];
  /** Every other waiting frame, oldest first. */
  private readonly otherOutgoingFrames: OutgoingFrame[] = [];
  /** Whether sendQueuedFrames is running (further up the stack, when a send() calls back into the client). */
  private sendingQueuedFrames = false;
  /** Set while frames wait for the socket's buffer to drain. */
  private outgoingQueuePollTimer: ReturnType<typeof setTimeout> | undefined;
  private readonly defaultMaxBufferedStreamMessages: number;
  private readonly maxMessageBytes: number;
  /**
   * The deadline timer of each call that has one, by call id, from the
   * call's start until its end, its withdrawal or the local give-up.
   */
  private readonly callDeadlineTimers = new Map<number, ReturnType<typeof setTimeout>>();
  private nextCallId = 1;
  private connectionError: WebSocketRpcError | undefined;
  private readonly openedPromise: Promise<void>;
  private resolveOpened: () => void = () => {};
  private rejectOpened: (error: Error) => void = () => {};

  /**
   * @param url The bridge's address, for example `ws://localhost:8080`.
   */
  constructor(url: string, options: LinuxCNCWebSocketClientOptions = {}) {
    const WebSocketConstructor =
      options.WebSocket ?? (globalThis as { WebSocket?: WebSocketConstructorLike }).WebSocket;
    if (WebSocketConstructor === undefined) {
      throw new Error(
        'There is no global WebSocket in this runtime; pass one as options.WebSocket'
      );
    }
    const bufferBoundError = invalidBufferBoundError(
      'maxBufferedStreamMessages',
      options.maxBufferedStreamMessages
    );
    if (bufferBoundError !== undefined) {
      throw bufferBoundError;
    }
    this.defaultMaxBufferedStreamMessages =
      options.maxBufferedStreamMessages ?? DEFAULT_MAX_BUFFERED_STREAM_MESSAGES;
    const messageLimitError = invalidBufferBoundError('maxMessageBytes', options.maxMessageBytes);
    if (messageLimitError !== undefined) {
      throw messageLimitError;
    }
    this.maxMessageBytes = options.maxMessageBytes ?? DEFAULT_MAX_MESSAGE_BYTES;

    this.openedPromise = new Promise<void>((resolve, reject) => {
      this.resolveOpened = resolve;
      this.rejectOpened = reject;
    });
    this.openedPromise.catch(() => {});

    this.socket = new WebSocketConstructor(url, WEBSOCKET_SUBPROTOCOL);
    // Node's global WebSocket delivers binary messages as Blob unless told otherwise,
    // and a Blob can only be read asynchronously, which could reorder frames.
    this.socket.binaryType = 'arraybuffer';
    this.socket.addEventListener('open', () => this.handleOpen());
    this.socket.addEventListener('message', (event) => this.handleMessage(event.data));
    this.socket.addEventListener('close', (event) =>
      this.handleClose(Number(event?.code ?? 0), String(event?.reason ?? ''))
    );
    // An error is always followed by a close event, which fails the calls.
    this.socket.addEventListener('error', () => {});

    const linuxcncMethod = (methodName: string) => `/${LINUXCNC_SERVICE_NAME}/${methodName}`;
    this.linuxcnc = {
      getStatus: this.unaryMethod(linuxcncMethod('GetStatus'), GetStatusRequest, LinuxCNCStatus),
      sendCommand: this.unaryMethod(linuxcncMethod('SendCommand'), LinuxCNCCommand, CommandResponse),
      waitComplete: this.unaryMethod(linuxcncMethod('WaitComplete'), WaitCompleteRequest, CommandResponse),
      streamStatus: this.streamMethod(linuxcncMethod('StreamStatus'), StreamStatusRequest, LinuxCNCStatus),
      streamErrors: this.streamMethod(linuxcncMethod('StreamErrors'), StreamErrorsRequest, ErrorMessage),
      uploadFile: this.unaryMethod(linuxcncMethod('UploadFile'), UploadFileRequest, UploadFileResponse),
      listFiles: this.unaryMethod(linuxcncMethod('ListFiles'), ListFilesRequest, ListFilesResponse),
      deleteFile: this.unaryMethod(linuxcncMethod('DeleteFile'), DeleteFileRequest, DeleteFileResponse),
      readFile: this.unaryMethod(linuxcncMethod('ReadFile'), ReadFileRequest, ReadFileResponse),
      resolveFile: this.unaryMethod(linuxcncMethod('ResolveFile'), ResolveFileRequest, ResolveFileResponse),
      getMachineConfig: this.unaryMethod(
        linuxcncMethod('GetMachineConfig'),
        GetMachineConfigRequest,
        MachineConfig
      ),
      getServerInfo: this.unaryMethod(linuxcncMethod('GetServerInfo'), GetServerInfoRequest, ServerInfo),
    };

    const halMethod = (methodName: string) => `/${HAL_SERVICE_NAME}/${methodName}`;
    this.hal = {
      getSystemStatus: this.unaryMethod(halMethod('GetSystemStatus'), GetSystemStatusRequest, HalSystemStatus),
      sendCommand: this.unaryMethod(halMethod('SendCommand'), HalCommand, HalCommandResponse),
      getValue: this.unaryMethod(halMethod('GetValue'), GetValueCommand, GetValueResponse),
      queryPins: this.unaryMethod(halMethod('QueryPins'), QueryPinsCommand, QueryPinsResponse),
      querySignals: this.unaryMethod(halMethod('QuerySignals'), QuerySignalsCommand, QuerySignalsResponse),
      queryParams: this.unaryMethod(halMethod('QueryParams'), QueryParamsCommand, QueryParamsResponse),
      queryComponents: this.unaryMethod(
        halMethod('QueryComponents'),
        QueryComponentsCommand,
        QueryComponentsResponse
      ),
      streamStatus: this.streamMethod(halMethod('StreamStatus'), HalStreamStatusRequest, HalSystemStatus),
      watchValues: this.streamMethod(halMethod('WatchValues'), WatchRequest, ValueChangeBatch),
    };
  }

  /** Resolves when the connection is open; rejects with UNAVAILABLE if it closes first. */
  opened(): Promise<void> {
    return this.openedPromise;
  }

  /** Whether the connection has closed (or `close()` was called). */
  get isClosed(): boolean {
    return this.connectionError !== undefined;
  }

  /**
   * Closes the connection (code 1000). Running calls fail with UNAVAILABLE
   * at once. On the server, a linuxcnc.sendCommand already sent has been
   * handed on and is normally still carried out, and other unary calls already sent are carried out if the
   * server gets to them within a few seconds.
   *
   * Stops still waiting in the outgoing queue are handed to the socket
   * first, whatever its bufferedAmount, when it is open: the WebSocket sends
   * what it has buffered before its close frame. Before the open nothing can
   * be sent, and those stops fail with "This stop was not sent".
   */
  close(): void {
    this.closeOpenSocket(
      NORMAL_CLOSE_CODE,
      '',
      new WebSocketRpcError(GrpcStatusCode.UNAVAILABLE, 'The client closed the WebSocket connection')
    );
  }

  /**
   * A unary call by full method name with an encoded request, answered with
   * the encoded response. The typed methods are built on this; use it for a
   * method they do not cover, such as `/grpc.health.v1.Health/Check`.
   */
  callUnary(method: string, requestBytes: Uint8Array, options: CallOptions = {}): Promise<Uint8Array> {
    return this.runUnary(method, requestBytes, (responseBytes) => responseBytes, options);
  }

  /** A server-streaming call by full method name, yielding encoded responses. */
  callStream(method: string, requestBytes: Uint8Array, options: CallOptions = {}): ServerStream<Uint8Array> {
    return new ServerStream(
      (listener) => this.startCall(method, requestBytes, options.timeoutMs, listener),
      (responseBytes) => responseBytes,
      options,
      this.defaultMaxBufferedStreamMessages,
      callOnlyStopsThings(method, requestBytes)
    );
  }

  private unaryMethod<Request, Response>(
    method: string,
    requestCodec: MessageCodec<Request>,
    responseCodec: MessageCodec<Response>
  ): (request?: DeepPartial<Request>, options?: CallOptions) => Promise<Response> {
    return (request = {} as DeepPartial<Request>, options = {}) => {
      let requestBytes: Uint8Array;
      try {
        requestBytes = requestCodec.encode(requestCodec.fromPartial(request)).finish();
      } catch (encodeError) {
        return Promise.reject(encodeError);
      }
      return this.runUnary(method, requestBytes, (responseBytes) => responseCodec.decode(responseBytes), options);
    };
  }

  private streamMethod<Request, Response>(
    method: string,
    requestCodec: MessageCodec<Request>,
    responseCodec: MessageCodec<Response>
  ): (request?: DeepPartial<Request>, options?: CallOptions) => ServerStream<Response> {
    return (request = {} as DeepPartial<Request>, options = {}) => {
      let requestBytes: Uint8Array;
      try {
        requestBytes = requestCodec.encode(requestCodec.fromPartial(request)).finish();
      } catch (encodeError) {
        const failure = encodeError instanceof Error ? encodeError : new Error(describeThrownValue(encodeError));
        return new ServerStream<Response>(
          (listener) => {
            queueMicrotask(() => listener.onEnd(failure));
            return NOT_STARTED_HANDLE;
          },
          (responseBytes) => responseCodec.decode(responseBytes),
          options,
          this.defaultMaxBufferedStreamMessages
        );
      }
      return new ServerStream(
        (listener) => this.startCall(method, requestBytes, options.timeoutMs, listener),
        (responseBytes) => responseCodec.decode(responseBytes),
        options,
        this.defaultMaxBufferedStreamMessages,
        callOnlyStopsThings(method, requestBytes)
      );
    };
  }

  private runUnary<Response>(
    method: string,
    requestBytes: Uint8Array,
    decodeResponse: (responseBytes: Uint8Array) => Response,
    options: CallOptions
  ): Promise<Response> {
    const timeoutError = invalidTimeoutError(options.timeoutMs);
    if (timeoutError !== undefined) {
      return Promise.reject(timeoutError);
    }
    // A stop made with a signal that is already aborted is still sent (a
    // component's cleanup may send its jog stop with the signal it has just
    // aborted); the caller hears CANCELLED. Any other call is not started.
    if (options.signal?.aborted === true && !callOnlyStopsThings(method, requestBytes)) {
      return Promise.reject(cancelledError());
    }

    return new Promise<Response>((resolve, reject) => {
      let settled = false;
      let responseBytes: Uint8Array | undefined;
      let responseMessageCount = 0;
      let stopListeningForAbort: () => void = () => {};

      const settle = (settleCall: () => void) => {
        if (settled) {
          return;
        }
        settled = true;
        stopListeningForAbort();
        settleCall();
      };

      const callHandle = this.startCall(method, requestBytes, options.timeoutMs, {
        onHeaders: () => {},
        onMessage: (messageBytes) => {
          responseMessageCount += 1;
          responseBytes = messageBytes;
        },
        onEnd: (error) =>
          settle(() => {
            if (error !== undefined) {
              reject(error);
              return;
            }
            if (responseMessageCount !== 1 || responseBytes === undefined) {
              reject(
                new WebSocketRpcError(
                  GrpcStatusCode.INTERNAL,
                  `A unary call ended with ${responseMessageCount} response messages instead of one`
                )
              );
              return;
            }
            try {
              resolve(decodeResponse(responseBytes));
            } catch (decodeError) {
              reject(
                new WebSocketRpcError(
                  GrpcStatusCode.INTERNAL,
                  `Could not decode a response message: ${describeThrownValue(decodeError)}`
                )
              );
            }
          }),
      });

      if (settled) {
        // The call ended inside startCall (its send threw): nothing to abort.
        return;
      }
      if (callHandle === NOT_STARTED_HANDLE) {
        // Never started (the connection is over, a timeoutMs of 0 for a call
        // that is not a stop, too large): it fails on its own in a microtask
        // with the reason, "This stop was not sent" included. Never aborted.
        return;
      }
      const abortCall = () =>
        settle(() => {
          callHandle.cancel();
          reject(callHandle.isStop ? stopCancelledError() : cancelledError());
        });
      // Looked at again after startCall: the signal may have fired before
      // the call (only a stop gets here then, see above) or inside a
      // synchronous send() of the start, before a listener could hear it.
      if (options.signal?.aborted === true) {
        abortCall();
        return;
      }
      stopListeningForAbort = listenForAbort(options.signal, abortCall);
    });
  }

  /**
   * Queues the start frame of a new call, sends what the queue lets through
   * now, and routes the call's frames to the listener. Once the start frame
   * has been handed to the socket, the call id stays taken until the
   * server's `end` for it arrives or the connection goes away, also when the
   * caller has given up on the call, so a late frame can never be taken for
   * another call's.
   *
   * A start frame larger than maxMessageBytes is not queued: the call fails
   * with RESOURCE_EXHAUSTED and nothing is sent (the bridge would close the
   * whole connection). A timeoutMs of 0 likewise fails at once with
   * DEADLINE_EXCEEDED, unsent (the bridge refuses it unsent anyway), except
   * for a stop, which is sent with timeout_ms 0 as with any other value.
   *
   * The start of a stop goes in the priority lane, and takes every waiting
   * SendCommand start that is not a stop out of the queue: those calls fail
   * with ABORTED and their ids are free again. Otherwise the stop would
   * reach the server before a command made ahead of it, and the server,
   * seeing that command arrive after the stop, would carry it out.
   *
   * With a timeoutMs the call's deadline counts from here (see
   * watchCallDeadline and sendQueuedFrames).
   *
   * The handle's cancel queues a cancel frame (in the priority lane) for a
   * call whose start was handed to the socket. For a call whose start still
   * waits in the queue it sends nothing: the start is taken out and the call
   * id is free again, so the server never hears of the call. Either way the
   * listener is not called; the caller reports the cancellation itself.
   *
   * A stop is the exception: nothing its caller does after the call decides
   * whether it is sent. Its handle's cancel only stops listening (and clears
   * the deadline timer): no cancel frame is ever sent for it, its start is
   * never taken out of the queue, and its id stays taken until the server's
   * end or the end of the connection. It is not sent only when the
   * connection ends first (its call then fails with "This stop was not
   * sent"); a timeoutMs of 0 does not keep it back.
   */
  private startCall(
    method: string,
    requestBytes: Uint8Array,
    timeoutMs: number | undefined,
    listener: CallListener
  ): CallHandle {
    const calledAt = now();
    const isStop = callOnlyStopsThings(method, requestBytes);
    const existingConnectionError = this.connectionError;
    if (existingConnectionError !== undefined) {
      const callError = isStop ? stopNotSentError(existingConnectionError) : existingConnectionError;
      // Asynchronously, as for every other outcome of a call.
      queueMicrotask(() => listener.onEnd(callError));
      return NOT_STARTED_HANDLE;
    }
    if (timeoutMs === 0 && !isStop) {
      // A stop with a timeoutMs of 0 is still sent (the bridge forwards a
      // stop whatever its timeout_ms); its caller is treated like one whose
      // deadline has passed (see watchCallDeadline).
      queueMicrotask(() => listener.onEnd(deadlinePassedBeforeSendingError(0)));
      return NOT_STARTED_HANDLE;
    }

    const callId = this.allocateCallId();
    // The frame as it would be sent first; a later one carries a smaller
    // timeout_ms, so it is never larger.
    const startFrameBytes = ClientFrame.encode({
      callId,
      start: { method, request: requestBytes, timeoutMs },
    }).finish();
    if (startFrameBytes.length > this.maxMessageBytes) {
      const tooLargeError = new WebSocketRpcError(
        GrpcStatusCode.RESOURCE_EXHAUSTED,
        `The request makes a WebSocket message of ${startFrameBytes.length} bytes; ` +
          `the limit is ${this.maxMessageBytes}. Nothing was sent`
      );
      queueMicrotask(() => listener.onEnd(tooLargeError));
      return NOT_STARTED_HANDLE;
    }

    this.activeCalls.set(callId, listener);
    if (isStop) {
      this.withdrawCommandsOvertakenByAStop();
    }
    const startFrame: OutgoingFrame = {
      callId,
      frameBytes: startFrameBytes,
      isStart: true,
      isStop,
      isCommandAStopWouldOvertake: method === SEND_COMMAND_METHOD && !isStop,
      // A stop is sent with the whole timeoutMs, never with what is left of
      // it, and never withdrawn at its deadline: sending a stop late is safe,
      // dropping it is not. The bridge does not apply timeout_ms to a stop
      // (it forwards it whatever the value, with no gRPC deadline, and its
      // end is the server's answer), so the value is only carried along: no
      // re-encoding for the time that is left. The client's own deadline
      // (watchCallDeadline) is what ends the call for its caller.
      timedStart:
        timeoutMs === undefined || isStop
          ? undefined
          : { deadline: calledAt + timeoutMs, method, request: requestBytes, timeoutMs },
    };
    (isStop ? this.priorityOutgoingFrames : this.otherOutgoingFrames).push(startFrame);
    if (timeoutMs !== undefined) {
      this.watchCallDeadline(callId, listener, calledAt + timeoutMs, timeoutMs, isStop);
    }
    this.sendQueuedFrames();
    if (this.connectionError !== undefined) {
      // A send() threw, for this start or one queued before it. This call
      // failed with the rest before control returns to the caller, so a
      // cancel right after cannot replace its outcome. Both callers
      // (runUnary, ServerStream) cope with onEnd during startCall.
      return NOT_STARTED_HANDLE;
    }

    let cancelHandled = false;
    return {
      isStop,
      cancel: () => {
        if (cancelHandled || this.activeCalls.get(callId) !== listener) {
          return;
        }
        cancelHandled = true;
        this.stopWatchingCallDeadline(callId);
        if (isStop) {
          // Sent (or still to be sent) whatever the caller does: no cancel
          // frame, no withdrawal, the id taken until the server's end. The
          // caller reports CANCELLED itself.
          this.activeCalls.set(callId, IGNORING_LISTENER);
          return;
        }
        if (this.withdrawQueuedStart(callId)) {
          // Never sent: nothing for the server to cancel, and no frame for this id can come.
          this.activeCalls.delete(callId);
          return;
        }
        // The id stays taken until the server's end. The caller reports the
        // cancellation itself, so nothing that follows (the end, or a send()
        // that throws and ends the connection) may reach its listener.
        this.activeCalls.set(callId, IGNORING_LISTENER);
        this.queueCancelFrame(callId);
      },
    };
  }

  private queueCancelFrame(callId: number): void {
    this.priorityOutgoingFrames.push({
      callId,
      frameBytes: ClientFrame.encode({ callId, cancel: {} }).finish(),
      isStart: false,
      isStop: false,
      isCommandAStopWouldOvertake: false,
    });
    this.sendQueuedFrames();
  }

  /**
   * Starts the deadline timer of a call (deadline on the now() clock). At the
   * deadline, a start that still waits in the queue is taken out and the
   * call fails with DEADLINE_EXCEEDED, nothing sent; a stop's start stays
   * queued and is still sent, but the call fails all the same. A call that
   * was sent gets LOCAL_DEADLINE_MARGIN_MS more for the server's answer;
   * then it fails with DEADLINE_EXCEEDED, keeps its id until its end, and is
   * cancelled (a stop is not: nothing withdraws a stop).
   *
   * The timer is only a backstop for a start that waits: sendQueuedFrames
   * checks the deadline itself before it sends one, since a page in the
   * background may run its timers late.
   */
  private watchCallDeadline(
    callId: number,
    listener: CallListener,
    deadline: number,
    timeoutMs: number,
    isStop: boolean
  ): void {
    const callIsStillThis = () => this.activeCalls.get(callId) === listener;
    const giveUpAt = deadline + LOCAL_DEADLINE_MARGIN_MS;

    const atTheDeadline = () => {
      if (!callIsStillThis()) {
        return;
      }
      const startStillWaits = this.queuedStartIndex(callId) !== undefined;
      if (startStillWaits && !isStop) {
        this.withdrawQueuedStart(callId);
        this.failStartAtItsDeadline(callId, timeoutMs);
        return;
      }
      if (startStillWaits) {
        // A stop: sent once the connection lets it through, its end ignored.
        this.activeCalls.set(callId, IGNORING_LISTENER);
        listener.onEnd(
          new WebSocketRpcError(
            GrpcStatusCode.DEADLINE_EXCEEDED,
            `The timeout (${timeoutMs} ms) passed while the stop waited in the client to be sent; ` +
              'it is still sent, but its answer will not be reported'
          )
        );
        return;
      }
      this.armCallDeadlineTimer(callId, giveUpAt, atTheLocalGiveUp);
    };

    const atTheLocalGiveUp = () => {
      if (!callIsStillThis()) {
        return;
      }
      this.activeCalls.set(callId, IGNORING_LISTENER);
      if (!isStop) {
        this.queueCancelFrame(callId);
      }
      listener.onEnd(
        new WebSocketRpcError(
          GrpcStatusCode.DEADLINE_EXCEEDED,
          `No answer from the server within the timeout (${timeoutMs} ms) and ` +
            `${LOCAL_DEADLINE_MARGIN_MS} ms more; the call was given up` +
            (isStop ? '' : ' and cancelled') +
            ', and may have been carried out'
        )
      );
    };

    this.armCallDeadlineTimer(callId, deadline, atTheDeadline);
  }

  /** Runs onDue at `dueAt` (now() clock), in steps if that is beyond what setTimeout can wait. */
  private armCallDeadlineTimer(callId: number, dueAt: number, onDue: () => void): void {
    const delay = Math.max(0, dueAt - now());
    this.callDeadlineTimers.set(
      callId,
      setTimeout(() => {
        this.callDeadlineTimers.delete(callId);
        if (now() < dueAt) {
          this.armCallDeadlineTimer(callId, dueAt, onDue);
        } else {
          onDue();
        }
      }, Math.min(delay, MAX_TIMER_DELAY_MS))
    );
  }

  private stopWatchingCallDeadline(callId: number): void {
    const timer = this.callDeadlineTimers.get(callId);
    if (timer !== undefined) {
      clearTimeout(timer);
      this.callDeadlineTimers.delete(callId);
    }
  }

  /** Where a call's start frame waits in the outgoing queue, or undefined if it is not there (it was sent). */
  private queuedStartIndex(callId: number): { lane: OutgoingFrame[]; frameIndex: number } | undefined {
    for (const lane of [this.priorityOutgoingFrames, this.otherOutgoingFrames]) {
      const frameIndex = lane.findIndex((queuedFrame) => queuedFrame.isStart && queuedFrame.callId === callId);
      if (frameIndex >= 0) {
        return { lane, frameIndex };
      }
    }
    return undefined;
  }

  /**
   * Takes a call's start frame out of the outgoing queue; false if it is not
   * there (it was sent), and false for a stop's start, which is never withdrawn.
   */
  private withdrawQueuedStart(callId: number): boolean {
    const queuedStart = this.queuedStartIndex(callId);
    if (queuedStart === undefined || queuedStart.lane[queuedStart.frameIndex].isStop) {
      return false;
    }
    queuedStart.lane.splice(queuedStart.frameIndex, 1);
    return true;
  }

  /**
   * Takes every waiting SendCommand start that is not a stop out of the
   * queue, for a stop about to go ahead of them, and fails those calls with
   * ABORTED. They were never sent, so their ids are free again.
   */
  private withdrawCommandsOvertakenByAStop(): void {
    const overtakenCallIds: number[] = [];
    for (let frameIndex = this.otherOutgoingFrames.length - 1; frameIndex >= 0; frameIndex--) {
      const queuedFrame = this.otherOutgoingFrames[frameIndex];
      if (queuedFrame.isCommandAStopWouldOvertake) {
        this.otherOutgoingFrames.splice(frameIndex, 1);
        overtakenCallIds.unshift(queuedFrame.callId);
      }
    }
    for (const overtakenCallId of overtakenCallIds) {
      const listener = this.activeCalls.get(overtakenCallId);
      this.activeCalls.delete(overtakenCallId);
      this.stopWatchingCallDeadline(overtakenCallId);
      listener?.onEnd(overtakenByAStopError());
    }
  }

  /**
   * Hands queued frames to the socket, priority lane first, while it is
   * open and its bufferedAmount is below OUTGOING_BUFFER_THRESHOLD_BYTES
   * (checked before each frame, so a frame larger than that still goes once
   * the buffer is low). Each frame is taken out of the live queue just
   * before its send(), so a send() that calls back into the client (a
   * cancel, a new call) finds the queue as it is; a call back in while this
   * runs only queues, and this loop sends in turn.
   *
   * A start whose deadline has passed is not sent: its call fails with
   * DEADLINE_EXCEEDED and its id is free again. Any other start with a
   * deadline is sent with the time that is left, rounded up to whole
   * milliseconds (so at least 1), since the server counts timeout_ms from
   * the frame's arrival. A stop's start carries its whole timeoutMs (see
   * startCall).
   *
   * Before the open nothing is sent (handleOpen calls this). On a closing
   * socket nothing is sent either; the close event fails the calls and
   * empties the queue.
   */
  private sendQueuedFrames(): void {
    if (this.sendingQueuedFrames) {
      return;
    }
    this.sendingQueuedFrames = true;
    try {
      for (;;) {
        if (this.connectionError !== undefined || this.socket.readyState !== SOCKET_OPEN) {
          return;
        }
        const lane = this.priorityOutgoingFrames.length > 0 ? this.priorityOutgoingFrames : this.otherOutgoingFrames;
        if (lane.length === 0) {
          this.stopOutgoingQueuePoll();
          return;
        }
        if (!this.socketBufferHasRoom()) {
          this.startOutgoingQueuePoll();
          return;
        }
        const nextFrame = lane.shift() as OutgoingFrame;
        let frameBytes = nextFrame.frameBytes;
        const timedStart = nextFrame.timedStart;
        if (timedStart !== undefined) {
          const timeLeftMs = timedStart.deadline - now();
          if (timeLeftMs <= 0) {
            this.failStartAtItsDeadline(nextFrame.callId, timedStart.timeoutMs);
            continue;
          }
          const timeoutToSendMs = Math.min(Math.ceil(timeLeftMs), timedStart.timeoutMs);
          if (timeoutToSendMs !== timedStart.timeoutMs) {
            frameBytes = ClientFrame.encode({
              callId: nextFrame.callId,
              start: { method: timedStart.method, request: timedStart.request, timeoutMs: timeoutToSendMs },
            }).finish();
          }
        }
        const sendFailure = this.sendFrame(frameBytes);
        if (sendFailure !== undefined) {
          // Nothing after it is sent; opened() and every call fail with it.
          this.failSend(sendFailure);
          return;
        }
      }
    } finally {
      this.sendingQueuedFrames = false;
    }
  }

  /**
   * Hands every stop start still in the queue to the open socket, whatever
   * its bufferedAmount (closeOpenSocket calls it before it closes). A call back in
   * from a send() only queues, as in sendQueuedFrames.
   */
  private sendQueuedStopStarts(): void {
    const wasSendingQueuedFrames = this.sendingQueuedFrames;
    this.sendingQueuedFrames = true;
    try {
      for (;;) {
        if (this.connectionError !== undefined) {
          return;
        }
        const frameIndex = this.priorityOutgoingFrames.findIndex((queuedFrame) => queuedFrame.isStop);
        if (frameIndex < 0) {
          return;
        }
        const [stopStart] = this.priorityOutgoingFrames.splice(frameIndex, 1);
        const sendFailure = this.sendFrame(stopStart.frameBytes);
        if (sendFailure !== undefined) {
          this.failSend(sendFailure);
          return;
        }
      }
    } finally {
      this.sendingQueuedFrames = wasSendingQueuedFrames;
    }
  }

  /** A start taken from the queue after its deadline: the call fails, unsent, and its id is free. */
  private failStartAtItsDeadline(callId: number, timeoutMs: number): void {
    const listener = this.activeCalls.get(callId);
    this.activeCalls.delete(callId);
    this.stopWatchingCallDeadline(callId);
    listener?.onEnd(deadlinePassedBeforeSendingError(timeoutMs));
  }

  /** Whether the socket's own buffer is below the threshold; always, for a socket without bufferedAmount. */
  private socketBufferHasRoom(): boolean {
    const bufferedAmount = this.socket.bufferedAmount;
    return !(typeof bufferedAmount === 'number' && bufferedAmount >= OUTGOING_BUFFER_THRESHOLD_BYTES);
  }

  private startOutgoingQueuePoll(): void {
    if (this.outgoingQueuePollTimer !== undefined) {
      return;
    }
    this.outgoingQueuePollTimer = setTimeout(() => {
      this.outgoingQueuePollTimer = undefined;
      this.sendQueuedFrames();
    }, OUTGOING_QUEUE_POLL_INTERVAL_MS);
  }

  private stopOutgoingQueuePoll(): void {
    if (this.outgoingQueuePollTimer !== undefined) {
      clearTimeout(this.outgoingQueuePollTimer);
      this.outgoingQueuePollTimer = undefined;
    }
  }

  /** The next uint32 not used by a call in flight. */
  private allocateCallId(): number {
    for (;;) {
      const candidateCallId = this.nextCallId;
      this.nextCallId = candidateCallId >= 0xffffffff ? 1 : candidateCallId + 1;
      if (!this.activeCalls.has(candidateCallId)) {
        return candidateCallId;
      }
    }
  }

  /**
   * Hands a frame to the open socket (only sendQueuedFrames calls it).
   *
   * Returns the UNAVAILABLE error to end the connection with if the socket's
   * send() threw, otherwise undefined. The caller passes it to failSend.
   */
  private sendFrame(frameBytes: Uint8Array): WebSocketRpcError | undefined {
    try {
      this.socket.send(frameBytes);
      return undefined;
    } catch (sendError) {
      return new WebSocketRpcError(
        GrpcStatusCode.UNAVAILABLE,
        `Sending on the WebSocket connection failed: ${describeThrownValue(sendError)}`
      );
    }
  }

  /** Ends the connection after a send() that threw: closes the socket and fails every call. */
  private failSend(error: WebSocketRpcError): void {
    this.shutDown(SEND_FAILED_CLOSE_CODE, 'send failed', error);
  }

  private handleOpen(): void {
    if (this.connectionError !== undefined) {
      return;
    }
    // The frames queued while connecting, each taken out of the live queue
    // just before its send (see sendQueuedFrames). If a send() throws,
    // opened() and every call fail with it instead.
    this.sendQueuedFrames();
    if (this.connectionError === undefined) {
      this.resolveOpened();
    }
  }

  private handleMessage(data: unknown): void {
    if (this.connectionError !== undefined) {
      return;
    }
    const frameBytes = binaryMessageBytes(data);
    if (frameBytes === undefined) {
      this.failProtocol('The server sent a frame that is not binary');
      return;
    }
    let serverFrame: ReceivedServerFrame;
    try {
      serverFrame = decodeServerFrame(frameBytes);
    } catch (decodeError) {
      this.failProtocol(`The server sent a frame that could not be decoded: ${describeThrownValue(decodeError)}`);
      return;
    }

    const listener = this.activeCalls.get(serverFrame.callId);
    if (listener === undefined) {
      return;
    }
    if (serverFrame.kind === 'end') {
      this.activeCalls.delete(serverFrame.callId);
      this.stopWatchingCallDeadline(serverFrame.callId);
      const statusCode = serverFrame.end.statusCode;
      listener.onEnd(
        statusCode === GrpcStatusCode.OK
          ? undefined
          : new WebSocketRpcError(statusCode, serverFrame.end.statusMessage, serverFrame.end.reason)
      );
    } else if (serverFrame.kind === 'message') {
      listener.onMessage(serverFrame.messageBytes);
    } else if (serverFrame.kind === 'headers') {
      listener.onHeaders();
    }
  }

  private handleClose(closeCode: number, closeReason: string): void {
    const reasonText = closeReason === '' ? '' : `: ${closeReason}`;
    this.shutDown(
      undefined,
      '',
      new WebSocketRpcError(
        GrpcStatusCode.UNAVAILABLE,
        `The WebSocket connection closed (code ${closeCode}${reasonText})`
      )
    );
  }

  /**
   * Closes the connection after a frame from the server that cannot be read.
   * The socket is still open and the bridge reads independently of what it
   * sent, so the queued stops are handed over first (see closeOpenSocket).
   */
  private failProtocol(problem: string): void {
    this.closeOpenSocket(
      PROTOCOL_ERROR_CLOSE_CODE,
      'protocol error',
      new WebSocketRpcError(GrpcStatusCode.UNAVAILABLE, problem)
    );
  }

  /**
   * The one way this client closes a socket that is still open: the stops
   * still in the outgoing queue are handed to send() first, whatever its
   * bufferedAmount (the WebSocket sends what it has buffered before its
   * close frame), then shutDown. A stop handed over here is no longer
   * queued, so it fails with the error and without "This stop was not
   * sent": it went out and its answer is unknown. close() and failProtocol
   * use it; failSend (a send() has just thrown) and handleClose (the socket
   * is closed) cannot, and call shutDown directly. Any new teardown that
   * closes an open socket for another reason than a failed send goes
   * through here.
   */
  private closeOpenSocket(closeCode: number, closeReason: string, error: WebSocketRpcError): void {
    if (this.connectionError === undefined && this.socket.readyState === SOCKET_OPEN) {
      // A send() that throws here ends the connection through failSend, and
      // the shutDown below does nothing.
      this.sendQueuedStopStarts();
    }
    this.shutDown(closeCode, closeReason, error);
  }

  /** Fails every call with the error and, given a close code, closes the socket. */
  private shutDown(closeCode: number | undefined, closeReason: string, error: WebSocketRpcError): void {
    if (this.connectionError !== undefined) {
      return;
    }
    this.connectionError = error;
    // What still waits is never sent; its calls fail below with the rest, a
    // stop's with "This stop was not sent".
    const unsentStopCallIds = new Set(
      this.priorityOutgoingFrames.filter((queuedFrame) => queuedFrame.isStop).map((queuedFrame) => queuedFrame.callId)
    );
    this.priorityOutgoingFrames.length = 0;
    this.otherOutgoingFrames.length = 0;
    this.stopOutgoingQueuePoll();
    for (const timer of this.callDeadlineTimers.values()) {
      clearTimeout(timer);
    }
    this.callDeadlineTimers.clear();
    if (closeCode !== undefined) {
      try {
        this.socket.close(closeCode, closeReason);
      } catch {
        // Already closing; nothing more to do.
      }
    }
    this.rejectOpened(error);
    const callsToFail = [...this.activeCalls.entries()];
    this.activeCalls.clear();
    const stopError = stopNotSentError(error);
    for (const [callId, listener] of callsToFail) {
      listener.onEnd(unsentStopCallIds.has(callId) ? stopError : error);
    }
  }
}
