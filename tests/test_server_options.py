"""Server-level gRPC options."""

import logging
import signal
import socket
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

from linuxcnc_grpc.call_budget import worker_budget


def test_receive_limit_leaves_headroom_above_upload_cap():
    """A near-limit upload must reach UploadFile's size check, not die in the transport."""
    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server
        from linuxcnc_grpc.linuxcnc_service import MAX_UPLOAD_SIZE

        # Build the server for real, capturing what is handed to grpc.server().
        with patch.object(server.grpc, "server") as grpc_server_factory, \
                patch.object(server, "LinuxCNCServiceServicer"), \
                patch.object(server, "HalServiceServicer"):
            server.create_server(host="127.0.0.1", port=0)

    grpc_server_factory.assert_called_once()
    options_passed_to_grpc = dict(grpc_server_factory.call_args.kwargs["options"])
    receive_limit_bytes = options_passed_to_grpc["grpc.max_receive_message_length"]

    assert receive_limit_bytes == server.MAX_RECEIVE_MESSAGE_BYTES
    assert receive_limit_bytes >= MAX_UPLOAD_SIZE + 64 * 1024


def test_status_read_timeout_option_values():
    import argparse

    import pytest

    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server

    assert server.parse_status_read_timeout("0.25") == 0.25
    assert server.parse_status_read_timeout("0.01") == 0.01
    assert server.parse_status_read_timeout("3600") == 3600.0
    assert server.parse_status_read_timeout("off") is None
    assert server.parse_status_read_timeout("OFF") is None
    for bad_value in ("0", "-1", "nan", "inf", "ten", "0.009", "3600.5", "1e300", "1e-7"):
        with pytest.raises(argparse.ArgumentTypeError):
            server.parse_status_read_timeout(bad_value)


def test_status_read_timeout_reaches_the_servicer():
    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server

        for timeout in (0.1, 0.5, None):
            with patch.object(server.grpc, "server"), \
                    patch.object(server, "LinuxCNCServiceServicer") as servicer_class, \
                    patch.object(server, "HalServiceServicer"):
                server.create_server(host="127.0.0.1", port=0, status_read_timeout=timeout)
            assert servicer_class.call_args.kwargs["status_read_timeout"] == timeout
        with patch.object(server.grpc, "server"), \
                patch.object(server, "LinuxCNCServiceServicer") as servicer_class, \
                patch.object(server, "HalServiceServicer"):
            server.create_server(host="127.0.0.1", port=0)
        assert servicer_class.call_args.kwargs["status_read_timeout"] == 0.1


def test_status_read_timeout_outside_the_range_is_refused_everywhere():
    import pytest

    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server

        for bad_value in (0.0, 0.001, 3601.0, 1e300, float("nan"), -1.0, True, "0.5"):
            with patch.object(server.grpc, "server") as grpc_server_factory, \
                    patch.object(server, "LinuxCNCServiceServicer") as servicer_class, \
                    patch.object(server, "HalServiceServicer"):
                with pytest.raises(ValueError, match="status read timeout"):
                    server.create_server(host="127.0.0.1", port=0, status_read_timeout=bad_value)
                # Refused before anything was built.
                servicer_class.assert_not_called()
                grpc_server_factory.assert_not_called()
            with pytest.raises(ValueError, match="status read timeout"):
                server.serve(host="127.0.0.1", port=0, status_read_timeout=bad_value)


def test_the_servicer_refuses_a_timeout_outside_the_range():
    import pytest

    from linuxcnc_grpc import nml_file

    assert nml_file.checked_status_read_timeout(None) is None
    assert nml_file.checked_status_read_timeout(1) == 1.0
    for bad_value in (0.005, 4000, float("inf")):
        with pytest.raises(ValueError, match="from 0.01 to 3600 seconds"):
            nml_file.checked_status_read_timeout(bad_value)
# =============================================================================
# WebSocket bridge options
# =============================================================================


@pytest.fixture
def server_module():
    """`linuxcnc_grpc.server`, imported with stand-ins for `linuxcnc` and `hal`."""
    with patch.dict(sys.modules, {"linuxcnc": MagicMock(), "hal": MagicMock()}):
        from linuxcnc_grpc import server

        yield server


