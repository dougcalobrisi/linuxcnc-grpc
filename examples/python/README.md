# Python examples

Example Python clients demonstrating how to connect to and use the LinuxCNC gRPC server.

## Prerequisites

1. LinuxCNC running with the gRPC server started:
   ```bash
   ~/linuxcnc-grpc-venv/bin/linuxcnc-grpc --host 127.0.0.1 --port 50051
   ```
   Installing it is in [Server setup](https://doug.sh/docs/linuxcnc-grpc/get-started/server-setup/).
   The server has no authentication or TLS, so keep it on `127.0.0.1` and run
   the examples on the CNC machine, or from another computer through an SSH
   tunnel (`ssh -N -L 127.0.0.1:50051:127.0.0.1:50051 user@cnc-machine`; the examples
   then connect to `localhost:50051`). See
   [Security considerations](https://doug.sh/docs/linuxcnc-grpc/server/#security-considerations).

2. Install the package, or this checkout in editable mode, in a virtual environment
   (Debian 12 and newer refuse a `pip install` outside one):
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   pip install linuxcnc-grpc
   # or, for this checkout in editable mode:
   # pip install -e ../..
   ```
   The commands below assume the environment is active.

## Examples

| Example | Description |
|---------|-------------|
| `get_status.py` | Reads the machine status once and prints it |
| `stream_status.py` | Streams live status updates for a display |
| `jog_axis.py` | Jogs X by an increment, then Y continuously (moves the machine) |
| `mdi_command.py` | Runs MDI G-code, one command or an interactive session (moves the machine) |
| `hal_query.py` | Queries HAL pins, signals, parameters and components, or watches values |
| `upload_file.py` | Upload a G-code file and list files; delete it only with `--cleanup` |

## What the motion examples do and do not do

`jog_axis` and `mdi_command` never reset E-stop, power the machine on or home it, and they stop
with a message unless the machine is on, homed and idle. The full behavior is in the
[examples README](../README.md#what-the-motion-examples-do-and-do-not-do).

## Running the examples

```bash
# Basic status
python get_status.py

# Stream status updates
python stream_status.py --interval 100

# Jog demo (moves the machine!)
python jog_axis.py

# MDI commands
python mdi_command.py "G0 X10 Y10"
python mdi_command.py --interactive

# HAL queries
python hal_query.py pins "axis.*"
python hal_query.py signals
python hal_query.py components
python hal_query.py watch spindle.0.speed-out axis.x.pos-cmd

# Upload a sample G-code file, list files, then delete it by name (see ../README.md)
python upload_file.py --cleanup
```

## Connection options

All examples support `--host` and `--port` options:

```bash
python get_status.py --host localhost --port 50051
```

Use a LAN address only for a server bound to one on a trusted, isolated network.

## Safety

These programs move real machines: read the
[safety note](../README.md#safety) before you run them.
