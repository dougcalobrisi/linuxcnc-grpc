---
title: "Use cases"
weight: 90
aliases:
  # Removed in 1.1. Drop this alias if a page returns at that URL: both would write the same file.
  - /using-with-claude/
---

What you can build on the server, with the RPCs each case uses and the thing to watch out for.
Every case shares two facts. The server has no authentication or TLS, so anyone who reaches the
port can send any command, even when your own client only reads (see
[Security considerations](../server/_index.md#security-considerations)). And the status is
sampled at an interval, so none of this is a real-time interface.

## Dashboards {#dashboards}

A dashboard shows the state of one machine or of many: position, the program and its line,
feed override and spindle speed, and whether the machine is on. Each machine runs its own server, and the
dashboard opens one connection per machine.

It uses [StreamStatus](../api-reference/linuxcnc-service.md#streamstatus) for the live values,
[GetMachineConfig](../api-reference/linuxcnc-service.md#getmachineconfig) for the axes, limits
and units, and [GetServerInfo](../api-reference/linuxcnc-service.md#getserverinfo) to see
whether the server is connected to LinuxCNC. `server_instance` and `connection_id` tell a
restarted server or a new connection apart (see
[Telling servers and connections apart](identity.md)).

Each open stream holds one server thread for as long as it lasts. With the default settings 26
streams and `WaitComplete` calls can run at once, and one more fails with `RESOURCE_EXHAUSTED`
(see [Thread pools](../server/limits.md#thread-pool)). Give each dashboard one stream per
machine and share it between its viewers.

## Shop-floor monitoring and job alerts {#monitoring}

A monitor watches a program run and tells somebody when it ends, pauses or fails, by a chat
message, an email or a light. It sends no commands. The
[job monitor guide](job-monitor.md) has one.

It uses [StreamStatus](../api-reference/linuxcnc-service.md#streamstatus) and compares
`task.task_state`, `task.task_mode` and `task.interp_state` from one update to the next. A
finished program and one aborted without an error look the same in the status. A stream that
ends with `UNAVAILABLE` can carry a reason such as `linuxcnc-gone`, or none at all (see
[Errors and reasons](errors.md#unavailable-without-a-reason)).

[StreamErrors](../api-reference/linuxcnc-service.md#streamerrors) adds the text of LinuxCNC's
error messages, but only where no GUI shows them. Each message goes to one reader, so on a
machine with a GUI such as AXIS a client that reads them takes them away from the operator:
watch the status there instead (see [Error messages and the GUI](error-messages.md)). A
subscriber that falls more than 256 messages behind loses the older ones, and the only sign is
a gap in `sequence`.

A crashed LinuxCNC is often not detected: the stream keeps sending the last status, so an
unchanged status is not proof that the machine is idle (see
[When LinuxCNC stops](../server/lifecycle.md#what-happens-when-linuxcnc-stops)).

## Job feeds from MES or ERP {#job-feeds}

A job feed takes the next program from a scheduling system and puts it on the machine, then
reports back when the job is done.

It uses [UploadFile](../api-reference/files.md#uploadfile) to write the program into the NC
files directory. Upload each job under a name of its own with `fail_if_exists` set, so an
upload never replaces a file, least of all the program LinuxCNC has loaded.
[ResolveFile](../api-reference/files.md#resolvefile) says whether a name is the loaded program,
but its answer is a snapshot that another client can outdate, and it does not work while the
server waits for LinuxCNC. Uploads do. [SendCommand](../api-reference/linuxcnc-service.md#sendcommand) with `program`
`open` loads the file, and the status stream reports the run.

The API also lets a client start the program, with `program` `run_from_line`. The `program`
commands need `MODE_AUTO`, and the server never switches modes for you (see
[Modes and teleop](commands.md#modes-and-teleop-what-to-send-first)). A feed that stops at the
upload leaves loading and starting to the operator at the machine.

> [!WARNING]
> A program started over the network can move the machine while nobody stands at it. Before
> you build that, read [Sending commands and waiting](commands.md) and [Stops go first](stops.md).
> `RCS_DONE` from `SendCommand` means dispatched, not finished, and a `WaitComplete` also answers
> `RCS_DONE` once LinuxCNC has taken a later command from any client, such as an abort. Confirm
> the result from a fresh status.

## Data logging {#data-logging}

A logger records values over time, such as spindle speed and load or a temperature pin, in a
CSV file or a time-series database. The [HAL logging guide](hal-logging.md) has one.

It uses the HAL service, which is read-only.
[WatchValues](../api-reference/hal-service.md#watchvalues) sends the changes of up to 1000
named pins, signals and parameters, and
[QueryPins](../api-reference/hal-service.md#querypins) finds names by pattern. The machine
status from [StreamStatus](../api-reference/linuxcnc-service.md#streamstatus) carries
positions, velocities and the program state.

`WatchValues` compares the values at an interval, 100 ms by default, so a value that changes
and changes back between two checks is not reported. It sends nothing while nothing changes,
and it sends no first batch with the current values: read them with
[GetValue](../api-reference/hal-service.md#getvalue). Use the log for records and trends. A
reaction that has to be fast, such as stopping on a broken tool, belongs in HAL.

## Pendants and HMIs {#pendants}

A pendant or a custom panel lets an operator jog, send MDI commands, change overrides and stop,
from a tablet, a button box or a screen of your own.

It uses [SendCommand](../api-reference/linuxcnc-service.md#sendcommand) with `jog`, `mdi`,
`feedrate` and the stops, [StreamStatus](../api-reference/linuxcnc-service.md#streamstatus)
for the display, and
[GetMachineConfig](../api-reference/linuxcnc-service.md#getmachineconfig) for which joint
drives which axis. Jogs and MDI need the right mode first (see
[Modes and teleop](commands.md#modes-and-teleop-what-to-send-first)). The
[jog_axis example](examples.md#jog_axis) shows the checks before a jog and the stop on every
way out.

> [!WARNING]
> This is the case that can hurt somebody. Keep the machine's hardware E-stop within reach of
> whoever holds the pendant: a stop sent through the server is no substitute for it (see
> [What the server cannot do](stops.md#what-the-server-cannot-do)).
>
> A client that has lost the network cannot send the `JOG_STOP` that ends its continuous jog.
> Use `JOG_INCREMENT`, which moves a set distance and needs no stop message.
> If you do use `JOG_CONTINUOUS`, send the stop on every way out of the program (see
> [Stopping motion on Ctrl+C](examples.md#stopping-motion-on-ctrlc)) and confirm it in the
> status.

## CI against the simulator {#ci}

A test suite for a client, a post-processor or a job feed can run against LinuxCNC's simulator
instead of a machine. This project tests the server that way: its end-to-end suite runs in
GitHub Actions, and locally also in a Docker container, where Debian 13 packages the simulator.
[End-to-end testing](../contributing/e2e-testing.md) has the commands and the Dockerfile.

Such a suite can use every RPC. A typical test uploads a program with
[UploadFile](../api-reference/files.md#uploadfile), opens and runs it with
[SendCommand](../api-reference/linuxcnc-service.md#sendcommand), waits with
[WaitComplete](../api-reference/linuxcnc-service.md#waitcomplete) and checks the status. For
tests that need no LinuxCNC at all, the repository has a mock server with a fixed status (see
[Testing with the mock server](examples.md#testing-with-the-mock-server)).

Never point a test suite that sends commands at a machine with hardware. The tests connect to
whatever server answers at the address they are given.
