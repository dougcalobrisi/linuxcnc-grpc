---
title: "LinuxCNC gRPC documentation"
weight: 1
movedAnchors:
  quick-links: "#start-here"
  linuxcncservice: "#services"
  halservice: "#services"
---

linuxcnc-grpc is a server that runs on a LinuxCNC machine and gives other programs access to it
over gRPC: machine status, commands, error messages, G-code files and read-only HAL. Client
packages exist for Python, Go, Node.js/TypeScript and Rust, and any other gRPC language can
generate a client from the proto files. The clients are plain gRPC and are not tied to Linux;
only the server has to run on the LinuxCNC machine, with LinuxCNC 2.9 or newer.

> [!WARNING]
> The server has no authentication and no TLS. Bind it to `127.0.0.1` and connect through an SSH
> tunnel, or use it only on a trusted LAN. See
> [Security considerations](server/_index.md#security-considerations).

## Start here {#start-here}

{{< button href="get-started/server-setup.md" >}}Set up the server{{< /button >}}
{{< button href="get-started/client-quickstart.md" >}}Client quickstart{{< /button >}}

The [tutorial](get-started/tutorial.md) then walks through a client on another computer, up to
sending an MDI command.

## What you can build {#what-you-can-build}

The server is for people who write software that talks to a LinuxCNC machine from another
program or another computer.

- A dashboard for one machine or many: stream the status and tell a restarted server or
  LinuxCNC apart ([StreamStatus](api-reference/linuxcnc-service.md#streamstatus),
  [server and connection ids](guides/identity.md)).
- Notifications when a program ends, pauses or fails: watch the task and interpreter state in
  the status stream ([error messages and the GUI](guides/error-messages.md)).
- A job feed from another system: upload a program, open it, run it and wait
  ([file management](api-reference/files.md), [commands and waits](guides/commands.md)).
- Data logging: watch HAL pins, signals and parameters for changes
  ([HalService](api-reference/hal-service.md)).
- A pendant or a custom panel: jog, send MDI commands and stop
  ([stops](guides/stops.md), [the example programs](guides/examples.md)). Keep the physical
  E-stop in reach, and prefer incremental jogs: a client that loses the network cannot send
  the jog stop.

[Use cases](guides/use-cases.md) says which RPCs each of these uses and what to watch out for,
and the [FAQ](guides/faq.md) has short answers to common questions.

It is not a real-time interface. Status streams are sampled at an interval, 100 ms by default,
and commands go through LinuxCNC's normal command queue. The machine still needs its physical
E-stop.

## How it fits together {#architecture}

```mermaid
flowchart TB
  clients["Client apps<br/>Python, Go, Node.js, Rust"]
  subgraph machine["LinuxCNC machine"]
    server["linuxcnc-grpc server<br/>port 50051"]
    subgraph lcnc["LinuxCNC"]
      task["Task<br/>commands"]
      status["Status<br/>channel"]
      errors["Error<br/>channel"]
    end
    hal["HAL<br/>pins, signals, params"]
  end
  clients -- "gRPC over an SSH tunnel or a trusted LAN" --> server
  server --> task
  server --> status
  server --> errors
  server --> hal
```

The server translates gRPC calls into calls to LinuxCNC's own Python modules. It can run next to
a GUI such as AXIS; read [error messages and the GUI](guides/error-messages.md) first.

## Compared with the alternatives {#compared-with-the-alternatives}

Three alternatives that ship with LinuxCNC 2.9:

| | linuxcnc-grpc | `linuxcnc` Python module | `linuxcncrsh` | `mqtt-publisher` |
|---|---|---|---|---|
| Ships with LinuxCNC | No, installed with pip. | Yes. | Yes. | Yes. |
| Where the client runs | Any computer that reaches the port. | Meant to run on the LinuxCNC machine. | Any computer, over TCP (port 5007 by default). | Any computer that reaches the MQTT broker. |
| Client languages | Python, Go, Node.js and Rust packages, or any gRPC language. | Python. | Any language that opens a socket. | Any language with an MQTT client. |
| Status | Polled, or streamed at an interval. | Polled. | Polled with text `get` requests. | Chosen HAL pins and signals, published every 10 s by default. |
| Commands | Yes. | Yes. | Yes. | No. |
| Error messages | The server fans out the messages it reads to every subscriber ([details](guides/error-messages.md#buffers-and-sequence-numbers)). | Polled by one reader. | Polled. | No. |
| HAL | Read-only. | Through the separate `hal` module. | No. | Publishes the pins and signals you name. |
| G-code files | Upload, list, read and delete. | No, the program opens local files. | No, it opens files already on the machine. | No. |
| Authentication | None, and no TLS. | Not applicable to a local program. | Passwords sent in the clear, and no TLS. | A broker user and password, with no TLS option listed. |

Use the `linuxcnc` module when your program is in Python and runs on the machine. Use
`mqtt-publisher` when all you need is a few HAL values in an MQTT broker. linuxcnc-grpc cannot
change HAL.

## Services {#services}

`LinuxCNCService` covers status, commands and waits, error messages, the machine configuration,
server information and G-code files
([reference](api-reference/linuxcnc-service.md), [files](api-reference/files.md)).
`HalService` reads HAL pins, signals, parameters and components, by query, stream or watch
([reference](api-reference/hal-service.md)).