class ServeRun:
    """
    Runs `serve()` with the gRPC server and the bridge replaced by mocks, and
    a shutdown signal delivered on the first wait. Records the order of the
    start and stop calls in `events`.
    """

    def __init__(self, server_module):
        self.server_module = server_module
        self.events = []
        self.grpc_server = MagicMock(name="grpc_server")
        self.grpc_server.start.side_effect = lambda: self.events.append("server.start")
        self.grpc_server.stop.side_effect = self._stop_grpc_server
        # What create_server() records: the port the server really listens on.
        self.grpc_server.bound_port = 54321
        # And the workers it was built with, which the bridge's limits follow.
        self.grpc_server.max_workers = server_module.DEFAULT_MAX_WORKERS
        self.grpc_server.worker_budget = worker_budget(
            server_module.DEFAULT_MAX_WORKERS
        )
        self.bridge = MagicMock(name="bridge")
        self.bridge.bind.side_effect = lambda: self.events.append("bridge.bind")
        self.bridge.start.side_effect = lambda: self.events.append("bridge.start")
        self.bridge.close.side_effect = lambda: self.events.append("bridge.close")
        self.bridge_class = MagicMock(name="WebSocketBridge", return_value=self.bridge)
        self.installed_signal_handlers = {}
        self.signal_registrations = []

    def _stop_grpc_server(self, grace):
        self.events.append("server.stop")
        return MagicMock(name="stop_event")

    def _record_signal_handler(self, signal_number, handler):
        self.signal_registrations.append((signal_number, handler))
        previous_handler = self.installed_signal_handlers.get(signal_number, "handler-before-serve")
        self.installed_signal_handlers[signal_number] = handler
        return previous_handler

    def _deliver_shutdown_signal(self, seconds):
        self.installed_signal_handlers[signal.SIGTERM](signal.SIGTERM, None)

    def run(self, **serve_options):
        server = self.server_module
        with patch.object(server, "create_server", return_value=self.grpc_server) as create_server, \
                patch.object(
                    server, "_load_websocket_bridge_class", return_value=self.bridge_class
                ) as load_bridge_class, \
                patch.object(server.signal, "signal", side_effect=self._record_signal_handler), \
                patch.object(server.time, "sleep", side_effect=self._deliver_shutdown_signal):
            self.create_server = create_server
            self.load_bridge_class = load_bridge_class
            server.serve(**serve_options)


def test_websocket_flags_are_parsed_and_passed_to_serve(server_module):
    command_line = [
        "linuxcnc-grpc",
        "--websocket-port", "8080",
        "--websocket-host", "127.0.0.1",
        "--websocket-origin", "http://panel.example:3000",
        "--websocket-origin", "http://other.example",
    ]
    with patch.object(sys, "argv", command_line), \
            patch.object(server_module, "serve") as serve:
        server_module.main()

    serve_options = serve.call_args.kwargs
    assert serve_options["websocket_port"] == 8080
    assert serve_options["websocket_host"] == "127.0.0.1"
    assert serve_options["websocket_origins"] == [
        "http://panel.example:3000",
        "http://other.example",
    ]


def test_websocket_is_off_unless_the_port_flag_is_given(server_module):
    with patch.object(sys, "argv", ["linuxcnc-grpc"]), \
            patch.object(server_module, "serve") as serve:
        server_module.main()

    serve_options = serve.call_args.kwargs
    assert serve_options["websocket_port"] is None
    assert serve_options["websocket_host"] is None
    assert serve_options["websocket_origins"] is None


def test_no_bridge_is_created_without_a_websocket_port(server_module):
    serve_run = ServeRun(server_module)

    serve_run.run(host="127.0.0.1", port=50051)

    serve_run.load_bridge_class.assert_not_called()
    serve_run.bridge_class.assert_not_called()
    assert serve_run.events == ["server.start", "server.stop"]


def test_bridge_starts_after_the_server_and_closes_before_it_stops(server_module):
    """
    Its port is bound before the gRPC server starts (a port that cannot be
    had must end serve() before anything was served); it accepts only after.
    """
    serve_run = ServeRun(server_module)

    serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "server.start", "bridge.start", "bridge.close", "server.stop"]


def test_bridge_gets_the_loopback_target_when_the_server_listens_everywhere(server_module):
    serve_run = ServeRun(server_module)

    serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    bridge_options = serve_run.bridge_class.call_args.kwargs
    assert bridge_options["grpc_target"] == "127.0.0.1:50051"
    # --websocket-host defaults to --host.
    assert bridge_options["host"] == "0.0.0.0"
    assert bridge_options["port"] == 8080
    assert bridge_options["allowed_origins"] is None
    assert bridge_options["max_message_bytes"] == (
        server_module.MAX_RECEIVE_MESSAGE_BYTES + server_module.WEBSOCKET_ENVELOPE_BYTES
    )


def test_bridge_gets_the_servers_own_address_when_it_is_specific(server_module):
    serve_run = ServeRun(server_module)

    serve_run.run(
        host="192.168.1.50",
        port=50052,
        websocket_port=8080,
        websocket_host="127.0.0.1",
        websocket_origins=["http://panel.example:3000"],
    )

    bridge_options = serve_run.bridge_class.call_args.kwargs
    assert bridge_options["grpc_target"] == "192.168.1.50:50052"
    assert bridge_options["host"] == "127.0.0.1"
    assert bridge_options["allowed_origins"] == ["http://panel.example:3000"]


@pytest.mark.parametrize(
    "host, expected_target",
    [
        ("0.0.0.0", "127.0.0.1:50051"),
        ("[::]", "127.0.0.1:50051"),
        ("127.0.0.1", "127.0.0.1:50051"),
        ("192.168.1.50", "192.168.1.50:50051"),
        ("localhost", "localhost:50051"),
        ("[::1]", "[::1]:50051"),
        ("::1", "[::1]:50051"),
    ],
)
def test_websocket_grpc_target(host, expected_target):
    from linuxcnc_grpc import websocket_bridge

    assert websocket_bridge.websocket_grpc_target(host, 50051) == expected_target


