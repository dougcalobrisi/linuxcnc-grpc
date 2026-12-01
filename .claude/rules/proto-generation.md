---
paths:
  - "proto/**"
  - "scripts/generate-protos.sh"
  - "packages/node/**"
  - "packages/python/**"
  - "packages/go/**"
  - "packages/rust/**"
---

**Node.js browser files (second ts-proto run)**: the generated `linuxcnc.ts` and `hal.ts`
import `makeGenericClientConstructor` from `@grpc/grpc-js` at runtime, so they cannot be
bundled for a browser. `generate-protos.sh --node` therefore runs ts-proto a second time with
`outputServices=false` on `linuxcnc.proto`, `hal.proto` and `websocket.proto`, into
`packages/node/src/browser/`. Every other option (`esModuleInterop=true`,
`exportCommonSymbols=false`) must stay the same as in the first run, so both sets of codecs
encode and decode alike. `websocket.proto` is generated only in this run.

**Node.js 64-bit integers (post-processing in `generate-protos.sh`)**: ts-proto's
`longToNumber` throws beyond +-2^53, and every int64/uint64 field is a `number` in the
published TypeScript types. The script's last Node step (an inline Python program) rewrites
the generated files:
- **Timestamps are scaled to milliseconds, values are not.** Fields named `timestamp` or
  ending in `Timestamp` (`timestamp`, `modifiedTimestamp`) decode through `timestampToNumber`,
  which divides a value beyond the safe range by 1e6 and passes a smaller one through. That
  is exactly what 1.0 did and clients rely on it (`new Date(status.timestamp)`). Every other
  64-bit field (`HalValue.s64Value`/`u64Value`, `ErrorMessage.sequence`, `sizeBytes`,
  `offset`, `totalSizeBytes`) decodes through `longToNumber`, now a plain `Number(...)`: the
  nearest number, never scaled. 1.0 scaled those too, which made a large HAL value wrong by a
  factor of a million.
- A new int64 time field must be named `timestamp` or `*_timestamp`, or the pattern
  (`TIMESTAMP_FIELD_DECODE`) extended; otherwise it arrives in nanoseconds, inexact.
- Only decoding is patched. Encoding, `fromJSON` and `toJSON` never scaled anything. Encoding
  a number above the int64/uint64 maximum throws (a decoded value near the maximum rounds up
  to 2^63 or 2^64); the HAL service is read-only, so no client has to send one.
- **Do not change the TypeScript type of these fields before 2.0.** Exact 64-bit values need
  `bigint` or `string` (ts-proto's `forceLong`), which changes the type of every int64
  field and breaks every TypeScript user.
- The step is a no-op on an already patched file (it also runs without `--node`) and exits
  with an error on a file it does not recognise.
- It runs on five files: `src/linuxcnc.ts`, `src/hal.ts`, `src/browser/linuxcnc.ts`,
  `src/browser/hal.ts` and `src/browser/websocket.ts`, so both entry points decode alike.
  Every file must have `longToNumber`, as generated or patched, except
  `browser/websocket.ts` (`FILE_WITHOUT_SIXTY_FOUR_BIT_FIELDS`): its frame messages have no
  64-bit field. That file is accepted only if it has no `longToNumber`, no
  `timestampToNumber` and no 64-bit read (`.int64(`, `.uint64(`, `.sint64(`, `.fixed64(`,
  `.sfixed64(`), and defines the `ClientFrame` and `ServerFrame` codecs, so an empty or
  unrelated file under that name fails. A file that already has the patched helpers must
  also decode at least one timestamp field with `timestampToNumber`.
- `packages/node/src/__tests__/int64.test.ts` pins the decoding: values unscaled, timestamps
  in milliseconds.

## Generated Code Locations

All generated code is **committed** so users don't need protoc:

- **Python**: `packages/python/linuxcnc_pb/` (re-exported via `src/linuxcnc_grpc/_generated/` for backwards compatibility)
- **Go**: `packages/go/*.pb.go` (package `pb`; `go.mod` and the `client.go` wrapper, package `linuxcnc`, which re-exports these types, are at the repo root)
- **Rust**: Generated at build time via `build.rs` (proto files in `packages/rust/proto/`)
- **Node.js**: `packages/node/src/linuxcnc.ts`, `packages/node/src/hal.ts` (with the gRPC
  service code), and `packages/node/src/browser/linuxcnc.ts`, `hal.ts`, `websocket.ts` (messages
  only, for `linuxcnc-grpc/browser`). `browser/client.ts`, `browser/index.ts`,
  `browser/stop-commands.ts` and `browser/wire-reader.ts` are written by hand.
  `stop-commands.ts` hard-codes field numbers and wire types (the `command` oneof range,
  the state/jog/spindle/program members, `ProgramCommand`'s table): a proto change that moves
  them fails `tests/test_stop_command_vectors.py`, which reads the constants from the file.
- **Python** also gets `websocket_pb2.py` (no `_grpc` file: `websocket.proto` has no service).
