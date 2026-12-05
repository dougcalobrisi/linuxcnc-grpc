# Guide programs

Python programs that go with two guides of the documentation. They are complete programs, not
part of the six examples that exist in all four languages (see [../README.md](../README.md)).
Both read only and send no commands.

| Program | What it does | Guide |
|---------|--------------|-------|
| `job_monitor.py` | Reports job events (start, pause, finish, E-stop, lost connection) and can POST them to a webhook | [Monitor a job and send alerts](https://doug.sh/docs/linuxcnc-grpc/guides/job-monitor/) |
| `hal_logger.py` | Writes HAL values to CSV as they change and can serve them to Prometheus | [Log HAL values to CSV and Prometheus](https://doug.sh/docs/linuxcnc-grpc/guides/hal-logging/) |
| `csv_to_influx.py` | Writes `hal_logger.py`'s CSV, read from standard input, to InfluxDB 2 | the same guide |

## Run them

Start the server on the LinuxCNC machine, bound to `127.0.0.1`
([Server setup](https://doug.sh/docs/linuxcnc-grpc/get-started/server-setup/)). On the computer
that runs the program:

```bash
python3 -m venv venv
source venv/bin/activate
pip install linuxcnc-grpc
python job_monitor.py --server localhost:50051
python hal_logger.py --server localhost:50051 -p spindle.0.speed-out --output run.csv
```

`job_monitor.py` needs a server of version 1.1 or newer. `hal_logger.py` and `csv_to_influx.py`
need Python 3.10 or newer. Each program lists its options with `--help`.

## From another computer

The server has no authentication or TLS: anyone who reaches its port can send any command. To
run a program on another computer, keep the server on `127.0.0.1` and open an SSH tunnel:

```bash
ssh -N -L 127.0.0.1:50051:127.0.0.1:50051 user@cnc-machine
```

Anyone with a login on either computer can still reach the forwarded port. See
[Security considerations](https://doug.sh/docs/linuxcnc-grpc/server/#security-considerations).

## Tests

`tests/test_guide_programs.py` runs each program against the mock server, and
`tests/test_job_monitor_tracker.py` feeds the job monitor's tracker made-up statuses. Run them
with `make test` from the repository root.
