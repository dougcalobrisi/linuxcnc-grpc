/**
 * Browser entry point of linuxcnc-grpc (`linuxcnc-grpc/browser`).
 *
 * The client of the server's WebSocket bridge and the LinuxCNC and HAL
 * messages, without the gRPC service code. Nothing here imports
 * @grpc/grpc-js or Node built-ins, so it can be bundled for a web page.
 *
 * @example
 * ```typescript
 * import { LinuxCNCWebSocketClient } from 'linuxcnc-grpc/browser';
 *
 * const client = new LinuxCNCWebSocketClient('ws://localhost:50052');
 * const status = await client.linuxcnc.getStatus();
 * ```
 */

export * from './client';
export * from './linuxcnc';
export * from './hal';
