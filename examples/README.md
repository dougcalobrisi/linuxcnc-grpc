# LinuxCNC gRPC examples

Example clients for the LinuxCNC gRPC server in Python, Go, Node.js and Rust. Each language
has the same six programs. The examples guide walks through them:
https://doug.sh/docs/linuxcnc-grpc/guides/examples/

| Language | Directory | Package |
|----------|-----------|---------|
| Python | [python/](python/) | `linuxcnc-grpc` (PyPI) |
| Go | [go/](go/) | `github.com/dougcalobrisi/linuxcnc-grpc` |
| Node.js/TypeScript | [node/](node/) | `linuxcnc-grpc` (npm) |
| Rust | [rust/](rust/) | `linuxcnc-grpc` (crates.io) |

| Example | What it does |
|---------|--------------|
| `get_status` | Reads the machine status once and prints it |
| `stream_status` | Streams live status updates for a display |
| `jog_axis` | Jogs X by a fixed increment, then jogs Y continuously for half a second (moves the machine) |
| `mdi_command` | Runs MDI G-code, one command or an interactive session (moves the machine) |
| `hal_query` | Queries HAL pins, signals, parameters and components, or watches values |
| `upload_file` | Uploads a sample G-code file and lists the files; deletes it only with `--cleanup` |

The Python programs of the job monitor and HAL logging guides are in [guides/](guides/).

## Before you run them