@pytest.mark.parametrize("host", ["0.0.0.0", "[::]"])
def test_every_interface_host_is_one_a_grpc_server_can_bind(host):
    """The hosts the bridge reaches through 127.0.0.1 are ones a server can listen on."""
    from concurrent import futures

    import grpc

    from linuxcnc_grpc import websocket_bridge

    assert host in websocket_bridge.ALL_INTERFACES_HOSTS
    assert websocket_bridge.ALL_INTERFACES_HOSTS == ("0.0.0.0", "[::]")
    worker_threads = futures.ThreadPoolExecutor(max_workers=1)
    grpc_server = grpc.server(worker_threads)
    try:
        try:
            bound_port = grpc_server.add_insecure_port(f"{host}:0")
        except RuntimeError:
            if host == "[::]":
                pytest.skip("this machine has no IPv6")
            raise
        assert bound_port > 0
    finally:
        worker_threads.shutdown(wait=False)


def test_hosts_grpc_cannot_bind_are_not_treated_as_every_interface():
    """
    create_server binds "<host>:<port>", and gRPC refuses ":<port>" and
    ":::<port>", so no server listens under the names "" and "::" and the
    bridge has no target to work out for them. Only "" is tried here: gRPC
    takes ":::<port>" for a host name and looks it up, which took 10 s
    before it failed where this was measured.
    """
    from concurrent import futures

    import grpc

    from linuxcnc_grpc import websocket_bridge

    assert "" not in websocket_bridge.ALL_INTERFACES_HOSTS
    assert "::" not in websocket_bridge.ALL_INTERFACES_HOSTS
    worker_threads = futures.ThreadPoolExecutor(max_workers=1)
    grpc_server = grpc.server(worker_threads)
    try:
        with pytest.raises(RuntimeError):
            grpc_server.add_insecure_port(":0")
    finally:
        worker_threads.shutdown(wait=False)


def test_bridge_sizes_agree_with_the_server(server_module):
    from linuxcnc_grpc import websocket_bridge

    assert server_module.WEBSOCKET_ENVELOPE_BYTES == websocket_bridge.WEBSOCKET_ENVELOPE_BYTES
    assert websocket_bridge.DEFAULT_MAX_MESSAGE_BYTES == (
        server_module.MAX_RECEIVE_MESSAGE_BYTES + server_module.WEBSOCKET_ENVELOPE_BYTES
    )


def test_missing_websockets_package_names_the_extra_and_starts_nothing(server_module):
    websockets_not_installed = {
        "websockets": None,
        "websockets.sync": None,
        "websockets.sync.server": None,
    }
    with patch.dict(sys.modules, websockets_not_installed), \
            patch.object(server_module, "create_server") as create_server:
        with pytest.raises(RuntimeError) as error:
            server_module.serve(host="127.0.0.1", port=50051, websocket_port=8080)

    assert "linuxcnc-grpc[websocket]" in str(error.value)
    create_server.assert_not_called()


def test_missing_websockets_package_exits_with_the_message(server_module, caplog):
    websockets_not_installed = {
        "websockets": None,
        "websockets.sync": None,
        "websockets.sync.server": None,
    }
    with patch.dict(sys.modules, websockets_not_installed), \
            patch.object(sys, "argv", ["linuxcnc-grpc", "--websocket-port", "8080"]), \
            patch.object(server_module, "create_server") as create_server, \
            caplog.at_level("ERROR", logger=server_module.logger.name):
        with pytest.raises(SystemExit) as exit_request:
            server_module.main()

    assert exit_request.value.code == 1
    assert "linuxcnc-grpc[websocket]" in caplog.text
    create_server.assert_not_called()


def test_websocket_bridge_class_loads_when_the_package_is_installed(server_module):
    from linuxcnc_grpc.websocket_bridge import WebSocketBridge

    assert server_module._load_websocket_bridge_class() is WebSocketBridge


def test_bridge_forwards_to_the_port_the_server_chose_when_port_is_0(server_module):
    serve_run = ServeRun(server_module)

    serve_run.run(host="0.0.0.0", port=0, websocket_port=8080)

    assert serve_run.bridge_class.call_args.kwargs["grpc_target"] == "127.0.0.1:54321"


def test_create_server_records_the_port_it_bound(server_module):
    with patch.object(server_module, "LinuxCNCServiceServicer"), \
            patch.object(server_module, "HalServiceServicer"):
        server = server_module.create_server(host="127.0.0.1", port=0)
    try:
        assert 0 < server.bound_port < 65536
        # Really bound: nothing else can take it.
        with pytest.raises(OSError):
            with socket.socket() as second_socket:
                second_socket.bind(("127.0.0.1", server.bound_port))
    finally:
        server.stop(grace=0).wait()


