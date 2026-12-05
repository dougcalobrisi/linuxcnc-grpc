"""
The guide programs (examples/guides/*.py), each run as a program against the
mock server: its first output lines, and exit status 0 on SIGTERM.

csv_to_influx.py talks to no gRPC server; it is run against a local HTTP
stand-in for InfluxDB.
"""

import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent import futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import grpc
import pytest

from linuxcnc_pb import hal_pb2, hal_pb2_grpc, linuxcnc_pb2, linuxcnc_pb2_grpc
from test_integration import MockServerFixture

GUIDES_DIR = Path(__file__).parent.parent / "examples" / "guides"
JOB_MONITOR_PATH = GUIDES_DIR / "job_monitor.py"
HAL_LOGGER_PATH = GUIDES_DIR / "hal_logger.py"
CSV_TO_INFLUX_PATH = GUIDES_DIR / "csv_to_influx.py"

OUTPUT_DEADLINE_SECONDS = 15.0
EXIT_DEADLINE_SECONDS = 10.0
# What the mock's GetValue answers for every name.
MOCK_HAL_VALUE_TEXT = "123.456"


class GuideProgram:
    """One guide program as a child process, its output collected in files."""

    def __init__(self, program_path, arguments, working_directory, standard_input=None):
        self.stdout_path = working_directory / "stdout.txt"
        self.stderr_path = working_directory / "stderr.txt"
        self.stdout_file = open(self.stdout_path, "w")
        self.stderr_file = open(self.stderr_path, "w")
        # Files, not pipes: a pipe nobody reads fills up and blocks the program.
        self.process = subprocess.Popen(
            [sys.executable, str(program_path), *arguments],
            stdin=standard_input if standard_input is not None else subprocess.DEVNULL,
            stdout=self.stdout_file,
            stderr=self.stderr_file,
        )

    def stdout_lines(self):
        return self.stdout_path.read_text().splitlines()

    def stderr_text(self):
        return self.stderr_path.read_text()

    def wait_for_lines(self, stream_reader, line_count):
        """The first line_count lines stream_reader returns, or a failure after the deadline."""
        deadline = time.monotonic() + OUTPUT_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            lines = stream_reader()
            if len(lines) >= line_count:
                return lines[:line_count]
            if self.process.poll() is not None:
                break
            time.sleep(0.05)
        pytest.fail(
            f"expected {line_count} lines, exit status {self.process.poll()}\n"
            f"stdout: {self.stdout_path.read_text()}\nstderr: {self.stderr_text()}"
        )

    def wait_for_stdout_lines(self, line_count):
        return self.wait_for_lines(self.stdout_lines, line_count)

    def wait_for_stderr_containing(self, expected_text):
        deadline = time.monotonic() + OUTPUT_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            if expected_text in self.stderr_text():
                return
            time.sleep(0.05)
        pytest.fail(f"{expected_text!r} not in stderr: {self.stderr_text()}")

    def terminate_and_wait(self):
        self.process.send_signal(signal.SIGTERM)
        return self.process.wait(timeout=EXIT_DEADLINE_SECONDS)

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=EXIT_DEADLINE_SECONDS)
        self.stdout_file.close()
        self.stderr_file.close()


@pytest.fixture
def start_program(tmp_path):
    """Start guide programs that are ended and cleaned up after the test."""
    started_programs = []

    def start(program_path, *arguments, standard_input=None):
        working_directory = tmp_path / f"program-{len(started_programs)}"
        working_directory.mkdir()
        program = GuideProgram(program_path, arguments, working_directory, standard_input)
        started_programs.append(program)
        return program

    yield start
    for program in started_programs:
        program.close()


@pytest.fixture(scope="module")
def mock_server():
    with MockServerFixture() as server:
        yield server


@pytest.fixture(scope="module")
def disconnected_mock_server():
    with MockServerFixture(extra_arguments=("--disconnected",)) as server:
        yield server


