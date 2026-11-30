---
title: "WebSocket Bridge"
weight: 35
---

A web browser cannot make gRPC calls, so a web page cannot talk to the
server's gRPC port. The WebSocket bridge is an optional second port on the
same server that carries the same API over a WebSocket: `LinuxCNCService`,
`HalService` and the gRPC health service, with the same request and response
messages. The project includes a TypeScript client for browsers and a Python
client for it.

The bridge is off unless the server is started with `--websocket-port`.

> **Security warning: the bridge has no authentication, and by default any
> web page can use it.**
>
> - Anyone who can reach the WebSocket port can command the machine, as with
>   the gRPC port.
> - By default the bridge accepts every origin. A browser lets any web page
>   open a WebSocket to any host the browser can reach. So any page open in a
>   browser on a machine that can reach the port can command the machine,
>   including a page from the internet.
> - Binding to `127.0.0.1` does not prevent this for a browser running on the
>   LinuxCNC machine itself, since that browser can reach `127.0.0.1`.
> - `--websocket-origin` limits browsers to the origins you list. Set it
>   whenever the bridge is on. Clients that send no `Origin` header
>   (programs outside a browser) are still accepted.
> - Closing the page or losing the connection does not stop a jog or a
>   running program. A command the page sent just before it closed can still
>   be carried out. A UI must send its own stop and must not rely on
>   disconnecting.
>
> See [Security](#security).

## Install

The bridge needs the `websocket` extra, which adds the
[`websockets`](https://websockets.readthedocs.io/) package (15.0 or newer,
below 18):

```bash
pip install "linuxcnc-grpc[websocket]"
# or with uv
uv pip install "linuxcnc-grpc[websocket]"
```

Without it the server does not start when `--websocket-port` is given, and
the message names the extra to install.

On a LinuxCNC machine set up from a checkout, `make install` runs
`uv sync --no-dev`, which installs no extras. Add the extra afterwards:

```bash
make install
uv sync --no-dev --extra websocket
```

The Python client (`linuxcnc_grpc.websocket_client`) needs the same extra.
The browser client is part of the npm package `linuxcnc-grpc`.

## Start the bridge

```bash
linuxcnc-grpc --host 127.0.0.1 --port 50051 \
  --websocket-port 8080 \
  --websocket-origin http://localhost:5173
```

Port 8080 and the origin are examples. The bridge has no default port.

| Option | Default | Description |
|--------|---------|-------------|
| `--websocket-port` | unset (no bridge) | Port for the WebSocket bridge, 0 to 65535. The bridge runs only when this is given. `0` picks a free port, which the server logs |
| `--websocket-host` | the value of `--host` (`0.0.0.0` unless changed) | Address the bridge binds to. Only allowed together with `--websocket-port` |
| `--websocket-origin` | unset (every origin accepted) | One origin a browser page may connect from, such as `http://localhost:5173`. Repeat the option to allow several. Only allowed together with `--websocket-port`. See [Security](#security) |

The server checks these options before it starts anything. It refuses to
start, with exit status 2 and a message naming the option, when:

- `--websocket-port` is not a port number from 0 to 65535;
- `--websocket-host` or `--websocket-origin` is given without
  `--websocket-port`;
- `--websocket-port` is the same as `--port` (the bridge needs a port of its
  own, whatever the two hosts are; both `0` is allowed);
- a `--websocket-origin` can never match what a browser sends (see
  [the origin format](#security)).

`serve()` in Python takes the same options as `websocket_port`,
`websocket_host` and `websocket_origins` and raises `ValueError` for the same
cases, before it starts anything.

How it runs:

- The bridge forwards each call to the server's own gRPC port. When `--host`
  is `0.0.0.0` or `[::]` it connects to `127.0.0.1:<port>`; otherwise to
  `<host>:<port>`, with an IPv6 address in brackets. With
  `--port 0` it forwards to the port the server picked. A call through the
  bridge therefore behaves like a gRPC call: the same status codes and
  messages, the same validation, the same health status.
- Its port is bound before the gRPC server starts. If it cannot be bound
  (in use, for example), the server exits with status 1 before it has
  answered a single call, on either port. A client that connects in the
  moment between the bind and the start waits and is served once the
  bridge accepts.
- When the server stops, the bridge closes first: it ends its WebSocket
  connections with close code 1001, cancels their streams and `WaitComplete`
  calls at once, and waits up to 5 seconds for the other unary calls it had
  already handed on (a command among them). A command that only stops
  something (E-stop, machine off, abort, pause, jog stop, spindle off) is not
  cancelled after those 5 seconds: the bridge waits until the server has
  answered it, at most 12 seconds from when it began closing, which is the
  time the server takes when LinuxCNC's task does not answer (about 5
  seconds for a command being sent ahead of the stop and 5 for the stop
  itself) and a margin. Then the gRPC server stops, with its own grace
  period of 5 seconds.
- **Until the bridge has closed, the rest of the server runs as before the
  stop was asked for.** Health still says `SERVING`, and gRPC clients can
  still make calls, commands included, so a jog start or an MDI line a gRPC
  client sends then is still carried out. How long that lasts:
  - milliseconds when the bridge's connections have nothing in flight, or
    only streams and `WaitComplete` calls;
  - up to 3 seconds while a WebSocket client does not answer the closing
    handshake;
  - up to 5 seconds while a short unary call or a command that is not a
    stop, handed on by the bridge, has no answer yet;
  - up to 12 seconds while a stop sent through the bridge has no answer yet.
    A command a gRPC client sends while that stop waits is not written to
    LinuxCNC before it (stops go first).

  Without the bridge, health turns `NOT_SERVING` and commands that are not
  stops are refused within a fraction of a second of the signal.
- Without `--websocket-origin` the server logs a warning at startup.
- A client has 5 seconds to send its WebSocket handshake. At most 64
  connections are open at once, handshakes under way included. The
  handshake of one more is answered with HTTP 503 ("Too many WebSocket
  connections"); while 8 such refusals are under way, a further connection
  is closed without an answer. This is the one limit of the bridge that can
  keep a stop out: a page that is not connected yet cannot send one while
  64 other connections are open, however idle they are. Connections that
  are already open, and the gRPC port, are not affected. Keep a stop that
  does not depend on the bridge.

## Security

Everything in [Security Considerations](server.md#security-considerations)
applies to the bridge: no authentication and no encryption. A browser adds
two things.

**Any web page can open a WebSocket to the bridge.** Browsers do not apply
the same-origin rules to WebSockets: a page from any site can open a
WebSocket to any host and port the browser can reach, including
`127.0.0.1` and addresses on your LAN. Without an origin list the bridge
accepts them all. So any page open in a browser on a machine that can reach
the port can send commands to the machine. That holds when the bridge is
bound to `127.0.0.1`, for a browser on the LinuxCNC machine itself.

**`--websocket-origin` limits which pages can connect.** A browser sends the
origin of the page in the `Origin` header of the WebSocket handshake, and a
page cannot change it. With one or more `--websocket-origin` options, the
bridge accepts a browser connection only from a listed origin and answers
any other with HTTP 403. Connections that send no `Origin` header are still
accepted: those come from programs outside a browser, such as the Python
client.

Each value is compared with the `Origin` header as an exact string. Write it
the way the browser sends it: `scheme://host` or `scheme://host:port`, in
lower case, with the port only if it is not the scheme's default (80 for
`http`, 443 for `https`), and with no path, no trailing slash and no user
name (`https://cnc-ui.example.lan`, `http://localhost:5173`). The host and
the port must also be written as the browser normalizes them, which is what
`new URL(...).origin` shows in a browser's console:

- no colon without a port (`http://localhost:` is sent as `http://localhost`)
  and no leading zeros in the port (`:03000` is sent as `:3000`);
- a non-ASCII host name in its punycode form (`http://bücher.example` is
  sent as `http://xn--bcher-kva.example`, and a host of full-width digits
  such as `http://１２７.０.０.１` as the IPv4 address `http://127.0.0.1`), and
  no percent-encoding in the host;
- an IPv6 address in its compressed form (`http://[0:0:0:0:0:0:0:1]:3000`
  is sent as `http://[::1]:3000`, `[::ffff:1.2.3.4]` as `[::ffff:102:304]`);
- an IPv4 address as four decimal numbers without leading zeros (`127.1`
  and `0x7f.0.0.1` are sent as `127.0.0.1`, and `192.168.001.020` as
  `192.168.1.16`, because a leading 0 makes a part octal);
- no character a host cannot have (such as `<`, `^`, `|`), and no backslash
  (`http://foo\bar` is read as `http://foo` with a path);
- no default port for `ws` and `wss` either (80 and 443), nor for `ftp` (21).

The server refuses to start with a value that breaks one of these rules and,
where it can, names the form to write instead. It also refuses `null`, which
has no scheme and no host. There are no wildcards, and
`http://panel.example` does not match a page served from
`http://panel.example:3000` or from `https://panel.example`. One option takes
one origin. Repeat the option for more.

The origin check stops other web pages. It does not stop a program on the
network, which can send any `Origin` header or none. For that, the advice
for the gRPC port holds: bind to `127.0.0.1` and reach the machine through an
SSH tunnel, or run only on a trusted LAN.

**Closing the page does not stop the machine.** However a connection ends
(the page is closed, the network drops, the server stops, or the bridge
closes it), the bridge cancels that connection's streams and `WaitComplete`
calls at once. A
`LinuxCNCService.SendCommand` whose `start` it has already received has
been handed on and is normally still carried out (see
[When the connection ends](#when-the-connection-ends) for the exception).
Other unary calls it has received are carried out if the
bridge gets to them within 5 seconds. Calls still running 5 seconds after
the connection ended are cancelled, except a command that only stops
something. So a jog command sent just before the
page closed can still start the jog, also when it was still waiting for its
turn on the server and is written to LinuxCNC seconds after the page had
gone. A command LinuxCNC has been given
carries on. Over a connection that drops, there is no telling which of the last frames arrived. A UI must send
its own stop (a jog stop, an abort, an E-stop) and must not rely on
disconnecting to stop anything. See
[When the connection ends](#when-the-connection-ends).

**A cancel does not undo a command.** The bridge hands a
`LinuxCNCService.SendCommand` to the gRPC server as soon as its `start`
frame arrives, and other calls as soon as it has room for them. A `cancel` that follows stops only what has not
finished yet, so the command may already have been carried out. A command
that must not run must not be sent.

**Keep a stop that does not depend on one connection**, such as the
machine's own E-stop. See [A client that reads slowly](#a-client-that-reads-slowly).

## Frame protocol

`proto/websocket.proto` (package `linuxcnc.websocket`) defines the frames.
The two clients implement it. Read this section if you are writing another
client.

- The client must offer the WebSocket subprotocol `linuxcnc-grpc.v1`. A
  handshake that offers no subprotocol, or another one, is refused with
  HTTP 400.
- Every WebSocket message is one binary frame holding one encoded
  `ClientFrame` (client to server) or `ServerFrame` (server to client).
- Frames are not compressed.

```protobuf
message ClientFrame {
  uint32 call_id = 1;              // chosen by the client
  oneof kind {
    CallStart start = 2;
    CallCancel cancel = 3;
  }
}
message CallStart {
  string method = 1;               // "/linuxcnc.LinuxCNCService/GetStatus"
  bytes request = 2;               // the encoded request message
  optional uint32 timeout_ms = 3;  // deadline, unset means none
}
message CallCancel {}

message ServerFrame {
  uint32 call_id = 1;
  oneof kind {
    CallHeaders headers = 2;
    bytes message = 3;             // one encoded response message
    CallEnd end = 4;
  }
}
message CallHeaders {}
message CallEnd {
  int32 status_code = 1;           // gRPC status code, 0 is OK
  string status_message = 2;
  string reason = 3;               // the server's linuxcnc-grpc-reason, or empty
}
```

A call goes like this:

1. The client sends a `ClientFrame` with a `call_id` and `start`. The
   `call_id` must not belong to another call still running on the
   connection. `method` is the full gRPC method name, and `request` the
   request message encoded as for gRPC.
2. The server sends `ServerFrame`s with the same `call_id`: for a stream
   that the gRPC server accepted, one `headers` first, then zero or more `message`, then exactly one `end`.
   After `end` the `call_id` may be used again.
3. A unary call that succeeds sends one `message`, then `end` with
   `status_code` 0. A call that fails sends `end` with the gRPC status code
   and no `message`. Unary calls never send `headers`.
4. The client may send a `ClientFrame` with the `call_id` and `cancel` at any
   time. The server still sends `end`, normally with `CANCELLED`. The call
   may have been carried out all the same (see
   [Security](#security)). A cancel for a call that has already ended, or for
   an unknown `call_id`, is ignored. So is a cancel for a
   `LinuxCNCService.SendCommand` that only stops something (E-stop, machine
   off, abort, pause, jog stop, spindle off): a stop is not taken back. It is
   still carried out, its `end` is its real answer, and its `call_id` stays
   in use until then. (Cancelled while it waited for one of the server's
   command threads, gRPC would drop it before it reached LinuxCNC.)

**`headers`** is sent for server-streaming calls only, once the gRPC server
has sent the call's response headers. When that happens depends on the RPC:

- `StreamErrors` sends its headers as soon as the subscription is in place,
  before any message. This is how a client knows that no message posted from
  then on will be missed.
- The other streams send their headers together with their first message,
  so `headers` arrives just before it. `WatchValues` sends a message only
  when a value changes, so its `headers` can take as long as the first
  change.
- A stream that fails before the gRPC server sent headers (an invalid
  request, for example) sends only `end`.
- A stream's frames wait while other frames of the connection are still to
  be sent, or while the client is behind with reading (see
  [A client that reads slowly](#a-client-that-reads-slowly)). A stream that
  is cancelled, or whose deadline passes, while its `headers` waits there
  sends only `end`; a `message` waiting there is not sent either.

**`timeout_ms`** counts from when the server receives the frame, including
any time the call [waits for its turn](#limits). The bridge passes on to the
gRPC server only what is left of it when it hands the call on. A call that
passes it ends with `DEADLINE_EXCEEDED`; one whose deadline passes before the
bridge hands it on ends that way without being forwarded ("The deadline
passed before the WebSocket bridge could hand the call on; it was not
carried out"). A `timeout_ms` of 0 ends the call at once with
`DEADLINE_EXCEEDED` ("timeout_ms is 0: the deadline passed when the call
arrived, and it was not carried out"), and the call is not forwarded.

**`timeout_ms` is not applied to a `SendCommand` that only stops
something** (E-stop, machine off, abort, pause, jog stop, spindle off). The
bridge forwards such a stop whatever its `timeout_ms`, 0 included, with no
deadline, and its `end` is the server's answer whenever that comes. A
deadline would let gRPC drop the stop while it waits for one of the
server's `SendCommand` threads, before it reaches LinuxCNC. A client that
does not want to wait that long ends the call for its caller with a timer of
its own, sends no `cancel` (it would be ignored), and keeps the `call_id`
until the stop's `end`. The two clients included here do.

**A `call_id` that is still in use** is a protocol violation. The bridge
closes the connection with close code 1008 ("call_id N belongs to a call
that is still running"). The connection then ends as described below. A
client must keep a `call_id` until it has read that call's `end`, also after
it has sent a `cancel` or given up on the call. The two clients included
here do.

Several calls can run on one connection at once, and frames of different
calls can arrive interleaved. Frames are processed in the order they arrive.
The bridge carries out a limited number of calls at once. Further short
calls wait their turn, a stream or `WaitComplete` over its limit is refused
at once, and `LinuxCNCService.SendCommand` is never held back (see
[Limits](#limits)).

### When the connection ends

One rule applies whoever ends the connection and for whatever reason: the
client closes it or drops, the server shuts down, the client breaks the
frame protocol, or the client stops taking data.

- A `LinuxCNCService.SendCommand` whose `start` the bridge received before
  that point has been handed on to the server. It is normally carried out,
  but that is not certain: the server sends commands one at a time, and a
  command still waiting for its turn 5 seconds later (behind one that
  LinuxCNC is not answering) is cancelled with the other calls and is then
  not sent. See
  [A LinuxCNC task that does not respond](server.md#a-linuxcnc-task-that-does-not-respond).
- **During those 5 seconds a command that is still waiting for its turn is
  still sent** once its turn comes, even though the page that sent it has
  gone: the server sees the bridge's call as still there. A jog start queued
  behind a command LinuxCNC is slow to answer can therefore start the jog up
  to 5 seconds after the page closed. (A gRPC client that goes away while
  its command waits has that command refused unsent instead.) A stop sent
  later, from any client, goes ahead of it.
- A `SendCommand` that only stops something (E-stop, machine off, abort,
  pause, jog stop, spindle off) is never cancelled because its connection
  ended. The bridge leaves it with the server until the server has answered
  it, also when it is still waiting for one of the server's `SendCommand`
  threads after those 5 seconds (cancelled there, it would never reach
  LinuxCNC). Only the server shutting down ends it earlier (its
  `timeout_ms` is not applied, and a `cancel` frame for it is ignored); a
  server that shuts down waits for it first: a stop that has not been
  answered 12 seconds after the bridge began closing is cancelled, and it is
  lost only if its handler on the server had not started (see
  [Start the bridge](#start-the-bridge)).
- Other unary calls received before that point are carried out if the bridge
  gets to them within 5 seconds. Those still waiting for their turn after
  that are dropped and never forwarded.
- Other unary calls that were handed on and are still running 5 seconds
  after the connection ended are cancelled.
- A `cancel` frame received earlier, or the call's own deadline, still stops
  a call (neither stops a stop). The answers are lost.
- Streams and `WaitComplete` calls are cancelled at once. Cancelling a
  `WaitComplete` changes nothing on the machine: the command it waited for
  runs on.
- Nothing received after that point is acted on.

So a stop sent just before a bad frame is still sent to LinuxCNC, and a client whose
connection ended does not know whether its unanswered unary calls were
carried out.

### Close codes

| Code | Reason | When |
|------|--------|------|
| 1001 | `server shutting down` | The server is stopping |
| 1003 | `binary frames only` | The client sent a text frame |
| 1007 | `not a ClientFrame` | A binary frame that does not parse as a `ClientFrame` |
| 1007 | `ClientFrame without start or cancel` | A `ClientFrame` with neither `start` nor `cancel`, which includes an empty frame |
| 1008 | `call_id N belongs to a call that is still running` | A `start` with a `call_id` that is in use |
| 1008 | `message in too many fragments` | A WebSocket message sent in more fragments than 64 plus one per KiB it carries |
| 1009 | | A message larger than the [size limit](#limits) |
| 1011 | `keepalive ping timeout` | The client did not answer a ping within 20 seconds (sent by the `websockets` package) |
| 1011 | `unsupported websockets version` | The server's `websockets` package does not work with the bridge; the server logs an error |
| 1011 | `WebSocket bridge failure` | The bridge failed while reading the connection; the server logs the error. The connection ends as any other does (see [When the connection ends](#when-the-connection-ends)) |

A client that stops reading is disconnected without a closing handshake
(see [A client that reads slowly](#a-client-that-reads-slowly)); a browser
reports that as code 1006.

The browser client closes the connection with code 4000 (`protocol error`)
when it receives a frame it cannot read (after handing the stops it still
has queued to the WebSocket, which sends them before its close frame), and
with code 4001 (`send failed`) when the WebSocket's `send()` throws.

### A worked call

`GetStatus` with a five-second deadline, in protobuf text format. The
`GetStatusRequest` has no fields set, so `request` is empty.

Client to server:

```text
call_id: 1
start {
  method: "/linuxcnc.LinuxCNCService/GetStatus"
  request: ""
  timeout_ms: 5000
}
```

Server to client:

```text
call_id: 1
message: "<an encoded LinuxCNCStatus>"
```

```text
call_id: 1
end {
  status_code: 0
}
```

A `StreamStatus` on the same connection uses another `call_id`. The server
sends `headers`, and then a `message` frame for each status. To stop it the
client sends:

```text
call_id: 2
cancel {}
```

and the server answers:

```text
call_id: 2
end {
  status_code: 1
  status_message: "Locally cancelled by application!"
}
```

Status code 1 is `CANCELLED`. The message is gRPC's own and may differ
between gRPC versions.

## Limits

A page that makes many calls at once gets them answered a few at a time,
with up to 64 calls of one connection waiting for their turn. The bridge
limits what it forwards to the gRPC server, and none of its counts or queues
holds back a `SendCommand` that only stops something (a stop is still
refused for a request over 64 KiB, like any command; its `timeout_ms` is not
applied).
The one limit that can keep a well-formed stop out is the number of connections: a page that cannot connect
cannot send one (see [Start the bridge](#start-the-bridge)). Its calls are calls of the gRPC server like any other
client's, so the server's own limits apply to them as well (see
[Thread Pool](server.md#thread-pool)): the server runs `SendCommand` on
threads of its own, where it keeps two for stops, and it refuses a stream or
`WaitComplete` beyond its own total (26 by default), whoever asks. The
numbers below are for the server's default of 32 worker threads; the bridge
takes its two limits on calls in flight from the number the server was built
with.

| Limit | Value | Over it |
|-------|-------|---------|
| Short calls in flight, over all connections: every call that is not a stream, not `WaitComplete` and not `LinuxCNCService.SendCommand` | 3 | The call waits its turn (see below) |
| Short calls waiting for their turn, per connection | 64 | The new call ends with `RESOURCE_EXHAUSTED` ("Too many calls of this connection are waiting in the WebSocket bridge (the limit is 64)"), answered 50 ms later |
| Bytes of the requests waiting for their turn, per connection | the message size below (11,535,360 bytes); one request may always wait, whatever its size | The new call ends with `RESOURCE_EXHAUSTED` ("The requests of this connection that are waiting in the WebSocket bridge would take more than 11535360 bytes"), answered 50 ms later |
| Streams and `WaitComplete` calls in flight, over all connections | 13 | The new call ends with `RESOURCE_EXHAUSTED` ("Too many streams and WaitComplete calls through the WebSocket bridge (the limit is 13)"), answered 50 ms later |
| Streams and `WaitComplete` calls in flight per connection, counted together | 4 | The new call ends with `RESOURCE_EXHAUSTED` ("Too many streams and WaitComplete calls on this connection (the limit is 4)") |
| `LinuxCNCService.SendCommand` calls per connection that gRPC has not answered yet | 256 | The new `SendCommand` ends with `RESOURCE_EXHAUSTED` ("Too many SendCommand calls on this connection (the limit is 256)"), unless it only stops something (E-stop, machine off, abort, pause, jog stop, spindle off): that is always forwarded |
| Request of a `LinuxCNCService.SendCommand` | 64 KiB | The call ends with `RESOURCE_EXHAUSTED` and is not forwarded |
| Request of `UploadFile` | the message size below | The connection is closed (1009). Both clients refuse such a request themselves (`RESOURCE_EXHAUSTED`, nothing sent), so the connection stays open |
| Request of any other method | 256 KiB | The call ends with `RESOURCE_EXHAUSTED` and is not forwarded |
| Size of one WebSocket message | 11 MiB + 1 KiB (11,535,360 bytes) | The bridge closes the connection with code 1009 |
| Connections at once | 64 | The handshake is answered with HTTP 503 |
| Time to send the handshake | 5 s | The connection is closed |
| Time a client may take no data at all while frames wait for it | 30 s | The connection is dropped |
| Data waiting to be read by one client | about 13 MiB (13,632,512 bytes) | The connection is dropped |

- **Short calls wait their turn.** When 3 short calls are in flight through
  the bridge, a further one waits and is forwarded when one of the 3 ends.
  A connection's waiting calls go in the order they arrived, and the
  connections take turns: each place that frees goes to the next connection
  in line. A new short call does not go ahead of calls that are already
  waiting.
  - While a call waits, its `timeout_ms` counts. A call whose deadline passes
    ends with `DEADLINE_EXCEEDED` ("The deadline passed while the call waited
    in the WebSocket bridge; it was not carried out") and is never forwarded.
  - A `cancel` ends a waiting call with `CANCELLED` ("Cancelled while the
    call waited in the WebSocket bridge"), and it is never forwarded.
  - If the connection ends while a call waits, the call is still handed on
    if its turn comes within 5 seconds of the end, and dropped otherwise (see
    [When the connection ends](#when-the-connection-ends)).
  - A connection may have 64 calls waiting, whose requests take at most the
    size of one WebSocket message together. A call over either limit is
    refused. The first waiting call is never refused for its size, so an
    upload can always wait.
- **`LinuxCNCService.SendCommand` never waits.** It does not count towards
  the short calls or the long-running calls, so none of the bridge's counts
  holds up or refuses a stop, however many other calls there are. On the
  server it runs on the threads kept for `SendCommand`, apart from every
  other call, and the server's limit on commands that are not stops (14 in
  progress by default, over all clients) applies to it: one more is answered
  `RCS_ERROR` with `not_sent` true, and a stop never is. The bridge's own
  limit counts commands gRPC has not answered yet, not answers the
  client has not read, and never refuses a command that only stops
  something. (The HAL service's `SendCommand` is an ordinary short call.)
- **Stops in flight are not bounded.** A connection can have any number of
  stops waiting for the server's answer, and none is cancelled when the
  connection ends. Each holds tens of KiB in the bridge, about as much again
  in the server, and a call on the server until it is answered, which while
  LinuxCNC's task does not answer is about 5 seconds per message written
  ahead of it. A client that sends stops faster than LinuxCNC takes them, or
  a LinuxCNC task that has stopped, therefore makes the memory of both grow;
  the bridge logs a WARNING when their number reaches 1,000, 2,000 and so on
  (a number warned about warns again only after the count has fallen 1,000
  below it: 1,000 once every stop has been answered). Do not send stops
  in a loop: send one and read its answer. They count towards the 256: with
  256 unanswered stops, that connection's other commands are refused until
  one is answered, and further stops still go. A gRPC client can do the same
  on the gRPC port.
- **Each stream and each `WaitComplete` holds one of the gRPC server's
  general worker threads (32 by default) for as long as it runs**, because
  the bridge forwards it as a gRPC call. The server allows 26 of them at
  once, gRPC clients and web pages together, and the bridge forwards at most
  half of that, 13, over all its connections, so that gRPC clients keep a
  share however many pages are open. When gRPC clients hold more than the
  other half, a stream or `WaitComplete` through the bridge can also be
  refused by the server itself, with `RESOURCE_EXHAUSTED` ("The server's
  limit of 26 streams and WaitComplete calls in progress is reached; try
  again when one has ended"). The bridge's short calls are limited to 3
  because a short call can hold its thread as long as a stream (a `ReadFile`
  or `UploadFile` on storage that does not answer does not return). With
  the server's 4 health watchers, the bridge's 13 and 3 leave 12 of the 32
  general threads to gRPC clients. A stream
  or `WaitComplete` that was cancelled or passed its
  deadline keeps its place for 0.3 seconds more, the time the server's
  handler takes to notice and give its thread back. Open only the streams a
  page needs and cancel them when it no longer does. A stream or
  `WaitComplete` that finds no place is refused; it does not wait.
- **Refusals for the limit on streams and `WaitComplete` calls and for the
  two waiting limits are answered 50 ms late**, so a client that answers
  every refusal with a new call does not keep the server busy with
  refusals. The other refusals are answered at
  once. A connection's answers are sent in order, so whatever is to be sent
  after a delayed refusal on that connection, the answer to a stop included,
  waits for it too, up to 50 ms. The stop itself is forwarded to the server
  when it arrives; only its answer is late.
- **Calls do not wait for each other once forwarded.** Every call is handed
  to the gRPC server when its `start` arrives (or, for a short call that
  waits, when its turn comes), and a `SendCommand` does not wait for a
  `WaitComplete` or a stream on the same connection to finish.
- **Request sizes** are set per method: a `SendCommand` carries at most an
  MDI line of 10,000 characters, and the largest other request is a
  `WatchValues` with 1000 names. Only `UploadFile` may fill a whole message,
  which is the server's 11 MiB receive limit plus 1 KiB for the frame, so an
  upload as large as the gRPC port accepts also fits through the bridge. A
  message over that limit ends the whole connection, not just one call.
- The bridge sends a WebSocket ping every 20 seconds and closes a connection
  whose pong does not arrive within 20 seconds (the `websockets` defaults,
  close code 1011). It does not compress frames.

**Measured stop latency.** However many calls the pages make, only 3 short
calls reach the gRPC server at once, so a stop does not queue behind the
others. Measured on macOS against the mock server, which has one pool of
worker threads for every call (10 threads when this was measured, with the
bridge forwarding 6 streams and `WaitComplete` calls and 3 short calls; it
has not been measured again with the real server's separate threads for
`SendCommand`), with 20 stops sent while the flood ran (median / maximum):

| Flood through the bridge | Stop through the bridge | Stop on the gRPC port at the same time |
|--------------------------|-------------------------|----------------------------------------|
| 18 connections, each keeping 32 `GetStatus` calls going | 1 / 2 ms | 1 / 1 ms |
| 60 connections, each keeping 32 `GetStatus` calls going | 2 / 2 ms | 1 / 1 ms |
| 18 connections, each keeping 32 `UploadFile` calls of 300,000 characters going | 2 / 3 ms | 1 / 3 ms |

The floods flowed at 3,000 to 3,500 answers per second (`GetStatus`) and
1,850 per second (`UploadFile`; the mock answers `UNIMPLEMENTED` once it has
received the upload), and no call was refused.
The same `GetStatus` floods made by gRPC clients on the gRPC port instead
held a stop up for 64 / 68 ms (18 connections) and 212 / 218 ms (60
connections). Linux was not measured with calls waiting in the bridge.

**Memory of waiting calls.** The waiting requests are bounded per
connection, at about 11 MiB, but not over the whole bridge: 64 connections
can hold about 740 MB of waiting uploads between them. Under a flood of
uploads from 18 connections, the server process grew to 639 MB.

**Calls made directly on the gRPC port are not counted by the bridge.** The
bridge counts only its own calls. The server counts the streams and
`WaitComplete` calls of all its clients together (26 by default) and refuses
one more, so streams held on the gRPC port can use up the half the bridge
does not take, and beyond that the bridge's half. They cannot take the
threads a stop runs on: `SendCommand` has its own. What the server does not
bound is described in [Thread Pool](server.md#thread-pool).

**Known limit: a short call the client gave up on no longer counts.** When
a short call is cancelled or its deadline passes, the bridge gives its place
to the next call at once, but the server's handler of a unary call does not
notice and runs to its end. Normally that takes milliseconds; a handler
stuck on storage that does not answer keeps its general worker thread, and
short calls started and given up again and again can then take more of them
than the bridge's 3 places, and in the end all of them: other short calls
and streams then wait, through the bridge and on the gRPC port. A
`SendCommand` does not: it runs on its own threads.

**Health `Watch` through the bridge.** The server runs at most 4
`grpc.health.v1.Health/Watch` streams at a time, counting gRPC clients and
web pages together; one more ends at once with `UNIMPLEMENTED` (see
[Server Configuration](server.md)). A `Watch` through the bridge also counts
as one of the bridge's 13 streams and `WaitComplete` calls, although the
server counts watchers apart from its 26 streams and `WaitComplete` calls:
every stream the bridge forwards takes one of the bridge's stream threads,
whatever kind it is.

### A client that reads slowly

The bridge keeps reading a client's frames whatever the client does with the
frames it is sent. Writes to a client are queued and written by a thread of
the connection's own, so a `cancel` or a stop is acted on as soon as it
arrives, also while the client is behind with reading.

- While more than 1 MiB waits to be written to a client, that connection's
  streams wait before their next message, and gRPC flow control then holds
  the server side of the stream back. A client that reads slowly slows down
  its own streams.
- The answer to a stop can queue behind such a backlog. The stop itself is
  forwarded to the server at once.
- A client that takes no data at all for 30 seconds while frames wait for
  it, or that leaves more than about 13 MiB unread, is disconnected without a
  closing handshake, and the connection ends as described in
  [When the connection ends](#when-the-connection-ends). The server logs a
  warning ("A WebSocket client took no data for 30.0 s; ending its
  connection").
- What counts is whether the client takes any data, not how fast. TCP
  reports a reader's progress only in large steps, so a very slow reader can
  look like one that has stopped. Measured on loopback connections over four
  minutes: clients reading steadily at 8 kB/s and 30 kB/s kept their
  connection on macOS and on Linux; one reading 2 kB/s kept it on macOS and
  was cut on Linux; one reading 500 B/s was cut on both. This was not
  measured on real Ethernet or Wi-Fi.
- The keepalive ping waits in the same queue as the frames. A client that is
  more than about 20 seconds behind with reading therefore gets its ping too
  late and is probably closed with code 1011 (reasoned from the timings, not
  measured).

Browsers read incoming WebSocket messages as they arrive, so a web page that
is not busy does not run into this. A client written for another runtime
must keep reading the socket even when it has no use for the frames.
Whatever the client, keep a stop that does not depend on one connection,
such as the machine's own E-stop.

## Status codes

`CallEnd.status_code` is a gRPC status code. Every code the gRPC API returns
reaches the client unchanged, with its message: `INVALID_ARGUMENT` from a
`WatchValues` with no names, `UNAVAILABLE` while the server waits for
LinuxCNC, and so on. These come from the bridge and the frame protocol:

| Code | Number | Condition |
|------|--------|-----------|
| `CANCELLED` | 1 | The client sent `cancel` for the call (never for a stop, whose `cancel` is ignored) |
| `DEADLINE_EXCEEDED` | 4 | `timeout_ms` passed, also while the call waited for its turn or before the bridge handed it on, or `timeout_ms` is 0 (never for a `SendCommand` that only stops something, which has no deadline in the bridge) |
| `RESOURCE_EXHAUSTED` | 8 | One of the call [limits](#limits) is reached, or the request is larger than the bridge forwards for its method. The message names the limit and its value |
| `UNIMPLEMENTED` | 12 | `method` is not a method of `LinuxCNCService`, `HalService` or `grpc.health.v1.Health`. The message repeats at most 200 characters of the name |
| `INTERNAL` | 13 | The bridge itself failed. The message starts with `WebSocket bridge failure` |

A new call is checked in this order: `call_id` in use (which closes the
connection, see above), `timeout_ms` of 0 (`DEADLINE_EXCEEDED`; not for a
stop), unknown
method (`UNIMPLEMENTED`, "Unknown method: ..."), the request size for its
method ("The request of N bytes is larger than the WebSocket bridge forwards
for ... (the limit is N bytes)"), then the `SendCommand` limit for a
`LinuxCNCService.SendCommand`, the connection's limit on streams and
`WaitComplete` calls for one of those, and last the bridge-wide limits: a stream or `WaitComplete` is
refused when 13 are running, and a short call waits for its turn (refused
only when its connection already has 64 calls waiting, or their requests
would take more than the message size). A call handed on at once whose
deadline has already passed is refused with `DEADLINE_EXCEEDED` (a stop has
none). A refused
call is not forwarded.

The clients also end calls themselves, without an `end` from the server:

- `UNAVAILABLE`: the connection has closed or was closed by the client, and
  in the browser client also when it could not be opened (the Python client
  raises the opening error from its constructor instead).
- `INTERNAL`: a response message that does not decode ("Could not decode a
  response message: ..."), or a unary call that ended OK without exactly one
  response message.
- `RESOURCE_EXHAUSTED`: a stream whose reader fell too far behind, or a
  request too large to send.
- `DEADLINE_EXCEEDED`: a request still waiting in the client to be sent when
  its timeout passed ("Nothing was sent"; it is never sent), or no answer one
  second after the timeout. A stop is never withdrawn this way, in either
  client (see [Python client](#python-client) and
  [Browser client](#browser-client-typescript)).
- `ABORTED` (browser client): a command taken out of the send queue by a
  stop queued after it.

### Why a call failed: `CallEnd.reason`

On the gRPC port the server marks some of its own answers with the trailing
metadata entry `linuxcnc-grpc-reason` (see
[LinuxCNCService](api-reference.md#linuxcncservice)). The bridge passes that
value on in `CallEnd.reason`, for unary calls and streams alike, and both
clients expose it as `reason` on `WebSocketRpcError`. No other metadata is
passed on. The values, and the status each comes with:

| `reason` | Status | Meaning |
|----------|--------|---------|
| `not-connected` | `UNAVAILABLE` | The server is waiting for LinuxCNC |
| `linuxcnc-gone` | `UNAVAILABLE` | The LinuxCNC the server was attached to has gone, and the server is stopping |
| `status-unreadable` | `UNAVAILABLE` | LinuxCNC is connected, but its status cannot be read right now; the server keeps trying, and commands still go out |
| `ini-not-read-in-cycle` | `FAILED_PRECONDITION` | `GetMachineConfig` before the server has read LinuxCNC's INI file, because the machine has been in cycle since it connected; call again when it is idle |

Only `not-connected` and `linuxcnc-gone` mean that LinuxCNC is not there; do
not take any value for "disconnected". The bridge passes a reason on only
with `UNAVAILABLE` and `FAILED_PRECONDITION`.

`reason` is empty when the server set none. A closed connection, a call the
bridge refused or ended (a limit, a cancel, a deadline, the end of the
connection) and a call a client ended locally never have one. So an
`UNAVAILABLE` with an empty `reason` says nothing about LinuxCNC: it can be
the connection to the bridge or to the server failing, and for a command
whose answer was lost the outcome is unknown (see
[When the connection ends](#when-the-connection-ends)). An `UNAVAILABLE`
with `not-connected` or `linuxcnc-gone` comes from the server itself, which
is not connected to LinuxCNC or has found it gone. A `SendCommand` answered
that way was not sent (a stop the server still sends once LinuxCNC is gone
gets a `CommandResponse`, not this error). Other calls may have done part of
their work first: a HAL read, for example, can read its value and then be
answered `linuxcnc-gone` because LinuxCNC was found gone before it returned.
A stream answered that way was ended by the server when it found LinuxCNC
gone.

## Python client

`linuxcnc_grpc.websocket_client` is a client for programs that want to go
through the bridge rather than the gRPC port, and for testing a bridge. It
needs the `websocket` extra: without the `websockets` package, importing the
module raises `ModuleNotFoundError` with the command to install it
(`pip install 'linuxcnc-grpc[websocket]'`).

- `WebSocketClient(url, origin=None, open_timeout=10, max_message_bytes=...,
  max_buffered_stream_messages=None, proxy=True)` opens one WebSocket
  connection, for example `WebSocketClient("ws://cnc-machine:8080")`. A
  `wss://` address works too, for a bridge behind a TLS proxy (see below).
  The server's certificate is checked against the system's trust store; to
  trust a self-signed certificate, point the `SSL_CERT_FILE` environment
  variable at it.
  - `origin` sets the `Origin` header, which is needed only to be treated as
    a web page by a server with an origin list.
  - `open_timeout` is in seconds, checked as a call's `timeout` is (below):
    `None` or infinity waits without a limit, and a bad value raises before
    anything is opened.
  - `max_message_bytes` is the largest message accepted from the server and
    the largest the client sends. The default is the bridge's own limit.
  - `max_message_bytes`, `max_buffered_stream_messages` and a stream's
    `max_buffered_messages` must be whole numbers of at least 1. Anything else
    raises `TypeError` (not an `int`, or a bool) or `ValueError` (below 1)
    where it is given, before anything is built or sent.
  - `proxy=True` uses the proxy the environment configures for the address
    (`http_proxy`, `no_proxy`, ...), except that a loopback address
    (`localhost`, `127.x.x.x`, `::1`) is always reached directly. `None`
    never uses a proxy, and a string is the URL of the proxy to use.
- A URL that cannot be parsed (`ws://[::1`, `ws://host:abc/`) raises
  `ValueError` from the constructor, before anything is tried.
- Opening fails with the exceptions of the `websockets` package or with an
  `OSError`, not with `WebSocketRpcError`: `ConnectionRefusedError`,
  `TimeoutError`, `websockets.exceptions.InvalidURI`, and
  `websockets.exceptions.InvalidStatus` for a refused handshake (403 for an
  origin the server does not allow, 400 for a missing subprotocol, 503 when
  the bridge has as many connections as it takes). If the client cannot
  start its own threads once the connection is open (or is interrupted
  while it does), the constructor closes the connection and ends the
  threads it started before it raises. A thread whose start was
  interrupted is waited for up to one second; one that only begins to run
  after that returns at once without doing anything.
- The client is a context manager: leaving the `with` block calls
  `close()`, which returns within about 5 seconds whatever the server does,
  and up to 5 seconds more while a stop it still has to send is not written
  (see below). Requests that are not stops and are still waiting to be sent
  when `close()` begins are not sent: they fail with `UNAVAILABLE` ("The
  client closed the WebSocket connection before the request was sent.
  Nothing was sent") at once. After `close()`, or after the connection is
  lost, running and new calls end with `UNAVAILABLE`; a call made while
  `close()` runs fails with "The client is closing the WebSocket
  connection". The details say how the connection closed, for
  example `WebSocket connection closed: the server closed it with code 1001
  (server shutting down)`. A unary call that fails this way may still have
  been carried out on the server. Calling `close()` from several threads at
  once is safe: each returns once the stops are flushed or the flush time
  has passed. An interrupt anywhere in `close()` (a second Ctrl+C) shuts the
  socket down at once, ends the client's threads and is raised; the stops
  not yet written are reported as not sent, and a later `close()` returns
  at once. A further interrupt that lands in that shutdown itself can leave
  the client half-closed (calls refused, the connection still open, its
  threads running): call `close()` again.
- **Do not use the client from a signal handler**, a `__del__` method or a
  weakref finalizer: no call, no stop, no `close()`. These run in the middle
  of the client's own code on the same thread, which may hold a lock the
  client's threads need: a call made there waits for them, so a stop sent
  from a handler could go out only after the handler returned, or never,
  and `close()` would hang. Set a flag in the handler and act on it in the
  main loop (send the stop there), or raise from the handler (`raise
  KeyboardInterrupt`, `sys.exit(...)`; Python's default Ctrl+C handler
  already raises) and let the `with` block or a `finally` call `close()`. A
  call or `close()` that finds its thread inside the client's lock raises
  `RuntimeError` and changes nothing (raised from a handler, that unwinds
  the interrupted call, and the `with` block then closes the client); this
  check covers the most common case only. A stop being made when the
  handler raises may not have been made.
- A client that is dropped without `close()` (nothing refers to it any more:
  no variable, stub or stream) closes its connection when it is garbage
  collected, as a gRPC channel does, and its threads end. It sends the stops
  it still has queued first, as `close()` does. That is a fallback: call
  `close()` or use `with`, which also waits for the threads. A dropped client
  whose connection takes no data can lose stops it had already handed to the
  connection, and nobody is told (there is no caller and no reader left). A
  program that exits without either loses what is still queued: end the
  program through `close()` or the `with` block.
- If the client's own reader thread fails, the client closes the connection
  with code 1011 and every call fails with `UNAVAILABLE` ("... the client's
  reader thread failed (...)"); the error is logged. On that, and on a frame
  from the server it cannot read, the stops still queued are sent first, as
  at `close()`.
- A request that cannot be handed to the connection (the socket fails while
  it is sent) fails with `UNAVAILABLE` ("The request could not be sent (...).
  Nothing was sent"), with the cause chained.
- Calls can run concurrently, from several threads, on one client.
- `LinuxCNCWebSocketStub(client)`, `HalWebSocketStub(client)` and
  `HealthWebSocketStub(client)` have one method per RPC, named as on the
  gRPC stubs, so `stub.GetStatus(request, timeout=5.0)` reads as it does with
  gRPC. Stream methods also take `max_buffered_messages`.
- `client.call_unary(method, request, response_type, timeout=None)` makes a
  unary call by full method name. `client.call_stream(method, request,
  response_type, timeout=None, max_buffered_messages=None)` starts a stream.
- `timeout` is in seconds. `None` or infinity means no deadline; a negative
  number or NaN raises `ValueError`, and a bool or anything else that is
  not a number raises `TypeError`. It is sent as `timeout_ms`, rounded up to whole
  milliseconds, and the server enforces it (not for a stop, which the bridge
  forwards with no deadline: the client's own one-second margin below then
  ends the call for its caller). A timeout longer than a frame
  can carry (2^32 - 1 ms, about 49.7 days) is sent as that. If no answer has
  arrived one second after the timeout, the client ends the call itself with
  `DEADLINE_EXCEEDED` and sends a `cancel` (not for a stop, see below). The caller gets the error at
  that moment; the `cancel` goes out from a thread of its own, so a server
  that holds the connection's closing handshake open does not hold up the
  caller.
- The timeout also bounds the wait to send the request. While the server is
  behind with reading, requests wait in the client before they are sent:
  first until the connection has room for them (up to 1 MiB waiting to be
  written), then in the connection's queue. One that has not begun to go out
  when its timeout passes fails with `DEADLINE_EXCEEDED`, the details end
  with "Nothing was sent", it is never sent, and its `call_id` is free again.
  `timeout=0` always fails this way, without sending anything (a stop's is
  still sent, see below). `call_unary`
  raises it. `call_stream` raises it before it returns a stream if the
  request was still waiting for room; if it was already in the connection's
  queue, iterating the stream or `wait_for_headers` raises it. A request that
  has begun to go out is sent whole. A stop is the exception (see below).
- A call interrupted (by `KeyboardInterrupt`, for example) whose request has
  not begun to go out is taken back: nothing is sent and its `call_id` is
  free again. That includes a request still in the connection's queue. One
  whose request has begun to go out is cancelled, and its `call_id` stays
  taken until the server's `end` or the end of the connection. A stop is the
  exception (see below).
- **A stop is sent whatever its caller does.** For a
  `LinuxCNCService.SendCommand` that only stops something (E-stop, machine
  off, abort, pause, jog stop, spindle off; judged as the bridge judges it),
  nothing the caller does after making the call decides whether it is sent:
  - its timeout, an interrupt, `cancel()` on a stream made with
    `call_stream`, leaving that stream's `with` block or dropping it only
    end the call for the caller, with `DEADLINE_EXCEEDED` or `CANCELLED` and
    details saying "a stop is not taken back: it is still sent (or was
    sent) while the connection stays open, and its answer will not be
    reported";
  - it is never withdrawn or taken back from the connection's queue, and no
    `cancel` frame is ever sent for it. It waits for room without a deadline
    and carries its whole timeout to the bridge, which does not apply it to
    a stop;
  - its `call_id` stays taken until the server's `end` or the end of the
    connection.

  **`close()` sends the stops first.** `close()` and leaving the client's
  `with` block first hand every stop still waiting to the connection, as
  fast as the connection's queue has room for them (they never overflow it,
  which would drop the stops handed over before), and then wait up to 5 seconds
  (`STOP_FLUSH_TIMEOUT_SECONDS`) for them to be written to the socket, before
  the connection is closed. So a stop whose caller got `DEADLINE_EXCEEDED`
  ("... it is still sent ...") is still sent when the `with` block ends right
  after. A stop is written whole after whatever the connection was already
  writing (up to 1 MiB of other requests and one message of up to about
  11 MiB, such as an upload): over a slow link that can take longer than the
  5 seconds; send stops on a second client then. Nothing more is handed to
  the connection once the 5 seconds have passed, and the client logs one
  warning for the stops not written by then. It counts apart those it never
  handed over, which are not sent, those it was still handing over and those
  the connection holds, both of which may still be written while the
  connection closes. A stop not
  written before the connection ends is reported to its caller as "This
  stop was not sent".

  A stop is not sent only when the connection ends before it was written
  (the server closed it or stopped taking data, or `close()` gave up on it).
  The call then fails with `UNAVAILABLE` and details that end with "This
  stop was not sent"; if its caller had already stopped waiting, the client
  logs a warning instead. The answer of a stop whose caller had stopped
  waiting is not reported to anyone, but one that says the stop may not have
  been carried out (a status other than OK, or `RCS_ERROR`) is logged as a
  warning on the `linuxcnc_grpc.websocket_client` logger; a caller that needs
  the answer gives the stop no timeout and does not cancel it. A stop made
  once `close()` has begun is not sent
  either ("The client is closing the WebSocket connection. This stop was not
  sent"). A `KeyboardInterrupt` that lands before the client has registered
  the stop means the call was never made, as one a line before the call
  would; once it is registered, it is sent. One limit: two interrupts at
  exact points between the stop's registration and its queueing (a second
  Ctrl+C during the recovery from the first) can leave the stop registered
  and not sent while the client stays in use; `close()` sends it. After a
  `KeyboardInterrupt`, close the client. A stop with `timeout=0` is sent too
  (the bridge applies no deadline to a stop); its caller is treated like any
  caller whose deadline has passed: `DEADLINE_EXCEEDED` "... it is still
  sent ..." at once if the request is not yet with the connection, otherwise
  the server's answer if it comes within the one-second margin.

  **Stops do not go ahead of other requests.** Requests are sent in the
  order they were made, each once the connection has room for it, so a
  stop made while the server is behind with reading waits behind every
  request made before it: each for up to its own timeout, and without limit
  behind one that has none (a large upload, say). The stop is delayed, not
  lost. The browser client sends stops first; in Python, send stops on a
  second `WebSocketClient` that carries nothing else.
- A request that would make a WebSocket message larger than
  `max_message_bytes` fails with `RESOURCE_EXHAUSTED`, and nothing is sent.
- A stream is a `WebSocketStream`. Iterate it to receive the responses.
  `cancel()` ends the call at once, as in gRPC: it returns without waiting
  for the connection, the responses not read yet are dropped, and the next
  read raises `WebSocketRpcError` with `CANCELLED`, also in a thread already
  waiting for the next response. The `cancel` frame goes out from a thread
  of the client's own, so a server that holds the closing handshake open
  does not hold up the caller. As a context manager the stream is cancelled
  the same way on exit; if that cancel fails while the `with` block is left
  because of an exception, the failure is logged and the block's own
  exception is the one raised. A stream that is dropped before it ended is
  cancelled too, and the responses it kept unread are let go at once. A
  stream of a stop ends for its caller the same way, but the stop is still
  sent and no `cancel` goes out (see above).
- `wait_for_headers(timeout=None)` returns `True` once the `headers` frame
  has arrived, and `False` if `timeout` seconds pass first or the stream
  ended normally without headers. If the stream failed before any headers it
  raises that error. `timeout` follows the rules of a call's `timeout`:
  `None` or infinity waits without a limit, a negative number or NaN raises
  `ValueError`, and a bool or anything else that is not a number
  `TypeError`. The wait also ends at the call's own deadline (its
  timeout plus one second): the call then fails with `DEADLINE_EXCEEDED` and
  is cancelled, as iterating it would. For `StreamErrors`, `True` means the
  subscription is in place.
- A stream keeps at most 1024 responses that have not been read
  (`max_buffered_stream_messages` for the client, `max_buffered_messages` for
  one call). When one more arrives, the call is cancelled and the iteration
  raises `RESOURCE_EXHAUSTED` after the responses it kept.
- A stream response that does not decode as the response type cancels the
  call: the iteration raises `INTERNAL` ("Could not decode a response
  message: ...") and then ends, and the responses after it are let go, as in
  the browser client. A unary response that does not decode raises the same
  `INTERNAL` error.
- A unary call that ends OK with no response message, or with more than
  one, fails with `INTERNAL` ("A unary call ended with N response messages
  instead of one"), as in the browser client. The bridge never sends more
  than one; this guards against a faulty server.
- A call that ends with a status other than OK raises `WebSocketRpcError`,
  with the attributes `code` (a `grpc.StatusCode`), `details` and `reason`
  (`CallEnd.reason`, see [above](#why-a-call-failed-callendreason);
  `""` when there is none). It is not a `grpc.RpcError`, so code that
  catches `grpc.RpcError` does not catch it, and it has no `code()`,
  `details()` or `trailing_metadata()` methods. It can be pickled.
- Like the bridge, the client queues what it sends, so a server that is slow
  to read never keeps it from reading. It drops the connection if the server
  takes no data for 30 seconds while frames wait; calls then fail with
  `UNAVAILABLE` ("the server took no data for 30.0 s").

```python
import grpc
from linuxcnc_pb import linuxcnc_pb2
from linuxcnc_grpc.websocket_client import (
    LinuxCNCWebSocketStub,
    WebSocketClient,
    WebSocketRpcError,
)

with WebSocketClient("ws://cnc-machine:8080") as client:
    stub = LinuxCNCWebSocketStub(client)
    try:
        status = stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=5.0)
        print(linuxcnc_pb2.TaskState.Name(status.task.task_state))

        request = linuxcnc_pb2.StreamStatusRequest(interval_ms=100)
        with stub.StreamStatus(request) as updates:
            for count, status in enumerate(updates, start=1):
                print(status.position.actual_position.x)
                if count == 10:
                    break
    except WebSocketRpcError as error:
        if error.code is grpc.StatusCode.UNAVAILABLE and error.reason == "not-connected":
            print("The server is waiting for LinuxCNC")
        else:
            print(f"{error.code.name}: {error.details}")
```

See `examples/python/websocket_status.py` for a complete program.

## Browser client (TypeScript)

The npm package has a second entry point, `linuxcnc-grpc/browser`, for web
pages. No released version of the package has it yet; until one does, build
the package from a checkout of this repository (`cd packages/node && npm
install && npm run build`) and install it from there. It contains `LinuxCNCWebSocketClient` and the LinuxCNC and HAL message
types, and does not depend on `@grpc/grpc-js` or on Node.js modules, so a
bundler can include it in a page. The main entry point (`linuxcnc-grpc`) is
unchanged and still needs Node.js. The frame types of `websocket.proto` are
not exported.

- `new LinuxCNCWebSocketClient(url, options?)` opens one connection. It uses
  the global `WebSocket`, which browsers and Node.js 22 or newer have. Another
  constructor, such as the one of the `ws` package, can be passed as
  `options.WebSocket`. Without either, the constructor throws.
- `options.maxMessageBytes` is the largest frame the client sends, a whole
  number of at least 1 (`DEFAULT_MAX_MESSAGE_BYTES`, 11,535,360, the bridge's
  default; set it to the bridge's limit if that was changed). A call whose
  request would make a larger frame fails on its own with
  `RESOURCE_EXHAUSTED` and nothing is sent, so the bridge does not close the
  connection (1009) under the other calls.
- TypeScript finds the types of `linuxcnc-grpc/browser` with
  `moduleResolution` set to `node10`, `node16` or `bundler`.
- The RPCs are grouped by service: `client.linuxcnc.getStatus(...)`,
  `client.linuxcnc.sendCommand(...)`, `client.linuxcnc.getServerInfo(...)`
  and the rest of `LinuxCNCService`, and
  `client.hal.getSystemStatus(...)`, `client.hal.queryPins(...)` and the rest
  of `HalService`. Method names are the RPC names in lower camel case.
- Each method takes a request and options. The request can be a plain object
  with any subset of the fields (as `Message.fromPartial` takes), or left
  out. The options are `timeoutMs`, a whole number of milliseconds from 0 to
  4294967295 (anything else rejects with a `RangeError`), and `signal`, an
  `AbortSignal` that cancels the call.
- `timeoutMs` counts from when the method is called, including the time the
  call waits in the client (for the connection to open, or in the outgoing
  queue below):
  - A call still waiting in the client when its deadline passes is never
    sent: it fails with `DEADLINE_EXCEEDED` ("... Nothing was sent"). A
    `timeoutMs` of 0 always fails this way, except for a stop (below).
  - A call sent after waiting carries only the time that is left, and the
    server ends it with `DEADLINE_EXCEEDED` when that passes.
  - A call that was sent and has no answer `LOCAL_DEADLINE_MARGIN_MS`
    (1 second) after its deadline (over a connection that no longer carries
    anything, for example) is given up by the client: it fails with
    `DEADLINE_EXCEEDED` and a `cancel` is sent. It may have been carried out
    all the same.
  - **A stop is never withdrawn or cancelled over its deadline** (see
    "A stop is sent whatever its caller does" below). Its `start` always
    carries the whole `timeoutMs`. If it is still waiting in the client at
    its deadline, the call fails with `DEADLINE_EXCEEDED` then and the stop
    is still sent once the connection lets it through; if it was sent, the
    call is given up as above but no `cancel` is sent. The bridge does not
    apply `timeout_ms` to a stop, so the value only decides when the client
    stops waiting for the answer. A stop with a `timeoutMs` of 0 is sent too,
    and its caller is treated like one whose deadline has passed: sent at once,
    it gets the real answer if that comes within the 1-second margin, otherwise
    `DEADLINE_EXCEEDED`; still waiting in the client, it fails with
    `DEADLINE_EXCEEDED` ("... it is still sent") at once.
- **A stop is sent whatever its caller does.** A stop is a call that only
  stops something: a `client.linuxcnc.sendCommand` (or `callUnary` /
  `callStream` of `SendCommand`) with an E-stop, machine off, jog stop,
  spindle off, or program abort or pause. Sending a stop late is safe,
  dropping it is not, so nothing the caller does after making the call
  decides whether it is sent: not its deadline, an abort of its `signal`,
  `stream.cancel()`, leaving a `for await` loop, a reader that falls behind
  or a message that does not decode. Those only decide whether the caller
  hears the answer. An abort or cancel rejects the call with `CANCELLED` at
  once ("... a stop is not taken back: it is still sent (or was sent), and
  its answer will not be reported"); no `cancel` is ever sent for a stop,
  its `start` is never taken out of the outgoing queue, and its `call_id`
  stays taken until the server's `end` (also while its `start` still
  waits). A stop made with a `signal` that has already fired is sent too,
  and rejects with the same `CANCELLED` (a component that aborts its
  controller on unmount and then sends its jog stop with the same signal
  still stops the axis). An abort that fires while the client is handing the
  call's `start` to the WebSocket (from inside its `send()`) is heard like
  any other abort. A stop is not sent only when it cannot be: when the
  connection is over or ends before its `start` went out; the call then
  fails with `UNAVAILABLE` whose details end with "This stop was not sent",
  so a page can raise an alarm, also if its `signal` fires before that
  failure arrives. `close()` on an open connection, and a frame from the
  server that the client cannot read, first hand the stops still queued to
  the WebSocket whatever it has buffered; such a stop fails with
  `UNAVAILABLE` without "This stop was not sent", since it went out.
  A caller that has already been answered (`CANCELLED` after an abort,
  `DEADLINE_EXCEEDED` at its deadline) is not told again: if the connection
  then ends before its stop went out, nothing reports it. Check
  `client.isClosed`, or keep the call's `signal` unaborted, where that
  matters.
- A unary method returns a `Promise`. A call that ends with a status other
  than OK rejects with a `WebSocketRpcError`, whose `code` is a number (see
  `GrpcStatusCode`) and whose `details` is the status message. Its `reason`
  is `CallEnd.reason` (`'not-connected'`, `'linuxcnc-gone'`,
  `'status-unreadable'`, `'ini-not-read-in-cycle'`, or `''`, see
  [above](#why-a-call-failed-callendreason)). Its `message` is
  `"<status name>: <details>"`.
- Aborting a call rejects it with `CANCELLED` at once and sends a `cancel`
  (nothing, if its `start` was still waiting in the client). A stop is the
  exception: it is still sent and no `cancel` is sent (see above).
  A call that was already sent may have been carried out all the same. The
  client keeps the call's `call_id` until the server's `end` arrives, so it
  never starts a call with an id that is in use.
- A stream method returns a `ServerStream`, an `AsyncIterable`. The call
  starts when the method is called. Leaving a `for await` loop early
  cancels the call, and so do `stream.cancel()` and the `signal` (except
  for a stop made with `callStream`, which is still sent, see above). After
  `cancel()` or the signal, the iteration throws `CANCELLED`, except for a
  call the client could not start (the connection is over, too large, a
  `timeoutMs` of 0 for a call that is not a stop, a request that does not
  encode): that one throws its own error, "This stop
  was not sent" for a stop. `stream.accepted` is a `Promise`
  that resolves when the `headers` frame or the first message arrives (for
  `StreamErrors`: the subscription is in place), and rejects if the call
  fails first. A stream can be iterated once.
- A stream keeps the messages that arrive before they are read, up to
  `DEFAULT_MAX_BUFFERED_STREAM_MESSAGES` (1024). One more cancels the call,
  and the stream fails with `RESOURCE_EXHAUSTED` after the messages it kept.
  Set the bound for one call with the option `maxBufferedMessages`, or for
  every stream of a client with the constructor option
  `maxBufferedStreamMessages` (both whole numbers of at least 1).
- A stream message that does not decode as the response type cancels the
  call, and the stream fails with `INTERNAL` ("Could not decode a response
  message: ...") after the messages before it. A unary response that does
  not decode fails with the same `INTERNAL` error, and a unary call that
  ends OK with no response message, or with more than one, fails with
  `INTERNAL` ("A unary call ended with N response messages instead of
  one"). The bridge never sends either; this guards against a faulty
  server.
- `client.opened()` resolves when the connection is open and rejects with
  `UNAVAILABLE` if it closes first. Calls made before that are sent once it
  is open (in the order the outgoing queue below gives), and a call
  cancelled before then is never sent, unless it is a stop. `client.close()`
  closes the connection with code 1000, and `client.isClosed` tells whether
  it is closed. On an open connection `close()` first hands every stop still
  waiting in the outgoing queue to the WebSocket, whatever its
  `bufferedAmount` (the WebSocket sends what it has buffered before its
  close frame, and the bridge carries out a stop it has received when the
  connection ends); the other waiting calls are not sent. Before the
  connection is open nothing can be sent, and a stop waiting then fails with
  "... This stop was not sent".
- The client does not reconnect. When the connection closes, every running
  call fails with `UNAVAILABLE` ("The WebSocket connection closed (code
  N: reason)"), and so does every later call. Create a new client to connect
  again. A unary call that fails this way may still have been carried out:
  however the connection ends, the bridge carries out a
  `client.linuxcnc.sendCommand` it has received, and other unary calls if
  it gets to them within 5 seconds (see
  [When the connection ends](#when-the-connection-ends)).
- The client hands a frame to the WebSocket only while the socket's
  `bufferedAmount` is below `OUTGOING_BUFFER_THRESHOLD_BYTES` (256 KiB).
  Otherwise the frame waits in the client's own outgoing queue, and so does
  every frame made before the connection is open. The client checks
  `bufferedAmount` again every `OUTGOING_QUEUE_POLL_INTERVAL_MS` (10 ms)
  while frames wait, because a WebSocket has no event for its buffer
  draining. It stops checking when the queue is empty or the connection
  closes.
  - A `cancel`, and the `start` of a `client.linuxcnc.sendCommand` that
    only stops something, go ahead of the other waiting frames. The stops
    are E-stop, machine off, jog stop, spindle off, and program abort or
    pause: the server's list. Stops and cancels keep their order among
    themselves, and so do the other frames.
  - A stop that goes ahead of a waiting `client.linuxcnc.sendCommand` that
    is not a stop takes that command out of the queue. Its call fails with
    `ABORTED` ("... so this command was not sent"). Sent behind the stop,
    the server would have carried it out after the stop, as it does with
    any command that arrives after a stop (a jog start would keep moving).
    No other call is taken out.
  - A call cancelled while its `start` waits is never sent, also when it
    is cancelled from inside the WebSocket's `send()` (a custom adapter, or
    a listener it calls) while the queue is being sent. A stop is never
    taken out this way.
  - When the connection closes, nothing still waiting is sent, and its calls
    fail with `UNAVAILABLE` like the others; for a stop whose `start` was
    still waiting the details end with "This stop was not sent".
  - A WebSocket adapter without `bufferedAmount` gets every frame at once.
  - **The bound:** a frame already handed to the WebSocket cannot be
    overtaken. An `uploadFile` of a large file is one frame of up to
    11,535,360 bytes (see [Limits](#limits)), and a stop made while the browser is still sending it waits
    until it has gone, which on a slow link can take seconds. When a page
    uploads large files over a slow link, open a second
    `LinuxCNCWebSocketClient` and send its stops on that one.
- If the WebSocket's `send()` throws (for a call's `start`, for a `cancel`,
  or for the frames that waited for the open), the client ends the connection:
  it sends nothing more, closes the socket with code 4001, and fails
  `opened()` (if it had not resolved) and every call with `UNAVAILABLE`
  ("Sending on the WebSocket connection failed: ..."). A call being
  cancelled when that happens still fails with `CANCELLED` (or
  `RESOURCE_EXHAUSTED` for a stream whose reader fell behind).
- The client reads a `ServerFrame` as protobuf parsers do, the Python
  client's included: if a frame carries more than one member of `kind`,
  the last one is the one that counts, and two `end` members merge. A frame
  that protobuf parsers would refuse (a bad tag, a length beyond the frame,
  a malformed `end` or `headers`, a `status_message` or `reason` that is
  not UTF-8)
  closes the connection with code 4000. The bridge sends one member per
  frame.
- `client.callUnary(method, requestBytes, options?)` and
  `client.callStream(method, requestBytes, options?)` take a full method name
  and an encoded request and return encoded responses. Use them for a method
  without a typed wrapper, such as `/grpc.health.v1.Health/Check`, whose
  messages are not in the package.
- 64-bit fields decode as in the main package: timestamps in milliseconds,
  other 64-bit values as plain numbers (see
  [64-bit integers in Node.js/TypeScript](api-reference.md#64-bit-integers-in-nodejstypescript)).

```typescript
import {
  LinuxCNCWebSocketClient,
  WebSocketRpcError,
  taskStateToJSON,
} from "linuxcnc-grpc/browser";

const client = new LinuxCNCWebSocketClient("ws://cnc-machine:8080");

try {
  const status = await client.linuxcnc.getStatus({}, { timeoutMs: 5000 });
  console.log(taskStateToJSON(status.task!.taskState));

  let count = 0;
  for await (const update of client.linuxcnc.streamStatus({ intervalMs: 100 })) {
    console.log(update.position?.actualPosition?.x);
    if (++count === 10) {
      break; // cancels the stream
    }
  }
} catch (error) {
  if (error instanceof WebSocketRpcError) {
    if (error.reason === "not-connected") {
      console.error("The server is waiting for LinuxCNC");
    } else {
      console.error(error.message);
    }
  } else {
    throw error;
  }
} finally {
  client.close();
}
```

See `examples/node/websocket_status.ts` for a complete program.

## `wss://` through a reverse proxy

The bridge speaks plain `ws://` and, like the gRPC port, has no TLS. Browsers
generally block a page served over `https://` from opening a `ws://`
connection to another host. For `wss://`, put a reverse proxy that terminates
TLS and forwards WebSocket connections in front of the bridge, bind the bridge to
`127.0.0.1` with `--websocket-host 127.0.0.1`, and point the page at the
proxy's `wss://` address.

TLS from a proxy encrypts the connection but adds no authentication.
Keep `--websocket-origin` set.