def test_bridge_limits_come_from_the_server_that_was_built(server_module):
    """serve() gives the bridge a share of the worker budget of the server it built."""
    import inspect

    create_server_parameters = inspect.signature(server_module.create_server).parameters
    assert create_server_parameters["max_workers"].default == server_module.DEFAULT_MAX_WORKERS
    default_budget = worker_budget(server_module.DEFAULT_MAX_WORKERS)
    assert default_budget.long_lived_calls == 26
    # Half of the server's streams and WaitComplete calls, so native gRPC
    # clients keep the other half, and 3 short calls.
    assert server_module.websocket_call_limits(
        default_budget, server_module.DEFAULT_MAX_WORKERS
    ) == (13, 3)

    serve_run = ServeRun(server_module)
    serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    # serve() builds the server with the default number of workers and gives
    # the bridge the numbers that go with it.
    assert "max_workers" not in serve_run.create_server.call_args.kwargs
    assert len(serve_run.create_server.call_args.args) == 2
    assert serve_run.bridge_class.call_args.kwargs["max_long_running_calls"] == 13
    assert serve_run.bridge_class.call_args.kwargs["max_short_calls"] == 3
    # A bridge built without the numbers (as the tests build theirs) has the
    # same ones.
    from linuxcnc_grpc import websocket_bridge

    assert websocket_bridge.DEFAULT_MAX_LONG_RUNNING_CALLS == 13
    assert websocket_bridge.DEFAULT_MAX_SHORT_CALLS == 3


def test_bridge_limits_follow_the_budget_recorded_on_the_server(server_module):
    """Not the default's numbers: what create_server recorded for its own worker count."""
    serve_run = ServeRun(server_module)
    serve_run.grpc_server.max_workers = 10
    serve_run.grpc_server.worker_budget = worker_budget(10)
    serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.bridge_class.call_args.kwargs["max_long_running_calls"] == 2
    assert serve_run.bridge_class.call_args.kwargs["max_short_calls"] == 3


def test_create_server_records_its_worker_budget(server_module):
    with patch.object(server_module, "LinuxCNCServiceServicer"), \
            patch.object(server_module, "HalServiceServicer"):
        server = server_module.create_server(host="127.0.0.1", port=0, max_workers=10)
    try:
        assert server.max_workers == 10
        assert server.worker_budget == worker_budget(10) == (4, 4, 5, 3)
    finally:
        server.stop(grace=0).wait()


@pytest.mark.parametrize(
    "max_workers, expected_limits",
    [(2, (0, 1)), (3, (1, 1)), (4, (1, 1)), (6, (1, 2)), (8, (1, 3)), (10, (2, 3)),
     (12, (3, 3)), (32, (13, 3)), (64, (29, 3))],
)
def test_bridge_limits_for_each_worker_count(server_module, max_workers, expected_limits):
    assert (
        tuple(server_module.websocket_call_limits(worker_budget(max_workers), max_workers))
        == expected_limits
    )


@pytest.mark.parametrize("max_workers", range(2, 65))
def test_bridge_limits_fit_the_servers_pools(server_module, max_workers):
    """
    The bridge's long-running calls are a share of the server's, and with its
    short calls and the server's health watchers they leave a general worker
    thread free.
    """
    budget = worker_budget(max_workers)
    limits = server_module.websocket_call_limits(budget, max_workers)
    assert 0 <= limits.long_running_calls <= budget.long_lived_calls
    assert 1 <= limits.short_calls <= 3
    assert (
        limits.long_running_calls + limits.short_calls + budget.health_watchers
        <= max_workers - 1
    )
    # Native clients keep a share of the streams whenever there are two.
    if budget.long_lived_calls >= 2:
        assert limits.long_running_calls < budget.long_lived_calls


@pytest.mark.parametrize("max_workers", [1, 0])
def test_bridge_limits_refuse_a_server_without_room_for_one_short_call(
    server_module, max_workers
):
    with pytest.raises(ValueError, match="at least 2 worker threads"):
        server_module.websocket_call_limits(worker_budget(max_workers), max_workers)


def test_mock_server_wires_its_bridge_as_the_real_server_does(server_module):
    """The bridge in front of the mock gets the numbers the real server gives its bridge."""
    import mock_server

    assert mock_server.MOCK_GRPC_WORKERS == server_module.DEFAULT_MAX_WORKERS
    assert mock_server.MOCK_MAX_RECEIVE_MESSAGE_BYTES == server_module.MAX_RECEIVE_MESSAGE_BYTES
    assert (
        mock_server.MOCK_WEBSOCKET_LONG_RUNNING_CALLS, mock_server.MOCK_WEBSOCKET_SHORT_CALLS
    ) == server_module.websocket_call_limits(
        worker_budget(server_module.DEFAULT_MAX_WORKERS), server_module.DEFAULT_MAX_WORKERS
    )


