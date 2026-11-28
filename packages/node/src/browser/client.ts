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
 * const client = new LinuxCNCWebSocketClient('ws://localhost:50052');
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

// WebSocket.readyState values.
const SOCKET_CONNECTING = 0;
const SOCKET_OPEN = 1;

/** A failed call: the gRPC status code and details the server (or the client) gave. */
export class WebSocketRpcError extends Error {
  /** gRPC status code, see GrpcStatusCode. */
  readonly code: number;
  /** The status details. */
  readonly details: string;
  /**
   * The server's `linuxcnc-grpc-reason` trailing metadata, as the bridge
   * passed it on in `CallEnd.reason`: `'not-connected'` or `'linuxcnc-gone'`
   * on an UNAVAILABLE from the server, `''` when the server set none. A
   * closed connection, a local abort or cancel, and a refusal by the bridge
   * never set it.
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
}

export interface CallOptions {
  /**
   * Deadline in milliseconds, sent as CallStart.timeout_ms; the server ends
   * the call with DEADLINE_EXCEEDED when it passes. A whole number from 0 to
   * 4294967295; 0 ends the call at once with DEADLINE_EXCEEDED. Unset means
   * no deadline. Only the server enforces it; the
   * client keeps no timer of its own.
   */
  timeoutMs?: number;
  /**
   * Cancels the call. The call then fails with CANCELLED at once. A call
   * cancelled before the connection is open is never sent; one already sent
   * may have been carried out all the same, since the server hands a
   * LinuxCNCService.SendCommand on as soon as it arrives, and other calls
   * when it has room for them.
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
  /** Sends a cancel frame, at most once, and only while the call has not ended. */
  cancel(): void;
}