Start the server on the LinuxCNC machine (installing it is in
[Server setup](https://doug.sh/docs/linuxcnc-grpc/get-started/server-setup/)):

```bash
~/linuxcnc-grpc-venv/bin/linuxcnc-grpc --host 127.0.0.1 --port 50051
```

The server has no authentication or TLS, so keep it on `127.0.0.1` and run the examples on
the CNC machine, or from another computer through an SSH tunnel
(`ssh -N -L 127.0.0.1:50051:127.0.0.1:50051 user@cnc-machine`; the examples then connect to
`localhost:50051`). See
[Security considerations](https://doug.sh/docs/linuxcnc-grpc/server/#security-considerations).

## Quick start

```bash
# Python
cd examples/python
python3 -m venv venv && venv/bin/pip install linuxcnc-grpc
venv/bin/python get_status.py

# Go
cd examples/go && go run ./cmd/get_status

# Node.js/TypeScript (build the package in the checkout first)
cd packages/node && npm ci && npm run build
cd ../../examples/node && npm install && npx tsx get_status.ts

# Rust
cd examples/rust && cargo run --bin get_status
```

Every example takes `--host` and `--port` (default `localhost:50051`). Rust needs `--`
before its arguments (`cargo run --bin get_status -- --port 50051`), and Go takes its flags
before any other argument.

## What the motion examples do and do not do

`jog_axis` and `mdi_command` move the machine, so they check before they act.

### Before they move anything

- The machine must already be on. They never reset E-stop or power the machine on; if it is
  not on they stop and say so.
- Every joint must already be homed. They never home the machine.
- They switch the task mode themselves (`jog_axis` to manual with teleop on, `mdi_command`
  to MDI), wait for the switch with `WaitComplete`, and then check that the status shows it.
- The machine must be idle: the interpreter idle, `trajectory.inpos` true and
  `trajectory.current_vel` zero. The interpreter state alone is not enough, because LinuxCNC
  can report `INTERP_IDLE` for the whole of some MDI moves. `jog_axis` checks before it
  changes mode or jogs, and `mdi_command` before every command, so nothing is sent on top of
  a running program, a jog or an MDI command that has not finished.
- `jog_axis` repeats these checks on a fresh status right before each jog starts. A machine
  that was put in E-stop, turned off or given a program after the first check gets no
  further jog. The check never holds back a jog stop.

### How `jog_axis` stops

- Jog velocity is in machine units per second. The example jogs at 1 unit per second, with a
  1 unit increment; change the constants at the top of the file to suit the machine.
- It sends the jog stop on every way out of the continuous jog: when its time is up, on
  Ctrl+C or SIGTERM, after an error, and when its output can no longer be written.
- The incremental jog gets a stop when it is interrupted or fails part way. When it completed
  normally and the status shows the axis moved and is standing still, no stop is sent.
- While it waits for an axis to stop it also watches the machine state. After an E-stop the
  velocity in the status keeps its last value, so the example does not wait for it to reach
  zero: it stops with the "machine is not on" message.
- If a stop fails, the example says the axis may still be moving and exits 1.
- A dispatched stop (`RCS_DONE`) is not taken as a stopped axis. After a stop sent on a
  failure or Ctrl+C, or when the wait after the normal stop fails, `jog_axis` reads fresh
  status for up to 2 seconds (plus one `GetStatus` deadline).
  - Three readings in a row with the machine on and velocity zero confirm the stop. So does
    the machine in E-stop, E-stop reset or off.
  - A reading counts only if it was made after LinuxCNC took the stop: the status has the
    stop's `connection_id` and an `echo_serial_number` at or past the stop's
    `linuxcnc_serial`. A frozen task keeps showing its old idle reading, which proves
    nothing.
  - An unspecified state, or a status without the task or trajectory, shows nothing and is
    read again.
  - Without `linuxcnc_serial` and `connection_id` in the stop's answer (a server older than
    1.1) only E-stop, E-stop reset or off confirms.
  - If the stop is not confirmed, the example says the outcome is unknown, that the axis may
    still be moving and to use the E-stop. It keeps the earlier error in the message and
    exits 1, also after Ctrl+C.
- The exit code is 0 after both jogs, 130 after Ctrl+C or SIGTERM once the stop was
  confirmed, and 1 after any error.
- A signal the example does not handle (SIGHUP when the terminal closes, SIGKILL) ends it
  without a stop, and so does losing the network. Keep the E-stop in reach.

### When `mdi_command` says `Done.`

- `mdi_command` reports `Done.` only when the status shows that the command is no longer
  running: the machine still on and idle by the rule above. That is what `Done.` confirms; it
  is not proof that the move reached its target (see the abort case below).
- `RCS_DONE` from `WaitComplete` is not enough even for that: the wait also ends when
  LinuxCNC takes a later command from any client, while the MDI move may still be running.
  So the example then reads the status until the machine is idle by the rule above, and says
  that the result is not confirmed if that does not show within the timeout.
- If the machine is no longer on (an E-stop from another client also ends the wait with
  `RCS_DONE`), it says that the command was stopped and exits non-zero.
- One thing it cannot detect: an abort from another client leaves the machine on and idle
  like a finished command, so the example prints `Done.` although the move ended short of
  its target.
- A wait that runs out (`--wait-timeout`, 60 seconds by default, at most 86400) is reported
  as a timeout and the program exits non-zero; the command itself keeps running.
- In interactive mode a failed command does not end the session, but the exit code at the
  end is non-zero if any command failed.
- Ctrl+C ends the example at once and sends no abort: a command already sent keeps running.
  Whether to abort it is the operator's decision.

### The other examples

`upload_file` never replaces a file: if the name is taken it stops (pick another with
`--filename`). It leaves the uploaded file on the machine and says how to delete it.
`--cleanup` (off by default) deletes it afterwards, by name: if another client replaced the
file under that name after the upload, that client's file is the one deleted, and the
example warns about this before it deletes.

`stream_status` and `hal_query watch` exit 0 on Ctrl+C and non-zero when the stream fails or
the server cancels it. `stream_status` also gives up, and exits non-zero, when no update
arrives for 30 seconds, or for twice `--interval` plus 5 seconds if that is longer.
`--interval` is in milliseconds, from 1 to 60000.

## Safety

These programs move real machines. Test them on the simulator first, keep the hardware E-stop
in reach, and never run untested code on a machine with a workpiece or near people.

## See also

- [Python README](python/README.md)
- [Go README](go/README.md)
- [Node.js README](node/README.md)
- [Rust README](rust/README.md)