INVALID_WEBSOCKET_OPTIONS = [
    pytest.param(dict(websocket_port=-1), "--websocket-port", id="port-negative"),
    pytest.param(dict(websocket_port=65536), "--websocket-port", id="port-too-large"),
    pytest.param(dict(websocket_port=50051), "--port", id="same-port-as-grpc"),
    pytest.param(dict(websocket_host="127.0.0.1"), "--websocket-host", id="host-without-port"),
    pytest.param(
        dict(websocket_origins=["http://panel.example"]),
        "--websocket-origin",
        id="origin-without-port",
    ),
    *[
        pytest.param(
            dict(websocket_port=8080, websocket_origins=[bad_origin]),
            "scheme://host",
            id=f"origin-{bad_origin}",
        )
        for bad_origin in (
            "panel.example",
            "panel.example:3000",
            "http://panel.example/",
            "http://panel.example:3000/index.html",
            "http://panel.example?x=1",
            "http://Panel.Example",
            "http://panel.example:80",
            "https://panel.example:443",
            "http://user@panel.example",
            "http://panel.example:port",
            " http://panel.example",
            "http://",
            "*",
        )
    ],
]


@pytest.mark.parametrize("invalid_options, named_in_message", INVALID_WEBSOCKET_OPTIONS)
def test_serve_refuses_websocket_options_that_cannot_work(
    server_module, invalid_options, named_in_message
):
    with patch.object(server_module, "create_server") as create_server:
        with pytest.raises(ValueError) as error:
            server_module.serve(host="0.0.0.0", port=50051, **invalid_options)

    assert named_in_message in str(error.value)
    create_server.assert_not_called()


@pytest.mark.parametrize("invalid_options, named_in_message", INVALID_WEBSOCKET_OPTIONS)
def test_command_line_refuses_websocket_options_that_cannot_work(
    server_module, capsys, invalid_options, named_in_message
):
    command_line = ["linuxcnc-grpc", "--host", "0.0.0.0", "--port", "50051"]
    if "websocket_port" in invalid_options:
        command_line += [f"--websocket-port={invalid_options['websocket_port']}"]
    if "websocket_host" in invalid_options:
        command_line += ["--websocket-host", invalid_options["websocket_host"]]
    for origin in invalid_options.get("websocket_origins", []):
        command_line += [f"--websocket-origin={origin}"]

    with patch.object(sys, "argv", command_line), \
            patch.object(server_module, "serve") as serve:
        with pytest.raises(SystemExit) as exit_request:
            server_module.main()

    # An argparse usage error, before anything is started.
    assert exit_request.value.code == 2
    assert named_in_message in capsys.readouterr().err
    serve.assert_not_called()


def test_same_port_is_refused_whatever_the_hosts(server_module):
    with pytest.raises(ValueError, match="port of its own"):
        server_module.validate_websocket_options(8080, 8080, "127.0.0.1", None)


@pytest.mark.parametrize(
    "origin",
    [
        "http://panel.example",
        "http://panel.example:3000",
        "https://panel.example",
        "https://panel.example:8443",
        "http://192.168.1.20:3000",
        "http://[::1]:3000",
        "http://localhost",
        "capacitor://localhost",
    ],
)
def test_websocket_origins_a_browser_can_send_are_accepted(server_module, origin):
    server_module.validate_websocket_options(50051, 8080, None, [origin])


# Origins written in a form a browser never sends, with what the browser
# sends instead (as new URL(origin).origin serializes it; checked against
# Node 26's URL parser, which follows the URL standard as browsers do).
# None: there is no single form to suggest.
NON_CANONICAL_ORIGINS = [
    ("http://localhost:", "http://localhost"),
    ("http://[::1]:", "http://[::1]"),
    ("capacitor://localhost:", "capacitor://localhost"),
    ("http://localhost:03000", "http://localhost:3000"),
    ("http://panel.example:00", "http://panel.example:0"),
    ("http://bücher.example", "http://xn--bcher-kva.example"),
    ("http://bücher.example:3000", "http://xn--bcher-kva.example:3000"),
    ("http://straße.de", None),
    ("http://[0:0:0:0:0:0:0:1]:3000", "http://[::1]:3000"),
    ("http://[2001:db8:0:0:1:0:0:1]", "http://[2001:db8::1:0:0:1]"),
    ("http://[2001:0db8::1]", "http://[2001:db8::1]"),
    ("http://[::ffff:1.2.3.4]", "http://[::ffff:102:304]"),
    ("http://127.1", "http://127.0.0.1"),
    ("http://0x7f.0.0.1", "http://127.0.0.1"),
    ("http://192.168.001.020:3000", "http://192.168.1.16:3000"),
    ("http://1.2.3.4.", "http://1.2.3.4"),
    ("http://a%41.example", None),
    # Non-ASCII hosts whose ASCII form is checked like any other host: what
    # full-width characters map to can be an IPv4 address in another form.
    ("http://１２７.０.０.１", "http://127.0.0.1"),
    ("http://１２７.０.０.１.", "http://127.0.0.1"),
    ("http://０x7f.1", "http://127.0.0.1"),
    ("http://１２７.１:3000", "http://127.0.0.1:3000"),
    ("http://ｅｘａｍｐｌｅ.com", "http://example.com"),
    ("http://ü%41.example", None),
    # Several things at once: one suggestion with all of them, which passes.
    ("http://a:0080", "http://a"),
    ("http://ａ:0080", "http://a"),
    ("http://127.1:080", "http://127.0.0.1"),
    ("http://０x7f.1:", "http://127.0.0.1"),
    ("https://bücher.de:0443", "https://xn--bcher-kva.de"),
    ("http://example.org:80", "http://example.org"),
]