class RecordingHttpServer:
    """A local HTTP server that records the body of every POST it gets."""

    def __init__(self, response_status=204):
        self.bodies = []
        self.paths = []
        self.headers = []
        recorder = self

        class RecordingHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                recorder.paths.append(self.path)
                recorder.headers.append(dict(self.headers))
                recorder.bodies.append(body.decode())
                self.send_response(response_status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *arguments):
                pass

        self.http_server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        self.http_server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http_server.server_address[1]}"
        self.thread = threading.Thread(target=self.http_server.serve_forever, daemon=True)
        self.thread.start()

    def wait_for_bodies(self, body_count):
        deadline = time.monotonic() + OUTPUT_DEADLINE_SECONDS
        while time.monotonic() < deadline and len(self.bodies) < body_count:
            time.sleep(0.05)
        assert len(self.bodies) >= body_count, self.bodies
        return self.bodies[:body_count]

    def close(self):
        self.http_server.shutdown()
        self.http_server.server_close()
        self.thread.join(timeout=EXIT_DEADLINE_SECONDS)


@pytest.fixture
def recording_http_server():
    server = RecordingHttpServer()
    yield server
    server.close()


@pytest.fixture
def serve_in_process():
    """Serve stand-in servicers on a free local port; stopped after the test."""
    started = []

    def serve(add_servicers):
        executor = futures.ThreadPoolExecutor(max_workers=8)
        server = grpc.server(executor, options=[("grpc.so_reuseport", 0)])
        add_servicers(server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        started.append((server, executor))
        return f"127.0.0.1:{port}"

    yield serve
    for server, executor in started:
        server.stop(grace=0).wait()
        executor.shutdown(wait=True)


class ServerWhoseErrorModeChanges(linuxcnc_pb2_grpc.LinuxCNCServiceServicer):
    """Reports "always" at first, as after a connect in cycle, then "on-demand"."""

    def __init__(self):
        self.server_info_calls = 0
        self.error_stream_opened = threading.Event()
        self.error_stream_closed = threading.Event()
        self.status_stream_closed = threading.Event()

    def GetServerInfo(self, request, context):
        self.server_info_calls += 1
        return linuxcnc_pb2.ServerInfo(
            linuxcnc_connected=True,
            error_channel_mode="always" if self.server_info_calls == 1 else "on-demand",
            server_instance="stand-in", connection_id="stand-in-1",
        )

    def StreamStatus(self, request, context):
        context.add_callback(self.status_stream_closed.set)
        status = linuxcnc_pb2.LinuxCNCStatus(connection_id="stand-in-1")
        status.task.task_state = linuxcnc_pb2.STATE_ON
        status.task.task_mode = linuxcnc_pb2.MODE_MANUAL
        status.task.interp_state = linuxcnc_pb2.INTERP_IDLE
        while not self.status_stream_closed.wait(0.1):
            yield status

    def StreamErrors(self, request, context):
        context.add_callback(self.error_stream_closed.set)
        self.error_stream_opened.set()
        self.error_stream_closed.wait()
        yield from ()


class HalWhosePinsGoAwayOnce(hal_pb2_grpc.HalServiceServicer):
    """A watch that works, then ends INTERNAL; one failed first read; then it works again."""

    FIRST_WATCH_SECONDS = 3.5  # longer than the logger's WATCH_ESTABLISHED_SECONDS

    def __init__(self):
        self.watches_started = 0
        self.values_asked = 0
        self.lock = threading.Lock()

    def GetValue(self, request, context):
        with self.lock:
            self.values_asked += 1
            pins_are_missing = self.values_asked == 2  # the first read after the INTERNAL
        if pins_are_missing:
            return hal_pb2.GetValueResponse(success=False, error="pin not found")
        return hal_pb2.GetValueResponse(success=True, value=hal_pb2.HalValue(float_value=1.5))

    def WatchValues(self, request, context):
        with self.lock:
            self.watches_started += 1
            watch_number = self.watches_started
        closed = threading.Event()
        context.add_callback(closed.set)
        if watch_number == 1:
            closed.wait(self.FIRST_WATCH_SECONDS)
            context.abort(grpc.StatusCode.INTERNAL, "Too many consecutive errors: cannot read")
        closed.wait()
        yield from ()


class TestJobMonitor:
    def test_the_error_stream_is_closed_once_the_server_no_longer_reads_errors_all_the_time(
        self, serve_in_process, start_program
    ):
        servicer = ServerWhoseErrorModeChanges()
        address = serve_in_process(
            lambda server: linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(servicer, server)
        )
        monitor = start_program(JOB_MONITOR_PATH, "--server", address)
        monitor.wait_for_stdout_lines(1)
        assert servicer.error_stream_opened.wait(OUTPUT_DEADLINE_SECONDS)
        # The re-check comes 2 s after the stream opened.
        assert servicer.error_stream_closed.wait(OUTPUT_DEADLINE_SECONDS)
        assert not servicer.status_stream_closed.is_set()
        assert monitor.terminate_and_wait() == 0
        assert len(monitor.stdout_lines()) == 2  # connected, Stopped.

    def test_it_reports_the_connection_and_stops_with_status_0_on_sigterm(
        self, mock_server, start_program
    ):
        monitor = start_program(JOB_MONITOR_PATH, "--server", mock_server.address)
        (first_line,) = monitor.wait_for_stdout_lines(1)
        timestamp, event, message = first_line.split(" ", 2)
        assert event == "connected:"
        assert message == f"Connected to {mock_server.address}: STATE_ON, no program running"
        assert "T" in timestamp

        assert monitor.terminate_and_wait() == 0
        assert monitor.stdout_lines()[-1] == "Stopped."
        assert monitor.stderr_text() == ""

    def test_a_server_waiting_for_linuxcnc_is_reported_once_and_sigterm_still_stops_it(
        self, disconnected_mock_server, start_program
    ):
        monitor = start_program(JOB_MONITOR_PATH, "--server", disconnected_mock_server.address)
        (first_line,) = monitor.wait_for_stdout_lines(1)
        assert first_line.endswith("connection-lost: The server is waiting for LinuxCNC to start")
        # The first retry comes after the base delay; the outage is not reported again.
        time.sleep(1.5)
        assert monitor.terminate_and_wait() == 0
        assert [line.split(" ", 1)[-1] for line in monitor.stdout_lines()] == [
            "connection-lost: The server is waiting for LinuxCNC to start",
            "Stopped.",
        ]

    def test_each_event_is_posted_to_the_webhook(
        self, mock_server, start_program, recording_http_server
    ):
        monitor = start_program(
            JOB_MONITOR_PATH, "--server", mock_server.address,
            "--webhook", recording_http_server.url + "/cnc",
        )
        (first_line,) = monitor.wait_for_stdout_lines(1)
        (body,) = recording_http_server.wait_for_bodies(1)
        payload = json.loads(body)
        assert sorted(payload) == ["event", "message", "time"]
        assert payload["event"] == "connected"
        assert first_line == f"{payload['time']} connected: {payload['message']}"
        assert recording_http_server.paths == ["/cnc"]
        assert monitor.terminate_and_wait() == 0

    def test_a_webhook_that_does_not_answer_holds_up_neither_the_events_nor_the_stop(
        self, mock_server, start_program
    ):
        # A port that accepts the connection and never answers.
        import socket
        silent_listener = socket.socket()
        silent_listener.bind(("127.0.0.1", 0))
        silent_listener.listen(5)
        try:
            monitor = start_program(
                JOB_MONITOR_PATH, "--server", mock_server.address,
                "--webhook", f"http://127.0.0.1:{silent_listener.getsockname()[1]}/",
            )
            monitor.wait_for_stdout_lines(1)
            stop_sent_at = time.monotonic()
            assert monitor.terminate_and_wait() == 0
            # Bounded by the webhook timeout (5 s), not open-ended.
            assert time.monotonic() - stop_sent_at < 8
            assert monitor.stdout_lines()[-1] == "Stopped."
        finally:
            silent_listener.close()

    @pytest.mark.parametrize("webhook_url", ["hooks.example.com/cnc", "ftp://example.com/x", ""])
    def test_a_bad_webhook_url_is_refused_at_start(self, start_program, webhook_url):
        monitor = start_program(JOB_MONITOR_PATH, "--webhook", webhook_url)
        assert monitor.process.wait(timeout=EXIT_DEADLINE_SECONDS) == 2
        assert "--webhook" in monitor.stderr_text()
        assert monitor.stdout_lines() == []

    def test_a_server_without_getserverinfo_ends_it_with_a_clear_message(
        self, serve_in_process, start_program
    ):
        # A gRPC server with no service answers every RPC UNIMPLEMENTED, as a
        # 1.0 server answers GetServerInfo.
        address = serve_in_process(lambda server: None)
        monitor = start_program(JOB_MONITOR_PATH, "--server", address)
        assert monitor.process.wait(timeout=EXIT_DEADLINE_SECONDS) == 1
        assert "needs a linuxcnc-grpc server 1.1 or newer" in monitor.stderr_text()
        assert monitor.stdout_lines() == []


class TestHalLogger:
    def test_it_writes_the_header_and_first_values_and_stops_with_status_0_on_sigterm(
        self, mock_server, start_program
    ):
        logger = start_program(
            HAL_LOGGER_PATH, "--server", mock_server.address,
            "-p", "spindle.0.speed-out", "-p", "axis.x.pos-cmd",
        )
        header, first_row, second_row = logger.wait_for_stdout_lines(3)
        assert header == "timestamp,name,value"
        assert first_row.split(",")[1:] == ["spindle.0.speed-out", MOCK_HAL_VALUE_TEXT]
        assert second_row.split(",")[1:] == ["axis.x.pos-cmd", MOCK_HAL_VALUE_TEXT]
        logger.wait_for_stderr_containing("Watching 2 HAL items every 100 ms")

        assert logger.terminate_and_wait() == 0
        assert len(logger.stdout_lines()) == 3  # the mock's values never change
        assert logger.stderr_text().rstrip().endswith("Stopped")

    def test_after_a_good_watch_every_failure_is_retried(self, serve_in_process, start_program):
        servicer = HalWhosePinsGoAwayOnce()
        address = serve_in_process(
            lambda server: hal_pb2_grpc.add_HalServiceServicer_to_server(servicer, server)
        )
        logger = start_program(HAL_LOGGER_PATH, "--server", address, "-p", "spindle.0.speed-out")
        # The header, the first watch's row, and the row of the watch after the two failures.
        lines = logger.wait_for_stdout_lines(3)
        assert [line.split(",", 1)[1] for line in lines[1:]] == ["spindle.0.speed-out,1.5"] * 2
        stderr_text = logger.stderr_text()
        assert "No watch: INTERNAL: Too many consecutive errors" in stderr_text
        assert "No watch: Cannot read 'spindle.0.speed-out': pin not found" in stderr_text
        assert "Giving up" not in stderr_text
        assert logger.terminate_and_wait() == 0

    def test_a_first_read_that_fails_before_any_watch_ends_it_with_status_1(
        self, serve_in_process, start_program
    ):
        class HalWithoutThePin(hal_pb2_grpc.HalServiceServicer):
            def GetValue(self, request, context):
                return hal_pb2.GetValueResponse(success=False, error="pin not found")

            def WatchValues(self, request, context):
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Cannot watch")
                yield from ()

        address = serve_in_process(
            lambda server: hal_pb2_grpc.add_HalServiceServicer_to_server(HalWithoutThePin(), server)
        )
        logger = start_program(HAL_LOGGER_PATH, "--server", address, "-p", "no.such.pin")
        assert logger.process.wait(timeout=EXIT_DEADLINE_SECONDS) == 1
        assert "Giving up: Cannot read 'no.such.pin': pin not found" in logger.stderr_text()
        assert logger.stdout_lines() == ["timestamp,name,value"]

    def test_a_pattern_is_resolved_to_names(self, mock_server, start_program):
        logger = start_program(
            HAL_LOGGER_PATH, "--server", mock_server.address, "--pattern", "spindle.0.*",
        )
        header, first_row = logger.wait_for_stdout_lines(2)
        assert first_row.split(",")[1:] == ["spindle.0.speed-out", MOCK_HAL_VALUE_TEXT]
        assert logger.terminate_and_wait() == 0

    def test_a_name_that_does_not_exist_ends_it_with_status_1_before_any_watch(
        self, mock_server, start_program
    ):
        logger = start_program(
            HAL_LOGGER_PATH, "--server", mock_server.address, "-p", "no.such.pin",
        )
        assert logger.process.wait(timeout=EXIT_DEADLINE_SECONDS) == 1
        assert "Giving up: INVALID_ARGUMENT: Cannot watch 'no.such.pin'" in logger.stderr_text()

    def test_the_prometheus_endpoint_shows_values_and_connected_together(
        self, mock_server, start_program
    ):
        import socket
        import urllib.request
        with socket.socket() as free_port_finder:
            free_port_finder.bind(("127.0.0.1", 0))
            prometheus_port = free_port_finder.getsockname()[1]
        logger = start_program(
            HAL_LOGGER_PATH, "--server", mock_server.address,
            "-p", "spindle.0.speed-out", "--prometheus-port", str(prometheus_port),
        )
        logger.wait_for_stderr_containing("Watching 1 HAL items")
        with urllib.request.urlopen(
            f"http://127.0.0.1:{prometheus_port}/metrics", timeout=5
        ) as response:
            metrics_text = response.read().decode()
        assert 'linuxcnc_hal_value{name="spindle.0.speed-out"} 123.456' in metrics_text
        assert "linuxcnc_hal_logger_connected 1" in metrics_text
        assert logger.terminate_and_wait() == 0


def load_guide_module(program_path):
    specification = importlib.util.spec_from_file_location(
        f"guide_{program_path.stem}", program_path
    )
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


class TestHalLoggerLatestValues:
    """The values and the connected gauge the Prometheus endpoint serves."""

    @pytest.fixture
    def hal_logger(self):
        return load_guide_module(HAL_LOGGER_PATH)

    def test_nothing_is_connected_before_the_first_values(self, hal_logger):
        latest = hal_logger.LatestValues()
        assert "linuxcnc_hal_logger_connected 0" in latest.prometheus_text()
        assert latest.disconnect() == 0.0

    def test_connect_publishes_values_and_the_gauge_in_one_step(self, hal_logger):
        latest = hal_logger.LatestValues()
        latest.connect({"spindle.0.at-speed": "1", "motion.current-vel": "nan", "port.0": ""})
        metrics_text = latest.prometheus_text()
        assert 'linuxcnc_hal_value{name="spindle.0.at-speed"} 1.0' in metrics_text
        assert 'linuxcnc_hal_value{name="motion.current-vel"} NaN' in metrics_text
        assert "port.0" not in metrics_text
        assert "linuxcnc_hal_logger_connected 1" in metrics_text

    def test_disconnect_drops_the_values(self, hal_logger):
        latest = hal_logger.LatestValues()
        latest.connect({"spindle.0.speed-out": "12000.0"})
        assert latest.disconnect() >= 0.0
        assert "linuxcnc_hal_logger_connected 0" in latest.prometheus_text()
        assert "linuxcnc_hal_value{" not in latest.prometheus_text()

    def test_value_to_text(self, hal_logger):
        hal_pb2 = hal_logger.hal_pb2
        assert hal_logger.value_to_text(hal_pb2.HalValue(bit_value=True)) == "1"
        assert hal_logger.value_to_text(hal_pb2.HalValue(bit_value=False)) == "0"
        assert hal_logger.value_to_text(hal_pb2.HalValue(float_value=0.1)) == "0.1"
        assert hal_logger.value_to_text(hal_pb2.HalValue(float_value=float("nan"))) == "nan"
        assert hal_logger.value_to_text(hal_pb2.HalValue(s32_value=-5)) == "-5"
        assert hal_logger.value_to_text(hal_pb2.HalValue(u64_value=2**63)) == str(2**63)
        assert hal_logger.value_to_text(hal_pb2.HalValue()) == ""


INFLUX_CSV = (
    "timestamp,name,value\n"
    "2026-12-04T14:02:15.733+00:00,spindle.0.speed-out,12000.0\n"
    "2026-12-04T14:02:15.800+00:00,spindle.0.at-speed,1\n"
    "2026-12-04T14:02:15.900+00:00,motion.current-vel,nan\n"
    "2026-12-04T14:02:16.000+00:00,port.0,\n"
)


class TestCsvToInflux:
    def run_script(self, start_program, tmp_path, environment_changes, monkeypatch):
        for name in ("INFLUX_URL", "INFLUX_ORG", "INFLUX_BUCKET", "INFLUX_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        for name, value in environment_changes.items():
            monkeypatch.setenv(name, value)
        csv_path = tmp_path / "input.csv"
        csv_path.write_text(INFLUX_CSV)
        with open(csv_path) as csv_file:
            script = start_program(CSV_TO_INFLUX_PATH, standard_input=csv_file)
            exit_status = script.process.wait(timeout=EXIT_DEADLINE_SECONDS)
        return script, exit_status

    def test_each_row_with_a_finite_value_is_written(
        self, start_program, tmp_path, recording_http_server, monkeypatch
    ):
        script, exit_status = self.run_script(start_program, tmp_path, {
            "INFLUX_URL": recording_http_server.url, "INFLUX_ORG": "shop",
            "INFLUX_BUCKET": "hal", "INFLUX_TOKEN": "secret-token",
        }, monkeypatch)
        assert exit_status == 0, script.stderr_text()
        assert recording_http_server.bodies == [
            "hal,name=spindle.0.speed-out value=12000.0 1796392935733",
            "hal,name=spindle.0.at-speed value=1.0 1796392935800",
        ]
        assert recording_http_server.paths[0] == "/api/v2/write?org=shop&bucket=hal&precision=ms"
        assert recording_http_server.headers[0]["Authorization"] == "Token secret-token"

    def test_a_server_that_cannot_be_reached_is_reported_and_the_script_goes_on(
        self, start_program, tmp_path, monkeypatch
    ):
        import socket
        with socket.socket() as free_port_finder:
            free_port_finder.bind(("127.0.0.1", 0))
            closed_port = free_port_finder.getsockname()[1]
        script, exit_status = self.run_script(start_program, tmp_path, {
            "INFLUX_URL": f"http://127.0.0.1:{closed_port}", "INFLUX_ORG": "shop",
            "INFLUX_BUCKET": "hal", "INFLUX_TOKEN": "secret-token",
        }, monkeypatch)
        assert exit_status == 0
        assert script.stderr_text().count("InfluxDB write failed") == 2

    def test_a_missing_variable_is_named(self, start_program, tmp_path, monkeypatch):
        script, exit_status = self.run_script(
            start_program, tmp_path, {"INFLUX_URL": "http://127.0.0.1:8086"}, monkeypatch
        )
        assert exit_status == 2
        assert "INFLUX_ORG, INFLUX_BUCKET, INFLUX_TOKEN" in script.stderr_text()

    def test_line_protocol(self):
        csv_to_influx = load_guide_module(CSV_TO_INFLUX_PATH)
        assert csv_to_influx.to_line_protocol(
            "2026-12-04T14:02:15.733+00:00", "my pin,a=b", "0"
        ) == r"hal,name=my\ pin\,a\=b value=0.0 1796392935733"
        assert csv_to_influx.to_line_protocol("2026-12-04T14:02:15.733+00:00", "pin", "") is None
        assert csv_to_influx.to_line_protocol("2026-12-04T14:02:15.733+00:00", "pin", "inf") is None