function cancelledError(): WebSocketRpcError {
  return new WebSocketRpcError(GrpcStatusCode.CANCELLED, 'The call was cancelled by the client');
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

const WIRE_TYPE_VARINT = 0;
const WIRE_TYPE_FIXED64 = 1;
const WIRE_TYPE_LENGTH_DELIMITED = 2;
const WIRE_TYPE_START_GROUP = 3;
const WIRE_TYPE_END_GROUP = 4;
const WIRE_TYPE_FIXED32 = 5;
const MAX_VARINT_BYTES = 10;
const MAX_LENGTH = 0x7fffffff;
const MAX_GROUP_DEPTH = 100;

/**
 * A strict reader of the protobuf wire format, for the frames the server
 * sends. It throws on what protobuf parsers refuse: a truncated or overlong
 * varint, a tag above 32 bits, field number 0, wire type 6 or 7, an end-group
 * tag outside its group or with another field number, a length beyond the
 * data or above 2^31-1, and (in parseCallEndOccurrence) invalid UTF-8.
 */
class StrictWireReader {
  private position = 0;

  constructor(private readonly bytes: Uint8Array) {}

  get atEnd(): boolean {
    return this.position >= this.bytes.length;
  }

  /** The low 32 bits of a varint, and whether any bit above them was set. */
  varint(): { low32: number; fitsIn32Bits: boolean } {
    let low32 = 0;
    let fitsIn32Bits = true;
    for (let byteIndex = 0; byteIndex < MAX_VARINT_BYTES; byteIndex++) {
      if (this.position >= this.bytes.length) {
        throw new Error('truncated varint');
      }
      const byte = this.bytes[this.position++];
      const payload = byte & 0x7f;
      if (byteIndex < 4) {
        low32 |= payload << (7 * byteIndex);
      } else if (byteIndex === 4) {
        low32 |= (payload & 0x0f) << 28;
        fitsIn32Bits = fitsIn32Bits && payload <= 0x0f;
      } else if (payload !== 0) {
        fitsIn32Bits = false;
      }
      if ((byte & 0x80) === 0) {
        return { low32: low32 >>> 0, fitsIn32Bits };
      }
    }
    throw new Error('varint longer than 10 bytes');
  }

  tag(): { fieldNumber: number; wireType: number } {
    const { low32, fitsIn32Bits } = this.varint();
    const fieldNumber = low32 >>> 3;
    const wireType = low32 & 7;
    if (!fitsIn32Bits || fieldNumber === 0 || wireType > WIRE_TYPE_FIXED32) {
      throw new Error(`invalid tag ${fitsIn32Bits ? low32 : '(above 32 bits)'}`);
    }
    return { fieldNumber, wireType };
  }

  lengthDelimited(): Uint8Array {
    const { low32: length, fitsIn32Bits } = this.varint();
    if (!fitsIn32Bits || length > MAX_LENGTH || length > this.bytes.length - this.position) {
      throw new Error('length beyond the end of the data');
    }
    const fieldBytes = this.bytes.subarray(this.position, this.position + length);
    this.position += length;
    return fieldBytes;
  }

  /** Skips a field whose tag was just read. An end-group tag is never valid here. */
  skipField(fieldNumber: number, wireType: number, groupDepth = 0): void {
    switch (wireType) {
      case WIRE_TYPE_VARINT:
        this.varint();
        return;
      case WIRE_TYPE_FIXED64:
        this.skipBytes(8);
        return;
      case WIRE_TYPE_FIXED32:
        this.skipBytes(4);
        return;
      case WIRE_TYPE_LENGTH_DELIMITED:
        this.lengthDelimited();
        return;
      case WIRE_TYPE_START_GROUP:
        if (groupDepth >= MAX_GROUP_DEPTH) {
          throw new Error('groups nested too deeply');
        }
        for (;;) {
          const innerTag = this.tag();
          if (innerTag.wireType === WIRE_TYPE_END_GROUP) {
            if (innerTag.fieldNumber !== fieldNumber) {
              throw new Error(
                `end-group tag of field ${innerTag.fieldNumber} closes the group of field ${fieldNumber}`
              );
            }
            return;
          }
          this.skipField(innerTag.fieldNumber, innerTag.wireType, groupDepth + 1);
        }
      default:
        throw new Error(`end-group tag of field ${fieldNumber} outside a group`);
    }
  }

  private skipBytes(count: number): void {
    if (count > this.bytes.length - this.position) {
      throw new Error('truncated fixed-size field');
    }
    this.position += count;
  }
}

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
 * early (break, return, an exception) cancels the call. If the call fails,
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
    defaultMaxBufferedMessages: number = DEFAULT_MAX_BUFFERED_STREAM_MESSAGES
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
    if (options.signal?.aborted) {
      this.finish(cancelledError());
      return;
    }
    this.stopListeningForAbort = listenForAbort(options.signal, () => this.cancel());
    this.callHandle = startCall({
      onHeaders: () => this.settleAccepted(undefined),
      onMessage: (messageBytes) => this.receiveMessage(messageBytes),
      onEnd: (error) => this.finish(error),
    });
  }

  /** Cancels the call. A reader waiting for the next message gets CANCELLED. */
  cancel(): void {
    if (this.finished) {
      return;
    }
    this.callHandle?.cancel();
    this.bufferedMessages.length = 0;
    this.finish(cancelledError());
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
            'to be read when another arrived, so the call was cancelled'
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
 * before it is open are sent once it is, unless they are cancelled first
 * (then they are never sent).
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
   * Start frames of calls made while the socket is connecting, by call id,
   * in the order the calls were made. A call cancelled before the socket
   * opens is taken out, so it is never sent.
   */
  private readonly startFramesWaitingForOpen = new Map<number, Uint8Array>();
  private readonly defaultMaxBufferedStreamMessages: number;
  private nextCallId = 1;
  private connectionError: WebSocketRpcError | undefined;
  private readonly openedPromise: Promise<void>;
  private resolveOpened: () => void = () => {};
  private rejectOpened: (error: Error) => void = () => {};

  /**
   * @param url The bridge's address, for example `ws://localhost:50052`.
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
   */
  close(): void {
    this.shutDown(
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
      this.defaultMaxBufferedStreamMessages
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
            return { cancel: () => {} };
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
        this.defaultMaxBufferedStreamMessages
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
    if (options.signal?.aborted) {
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
                  `Could not decode the response message: ${describeThrownValue(decodeError)}`
                )
              );
            }
          }),
      });

      if (settled) {
        // The call ended inside startCall (its send threw): nothing to abort.
        return;
      }
      stopListeningForAbort = listenForAbort(options.signal, () =>
        settle(() => {
          callHandle.cancel();
          reject(cancelledError());
        })
      );
    });
  }

  /**
   * Sends the start frame of a new call (or holds it until the socket is
   * open) and routes the call's frames to the listener. Once the start frame
   * has been written, the call id stays taken until the server's `end` for
   * it arrives or the connection goes away, also when the caller has given
   * up on the call, so a late frame can never be taken for another call's.
   *
   * The handle's cancel sends a cancel frame for a call whose start was
   * written. For a call whose start is still held it sends nothing: the
   * start is dropped and the call id is free again, so the server never
   * hears of the call. Either way the listener is not called; the caller
   * reports the cancellation itself.
   */
  private startCall(
    method: string,
    requestBytes: Uint8Array,
    timeoutMs: number | undefined,
    listener: CallListener
  ): CallHandle {
    const existingConnectionError = this.connectionError;
    if (existingConnectionError !== undefined) {
      // Asynchronously, as for every other outcome of a call.
      queueMicrotask(() => listener.onEnd(existingConnectionError));
      return { cancel: () => {} };
    }

    const callId = this.allocateCallId();
    this.activeCalls.set(callId, listener);
    const startFrameBytes = ClientFrame.encode({
      callId,
      start: { method, request: requestBytes, timeoutMs },
    }).finish();
    if (this.socket.readyState === SOCKET_CONNECTING) {
      this.startFramesWaitingForOpen.set(callId, startFrameBytes);
    } else {
      const sendFailure = this.sendFrame(startFrameBytes);
      if (sendFailure !== undefined) {
        // This call fails with the rest, before control returns to the
        // caller, so a cancel right after cannot replace its outcome. Both
        // callers (runUnary, ServerStream) cope with onEnd during startCall.
        this.failSend(sendFailure);
        return { cancel: () => {} };
      }
    }

    let cancelHandled = false;
    return {
      cancel: () => {
        if (cancelHandled || this.activeCalls.get(callId) !== listener) {
          return;
        }
        cancelHandled = true;
        if (this.startFramesWaitingForOpen.delete(callId)) {
          // Never sent: nothing for the server to cancel, and no frame for this id can come.
          this.activeCalls.delete(callId);
          return;
        }
        const sendFailure = this.sendFrame(ClientFrame.encode({ callId, cancel: {} }).finish());
        if (sendFailure !== undefined) {
          // The caller reports the cancellation itself; the listener is not
          // called. The connection is ending, so the id rule holds.
          this.activeCalls.delete(callId);
          this.failSend(sendFailure);
        }
      },
    };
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
   * Writes a frame on an open socket. Only start frames are ever held for
   * the open (see startCall), so a frame here is dropped unless the socket
   * is open: closing or closed, the close event fails the call; connecting,
   * the frame is a cancel or start of a call that startCall handles itself.
   *
   * Returns the UNAVAILABLE error to end the connection with if the socket's
   * send() threw, otherwise undefined. The caller passes it to failSend.
   */
  private sendFrame(frameBytes: Uint8Array): WebSocketRpcError | undefined {
    if (this.socket.readyState !== SOCKET_OPEN) {
      return undefined;
    }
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
    const heldStartFrames = [...this.startFramesWaitingForOpen.values()];
    this.startFramesWaitingForOpen.clear();
    for (const startFrameBytes of heldStartFrames) {
      const sendFailure = this.sendFrame(startFrameBytes);
      if (sendFailure !== undefined) {
        // Nothing after it is sent; opened() and every call fail with it.
        this.failSend(sendFailure);
        return;
      }
    }
    this.resolveOpened();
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

  private failProtocol(problem: string): void {
    this.shutDown(PROTOCOL_ERROR_CLOSE_CODE, 'protocol error', new WebSocketRpcError(GrpcStatusCode.UNAVAILABLE, problem));
  }

  /** Fails every call with the error and, given a close code, closes the socket. */
  private shutDown(closeCode: number | undefined, closeReason: string, error: WebSocketRpcError): void {
    if (this.connectionError !== undefined) {
      return;
    }
    this.connectionError = error;
    this.startFramesWaitingForOpen.clear();
    if (closeCode !== undefined) {
      try {
        this.socket.close(closeCode, closeReason);
      } catch {
        // Already closing; nothing more to do.
      }
    }
    this.rejectOpened(error);
    const callsToFail = [...this.activeCalls.values()];
    this.activeCalls.clear();
    for (const listener of callsToFail) {
      listener.onEnd(error);
    }
  }
}