@pytest.mark.parametrize("origin, origin_a_browser_sends", NON_CANONICAL_ORIGINS)
def test_websocket_origins_not_written_as_browsers_write_them_are_refused(
    server_module, origin, origin_a_browser_sends
):
    with pytest.raises(ValueError, match="--websocket-origin") as error:
        server_module.validate_websocket_options(50051, 8080, None, [origin])

    if origin_a_browser_sends is not None:
        assert f"write {origin_a_browser_sends})" in str(error.value)
        # The suggestion itself passes.
        server_module.validate_websocket_options(50051, 8080, None, [origin_a_browser_sends])


@pytest.mark.parametrize(
    "origin",
    ["http://08.1.1.1", "http://256.1.1.1", "http://1.2.3.4.5", "http://example.123",
     "http://[1:2:3]", "http://[fe80::1%25eth0]",
     # Characters no host can have (the URL standard's forbidden host and
     # domain code points), and a backslash, which http reads as "/".
     "http://a<.example", "http://a^b.example", "http://a|b", "capacitor://a<b",
     "http://foo\\bar",
     # Non-ASCII hosts that map to one of those: no ASCII form to suggest.
     "http://example.１", "http://bücher.０x10", "http://a％41.example", "http://a＼b.example",
     "http://［1］"],
)
def test_websocket_origins_no_url_can_have_are_refused(server_module, origin):
    with pytest.raises(ValueError, match="can match no browser") as error:
        server_module.validate_websocket_options(50051, 8080, None, [origin])
    # No form is suggested: there is none a browser could send.
    assert "write http" not in str(error.value)


@pytest.mark.parametrize(
    "origin",
    [
        "http://[2001:db8:0:1:1:1:1:1]",
        "http://[::]",
        "http://xn--bcher-kva.example",
        "http://example.com.",
        "http://1e2.example",
        "http://localhost:0",
        "capacitor://0x7f",
    ],
)
def test_websocket_origins_in_canonical_form_are_accepted(server_module, origin):
    server_module.validate_websocket_options(50051, 8080, None, [origin])


@pytest.mark.parametrize(
    "origin, default_port",
    [
        ("http://example.org:80", 80),
        ("https://example.org:443", 443),
        ("ws://example.org:80", 80),
        ("wss://example.org:443", 443),
        ("ftp://example.org:21", 21),
    ],
)
def test_websocket_origins_with_their_schemes_default_port_are_refused(
    server_module, origin, default_port
):
    with pytest.raises(ValueError, match=f"default port {default_port}"):
        server_module.validate_websocket_options(50051, 8080, None, [origin])


@pytest.mark.parametrize("origin", ["ws://example.org:8080", "wss://example.org", "http://a_b.example"])
def test_websocket_origins_with_other_ports_and_allowed_characters_are_accepted(
    server_module, origin
):
    server_module.validate_websocket_options(50051, 8080, None, [origin])


def test_websocket_port_0_and_both_ports_0_are_accepted(server_module):
    server_module.validate_websocket_options(50051, 0, None, None)
    server_module.validate_websocket_options(0, 0, None, None)


def test_server_still_stops_when_closing_the_bridge_fails(server_module):
    serve_run = ServeRun(server_module)

    def fail_to_close():
        serve_run.events.append("bridge.close")
        raise RuntimeError("close failed")

    serve_run.bridge.close.side_effect = fail_to_close

    with pytest.raises(RuntimeError, match="close failed"):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "server.start", "bridge.start", "bridge.close", "server.stop"]
    # Both signal handlers were put back.
    assert serve_run.signal_registrations[-2:] == [
        (signal.SIGINT, "handler-before-serve"),
        (signal.SIGTERM, "handler-before-serve"),
    ]


def test_server_still_stops_when_closing_the_bridge_is_interrupted(server_module):
    serve_run = ServeRun(server_module)

    def interrupted_close():
        serve_run.events.append("bridge.close")
        raise KeyboardInterrupt

    serve_run.bridge.close.side_effect = interrupted_close

    with pytest.raises(KeyboardInterrupt):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "server.start", "bridge.start", "bridge.close", "server.stop"]
    assert serve_run.signal_registrations[-2:] == [
        (signal.SIGINT, "handler-before-serve"),
        (signal.SIGTERM, "handler-before-serve"),
    ]


