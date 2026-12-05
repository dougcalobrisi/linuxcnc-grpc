---
title: "API reference"
weight: 40
movedAnchors:
  linuxcncservice: "api-reference/linuxcnc-service/"
  getstatus: "api-reference/linuxcnc-service/#getstatus"
  sendcommand: "api-reference/linuxcnc-service/#sendcommand"
  what-linuxcncs-serial-tells-you: "guides/commands/#what-linuxcncs-serial-tells-you"
  stops: "guides/stops/"
  values-the-server-rejects: "api-reference/linuxcnc-service/#values-the-server-rejects"
  spindle-commands: "api-reference/linuxcnc-service/#spindle-commands"
  modes-and-teleop-what-to-send-first: "guides/commands/#modes-and-teleop-what-to-send-first"
  waitcomplete: "api-reference/linuxcnc-service/#waitcomplete"
  streamstatus: "api-reference/linuxcnc-service/#streamstatus"
  streamerrors: "api-reference/linuxcnc-service/#streamerrors"
  file-management: "api-reference/files/"
  uploadfile: "api-reference/files/#uploadfile"
  listfiles: "api-reference/files/#listfiles"
  deletefile: "api-reference/files/#deletefile"
  readfile: "api-reference/files/#readfile"
  resolvefile: "api-reference/files/#resolvefile"
  getmachineconfig: "api-reference/linuxcnc-service/#getmachineconfig"
  getserverinfo: "api-reference/linuxcnc-service/#getserverinfo"
  telling-servers-and-connections-apart: "guides/identity/"
  halservice: "api-reference/hal-service/"
  getsystemstatus: "api-reference/hal-service/#getsystemstatus"
  sendcommand-hal: "api-reference/hal-service/#sendcommand-hal"
  getvalue: "api-reference/hal-service/#getvalue"
  querypins: "api-reference/hal-service/#querypins"
  querysignals: "api-reference/hal-service/#querysignals"
  queryparams: "api-reference/hal-service/#queryparams"
  querycomponents: "api-reference/hal-service/#querycomponents"
  streamstatus-hal: "api-reference/hal-service/#streamstatus-hal"
  watchvalues: "api-reference/hal-service/#watchvalues"
  enums: "api-reference/types/#enums"
  taskmode: "api-reference/types/#taskmode"
  taskstate: "api-reference/types/#taskstate"
  interpstate: "api-reference/types/#interpstate"
  execstate: "api-reference/types/#execstate"
  rcsstatus: "api-reference/types/#rcsstatus"
  jogtype: "api-reference/types/#jogtype"
  haltype: "api-reference/types/#haltype"
  pindirection: "api-reference/types/#pindirection"
  messages: "api-reference/types/#messages"
  position: "api-reference/types/#position"
  positionstatus: "api-reference/types/#positionstatus"
  jointstatus: "api-reference/types/#jointstatus"
  spindlestatus: "api-reference/types/#spindlestatus"
  toolentry: "api-reference/types/#toolentry"
  halpininfo: "api-reference/types/#halpininfo"
  halvalue: "api-reference/types/#halvalue"
  64-bit-integers-in-nodejstypescript: "api-reference/types/#64-bit-integers-in-nodejstypescript"
---

The server offers two gRPC services on one port: `LinuxCNCService` for
machine status, commands and files, and `HalService` for read-only HAL
access. It also serves the standard gRPC health service; see
[Health service](../server/lifecycle.md#health-service).

- [LinuxCNCService](linuxcnc-service.md): status, commands, waits, streams,
  the machine configuration and server information.
- [File management](files.md): the LinuxCNCService RPCs that upload, list,
  read, delete and resolve files in the NC files directory.
- [HalService](hal-service.md): HAL queries and streams.
- [Enums and messages](types.md): the shared types, and 64-bit integers in
  Node.js.

## Conventions

Give every call a deadline. For `WaitComplete`, make the client deadline
longer than the `timeout` asked of the server. A deadline that expires does
not withdraw a command already sent; see
[A LinuxCNC task that does not respond](../server/unresponsive-task.md).

Some `UNAVAILABLE` and `FAILED_PRECONDITION` errors carry the trailing
metadata entry `linuxcnc-grpc-reason`: `not-connected`, `linuxcnc-gone`,
`status-unreadable` or `ini-not-read-in-cycle`. An `UNAVAILABLE` without it
comes from a failed LinuxCNC read or from the connection to the server. See
[Errors and reasons](../guides/errors.md).

A command the server refuses is not a gRPC error: `SendCommand` and
`WaitComplete` answer `RCS_ERROR` with the reason in `error_message`.

The Node.js client gives 64-bit integers as JavaScript numbers, and most
timestamps in milliseconds; see
[64-bit integers in Node.js/TypeScript](types.md#64-bit-integers-in-nodejstypescript).

## Proto files

The proto definitions are in the repository's `proto/` directory:

- [`proto/linuxcnc.proto`](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/proto/linuxcnc.proto): LinuxCNCService.
- [`proto/hal.proto`](https://github.com/dougcalobrisi/linuxcnc-grpc/blob/main/proto/hal.proto): HalService.

The package version is the API version; the protos carry no version of their
own.