def test_bridge_that_cannot_be_built_leaves_the_server_stopped(server_module):
    """A failure after create_server and before the bridge exists: nothing is started."""
    serve_run = ServeRun(server_module)
    serve_run.bridge_class.side_effect = ValueError("no such option")

    with pytest.raises(ValueError, match="no such option"):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["server.stop"]
    assert serve_run.signal_registrations[-2:] == [
        (signal.SIGINT, "handler-before-serve"),
        (signal.SIGTERM, "handler-before-serve"),
    ]


def test_bridge_is_closed_before_the_server_stops_when_linuxcnc_is_out_of_reach_for_good(
    server_module,
):
    """The unrecoverable-connection path stops things in the same order as a signal."""
    serve_run = ServeRun(server_module)

    def report_unrecoverable_connection(seconds):
        report_to_serve = serve_run.create_server.call_args.kwargs["on_unrecoverable"]
        report_to_serve("the connection attempt failed in this process")

    serve_run._deliver_shutdown_signal = report_unrecoverable_connection

    with pytest.raises(server_module.UnrecoverableConnectionError, match="failed in this process"):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "server.start", "bridge.start", "bridge.close", "server.stop"]


def test_unrecoverable_connection_wins_over_a_bridge_that_fails_to_close(server_module, caplog):
    """The supervisor must see the error that says to restart, not the bridge's."""
    serve_run = ServeRun(server_module)

    def report_unrecoverable_connection(seconds):
        report_to_serve = serve_run.create_server.call_args.kwargs["on_unrecoverable"]
        report_to_serve("the connection attempt failed in this process")

    def fail_to_close():
        serve_run.events.append("bridge.close")
        raise RuntimeError("close failed")

    serve_run._deliver_shutdown_signal = report_unrecoverable_connection
    serve_run.bridge.close.side_effect = fail_to_close

    with caplog.at_level(logging.ERROR, logger=server_module.logger.name), \
            pytest.raises(server_module.UnrecoverableConnectionError, match="failed in this process"):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "server.start", "bridge.start", "bridge.close", "server.stop"]
    bridge_failure_records = [
        log_record for log_record in caplog.records
        if log_record.getMessage() == "Closing the WebSocket bridge failed"
    ]
    assert len(bridge_failure_records) == 1
    assert bridge_failure_records[0].exc_info[0] is RuntimeError
    assert serve_run.signal_registrations[-2:] == [
        (signal.SIGINT, "handler-before-serve"),
        (signal.SIGTERM, "handler-before-serve"),
    ]


def test_options_are_checked_and_the_bridge_loaded_before_anything_is_started(server_module):
    serve_run = ServeRun(server_module)
    order_of_first_steps = []
    real_validate = server_module.validate_websocket_options

    def validate_and_record(*option_values):
        order_of_first_steps.append("validate")
        return real_validate(*option_values)

    def record_signal_handler(signal_number, handler):
        order_of_first_steps.append("signal handler")
        return ServeRun._record_signal_handler(serve_run, signal_number, handler)

    serve_run._record_signal_handler = record_signal_handler
    with patch.object(server_module, "validate_websocket_options", side_effect=validate_and_record):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)
    serve_run.load_bridge_class.assert_called_once()
    assert order_of_first_steps[:2] == ["validate", "signal handler"]
    assert serve_run.events[:2] == ["bridge.bind", "server.start"]


def test_bridge_that_fails_to_start_is_closed_and_the_server_stopped(server_module):
    serve_run = ServeRun(server_module)

    def fail_to_start():
        serve_run.events.append("bridge.start")
        raise RuntimeError("can't start new thread")

    serve_run.bridge.start.side_effect = fail_to_start

    with pytest.raises(RuntimeError, match="can't start new thread"):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "server.start", "bridge.start", "bridge.close", "server.stop"]


def test_busy_websocket_port_never_starts_the_grpc_server(server_module):
    """
    A WebSocket port that cannot be bound ends serve() before the gRPC
    server has served anything: the bridge is closed, and the server, never
    started, is stopped (which closes the servicer create_server built).
    """
    serve_run = ServeRun(server_module)

    def fail_to_bind():
        serve_run.events.append("bridge.bind")
        raise OSError("address already in use")

    serve_run.bridge.bind.side_effect = fail_to_bind

    with pytest.raises(OSError, match="address already in use"):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "bridge.close", "server.stop"]
    serve_run.grpc_server.start.assert_not_called()
    serve_run.bridge.start.assert_not_called()
    assert serve_run.signal_registrations[-2:] == [
        (signal.SIGINT, "handler-before-serve"),
        (signal.SIGTERM, "handler-before-serve"),
    ]


def test_busy_websocket_port_ends_serve_with_the_real_bridge(server_module):
    """The same with the real bridge and a port another socket holds."""
    pytest.importorskip("websockets")
    from linuxcnc_grpc.websocket_bridge import WebSocketBridge

    serve_run = ServeRun(server_module)
    serve_run.bridge_class = WebSocketBridge
    threads_before = set(threading.enumerate())

    with socket.create_server(("127.0.0.1", 0)) as port_holder:
        busy_port = port_holder.getsockname()[1]
        with pytest.raises(OSError):
            serve_run.run(host="127.0.0.1", port=50051, websocket_port=busy_port)

    assert serve_run.events == ["server.stop"]
    serve_run.grpc_server.start.assert_not_called()
    # Nothing of the bridge runs on (a thread of an earlier test may end).
    assert set(threading.enumerate()) - threads_before == set()


def test_bridge_is_bound_to_the_port_the_server_was_built_with(server_module):
    """Built and bound from what create_server recorded, before server.start()."""
    serve_run = ServeRun(server_module)
    bridge_built_at = []
    serve_run.bridge_class.side_effect = lambda **bridge_options: (
        bridge_built_at.append(list(serve_run.events)) or serve_run.bridge
    )

    serve_run.run(host="127.0.0.1", port=0, websocket_port=0)

    assert bridge_built_at == [[]]
    assert serve_run.bridge_class.call_args.kwargs["grpc_target"] == "127.0.0.1:54321"


def test_server_that_fails_to_start_gives_the_bound_websocket_port_back(server_module):
    """server.start() raising after the bridge bound its port: the bridge is closed."""
    serve_run = ServeRun(server_module)

    def fail_to_start():
        serve_run.events.append("server.start")
        raise RuntimeError("the transport did not start")

    serve_run.grpc_server.start.side_effect = fail_to_start

    with pytest.raises(RuntimeError, match="the transport did not start"):
        serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert serve_run.events == ["bridge.bind", "server.start", "bridge.close", "server.stop"]
    serve_run.bridge.start.assert_not_called()


def test_signal_handler_still_only_records_the_signal(server_module):
    """With the bridge running too, nothing is stopped from inside the handler."""
    serve_run = ServeRun(server_module)
    events_seen_by_the_handler = []

    def deliver_signal_and_look(seconds):
        serve_run.installed_signal_handlers[signal.SIGTERM](signal.SIGTERM, None)
        events_seen_by_the_handler.extend(serve_run.events)

    serve_run._deliver_shutdown_signal = deliver_signal_and_look

    serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

    assert events_seen_by_the_handler == ["bridge.bind", "server.start", "bridge.start"]


class TestBridgeAndServerStopBothFail:
    """
    serve() closes the bridge, then stops the gRPC server. When both fail,
    the stop's failure is raised and the bridge's is logged, not lost.
    """

    @staticmethod
    def serve_run_where_both_fail(server_module):
        serve_run = ServeRun(server_module)
        bridge_failure = RuntimeError("bridge")

        def fail_to_close():
            serve_run.events.append("bridge.close")
            raise bridge_failure

        def fail_to_stop(grace):
            serve_run.events.append("server.stop")
            raise RuntimeError("stop")

        serve_run.bridge.close.side_effect = fail_to_close
        serve_run.grpc_server.stop.side_effect = fail_to_stop
        return serve_run, bridge_failure

    @staticmethod
    def records_of_the_bridge_failure(caplog):
        return [
            log_record for log_record in caplog.records
            if log_record.getMessage() == "Closing the WebSocket bridge failed as well"
        ]

    def test_the_stop_failure_is_raised_and_the_bridge_failure_logged(
        self, server_module, caplog
    ):
        serve_run, bridge_failure = self.serve_run_where_both_fail(server_module)

        with caplog.at_level(logging.ERROR, logger=server_module.logger.name), \
                pytest.raises(RuntimeError, match="^stop$"):
            serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

        assert serve_run.events == [
            "bridge.bind", "server.start", "bridge.start", "bridge.close", "server.stop"
        ]
        [bridge_failure_record] = self.records_of_the_bridge_failure(caplog)
        assert bridge_failure_record.levelno == logging.ERROR
        assert bridge_failure_record.exc_info[1] is bridge_failure
        assert serve_run.signal_registrations[-2:] == [
            (signal.SIGINT, "handler-before-serve"),
            (signal.SIGTERM, "handler-before-serve"),
        ]

    def test_with_a_failure_already_propagating_that_one_is_raised_and_both_logged(
        self, server_module, caplog
    ):
        serve_run, bridge_failure = self.serve_run_where_both_fail(server_module)

        def fail_to_start():
            serve_run.events.append("bridge.start")
            raise RuntimeError("start")

        serve_run.bridge.start.side_effect = fail_to_start

        with caplog.at_level(logging.ERROR, logger=server_module.logger.name), \
                pytest.raises(RuntimeError, match="^start$"):
            serve_run.run(host="0.0.0.0", port=50051, websocket_port=8080)

        [bridge_failure_record] = self.records_of_the_bridge_failure(caplog)
        assert bridge_failure_record.exc_info[1] is bridge_failure
        stop_failure_records = [
            log_record for log_record in caplog.records
            if log_record.getMessage() == "Stopping the server after a failure failed as well"
        ]
        assert len(stop_failure_records) == 1
        assert str(stop_failure_records[0].exc_info[1]) == "stop"
