#!/usr/bin/env python3
"""
LinuxCNC + HAL gRPC Server

A combined gRPC server implementing both LinuxCNCService and HalService.

Usage:
    python -m linuxcnc_grpc.server [--port PORT] [--host HOST]
    linuxcnc-grpc [--port PORT] [--host HOST]

Example:
    linuxcnc-grpc --port 50051 --host 0.0.0.0
"""

import argparse
import logging
import re
import signal
import time
import sys
import threading
from typing import Callable
from urllib.parse import urlsplit

import grpc

from grpc_health.v1 import health_pb2, health_pb2_grpc
from linuxcnc_pb import linuxcnc_pb2_grpc, hal_pb2_grpc
from .call_budget import (
    STOP_WORKERS_RESERVED,
    CommandPoolRouter,
    LongLivedCallBudget,
    new_command_pool,
    new_general_pool,
    worker_budget,
)
from .health_service import HealthServicer
from .linuxcnc_service import MAX_UPLOAD_SIZE, LinuxCNCServiceServicer
from .error_broker import ERROR_CHANNEL_AUTO, ERROR_CHANNEL_MODES
from .hal_service import HalServiceServicer
from .nml_file import (
    DEFAULT_STATUS_READ_TIMEOUT,
    MAX_STATUS_READ_TIMEOUT,
    MIN_STATUS_READ_TIMEOUT,
    checked_status_read_timeout,
)

# The --status-read-timeout value that leaves LinuxCNC's own NML file alone.
STATUS_READ_TIMEOUT_OFF = "off"

# Upload cap plus 1 MB for the filename and protobuf framing.
MAX_RECEIVE_MESSAGE_BYTES = MAX_UPLOAD_SIZE + 1024 * 1024

# Room the WebSocket bridge adds for its frame around a request of the size
# above. Equal to websocket_bridge.WEBSOCKET_ENVELOPE_BYTES, repeated here
# because that module needs a package that may not be installed.
WEBSOCKET_ENVELOPE_BYTES = 1024

# Names the health service reports on, besides "" for the server as a whole.
LINUXCNC_HEALTH_SERVICE = "linuxcnc.LinuxCNCService"
HAL_HEALTH_SERVICE = "hal.HalService"
# How often serve() looks whether a shutdown signal has arrived.
SHUTDOWN_POLL_INTERVAL = 0.2  # seconds
# How long serve() lets RPCs in progress finish when it stops the server.
SHUTDOWN_GRACE_PERIOD = 5  # seconds
# create_server's general worker threads. Each status stream, error stream,
# HAL stream, health watcher and WaitComplete holds one while it lasts, and
# they are shared out by call_budget.worker_budget; SendCommand runs in a
# pool of its own, half as large (measured: idle memory and start-up time
# the same with 32 as with 10).
DEFAULT_MAX_WORKERS = 32


def command_limit(max_workers: int) -> int:
    """
    How many SendCommand calls that are not stops may be in progress at once
    on a server with this many worker threads (see call_budget).

    Every such call holds a command pool thread from its start to its end
    (while it waits for its turn, while it is held behind a stop, and while
    it is sent, up to about 5 seconds per message for a LinuxCNC task that
    does not answer). They leave STOP_WORKERS_RESERVED of the pool's threads
    to stops: 14 with the default 32 workers (a pool of 16), 3 with 10, and
    2 with 8 or fewer (a pool of 4).
    """
    return worker_budget(max_workers).commands


# Longest serve() waits for the stopped server to report that it is done.
# Longer than the grace period, and never for ever: a transport that never
# finishes stopping must not keep the process from exiting.
SHUTDOWN_WAIT_TIMEOUT = 15.0  # seconds

# Worker threads of the gRPC server. A stream or a WaitComplete holds one for
# as long as it runs.
GRPC_WORKER_THREADS = 10
# Workers the WebSocket bridge never fills with streams and WaitComplete
# calls, so that a SendCommand (a stop) and other short calls find one free.
WORKERS_KEPT_FOR_SHORT_CALLS = 4
# Streams and WaitComplete calls the WebSocket bridge forwards at once, over
# all its connections.
WEBSOCKET_LONG_RUNNING_CALLS = GRPC_WORKER_THREADS - WORKERS_KEPT_FOR_SHORT_CALLS
# Of the workers kept for short calls, those the bridge's own short calls
# never take: a short call can hold its worker as long as a stream (a
# ReadFile on storage that does not answer), and a SendCommand, which the
# bridge never holds back, must still find a worker when every place of the
# bridge is taken.
WORKERS_KEPT_FREE_OF_BRIDGE_CALLS = 1
# Other calls, SendCommand excluded, the WebSocket bridge has in flight at
# once, over all its connections; further ones wait in the bridge. Together
# with the long-running calls they leave WORKERS_KEPT_FREE_OF_BRIDGE_CALLS
# workers free.
WEBSOCKET_SHORT_CALLS = WORKERS_KEPT_FOR_SHORT_CALLS - WORKERS_KEPT_FREE_OF_BRIDGE_CALLS

# The default ports browsers leave out of the Origin header.
_DEFAULT_PORT_BY_SCHEME = {"http": 80, "https": 443}
_ORIGIN_SCHEME_PATTERN = re.compile(r"[a-z][a-z0-9+.-]*")

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)


class UnrecoverableConnectionError(RuntimeError):
    """
    Raised by serve() after it has stopped the server because this process
    can no longer serve LinuxCNC: it cannot connect any more, or the
    LinuxCNC it was attached to has shut down or been restarted. Only a new
    process can.
    """


class _RequestLoggingInterceptor(grpc.ServerInterceptor):
    """Logs all incoming RPC calls at debug level."""

    def intercept_service(self, continuation, handler_call_details):
        logger.debug(f"RPC: {handler_call_details.method}")
        return continuation(handler_call_details)


def create_server(
    host: str = "0.0.0.0",
    port: int = 50051,
    max_workers: int = DEFAULT_MAX_WORKERS,
    nc_files_dir: str | None = None,
    error_channel_mode: str = ERROR_CHANNEL_AUTO,
    require_linuxcnc: bool = False,
    on_unrecoverable: Callable[[str], None] | None = None,
    command_helper: bool = True,
    status_read_timeout: float | None = DEFAULT_STATUS_READ_TIMEOUT,
) -> grpc.Server:
    """
    Create and configure the gRPC server.

    Args:
        host: Host address to bind to
        port: Port number to listen on
        max_workers: Worker threads for every RPC but SendCommand (each RPC
            in progress holds one). SendCommand runs in a pool of its own of
            max_workers // 2 threads (at least 4), of which commands that
            are not stops may take all but STOP_WORKERS_RESERVED. Health
            watchers and streams and WaitComplete calls are limited too (see
            call_budget.worker_budget)
        nc_files_dir: Override directory for NC files
        error_channel_mode: When the server reads LinuxCNC's error channel:
            "auto" (the default: decided on every connect to LinuxCNC, as
            "on-demand" when the INI file's [DISPLAY]DISPLAY is a GUI that
            reads the channel itself and as "always" otherwise),
            "on-demand" (only while a StreamErrors client is connected),
            "always" or "off"
        require_linuxcnc: If True, raise when LinuxCNC is not running (the
            behaviour up to 1.0). If False, start anyway: the health service
            reports NOT_SERVING and LinuxCNC RPCs return UNAVAILABLE until
            the server has connected
        on_unrecoverable: Called once, with a description, if the server
            finds that this process can no longer connect to LinuxCNC, that
            its command helper process can never be started, or that the
            LinuxCNC it is attached to has shut down or been restarted (see
            LinuxCNCServiceServicer). The server then stays up and
            NOT_SERVING until the process is restarted, so the caller should
            stop it and exit. Called from a background thread; the condition
            is logged as an error whether or not this is given. The call can
            cross with a shutdown: ignore it once you have decided to stop
        command_helper: If True (the default), commands are sent to
            LinuxCNC by a helper process the server starts when it connects,
            so a send that waits for a LinuxCNC task that does not answer
            cannot stall the server. If False, commands are sent from the
            server's own process, as versions up to 1.0 did
        status_read_timeout: How long a status or error read waits for
            LinuxCNC's buffer, in seconds (a private copy of LinuxCNC's NML
            file sets it). None uses LinuxCNC's own NML file unchanged: a
            task stopped while it holds the status buffer then stalls the
            whole server for that file's timeout (10 s in the stock file)

    Returns:
        Configured gRPC server (not yet started), with the port bound.

    The port is bound last. If this raises, no port is bound and the
    LinuxCNC servicer, if it was built, is closed; nothing is ever started
    here. A HAL component already created stays until the process exits.

    Start the returned server, or let the process end: gRPC does nothing
    when stop() is called on a server that was never started, so such a
    server keeps its port until the process exits or the object is
    collected.

    The returned server's `bound_port` attribute is the port it listens on,
    which is the one chosen when `port` is 0.
    """
    # Refused before anything is built (see nml_file for the range).
    status_read_timeout = checked_status_read_timeout(status_read_timeout)
    budget = worker_budget(max_workers)
    logger.info(
        f"{max_workers} worker threads: up to {budget.health_watchers} health watchers and "
        f"{budget.long_lived_calls} streams and WaitComplete calls at once; SendCommand in "
        f"its own {budget.command_workers} threads, up to {budget.commands} of them for "
        f"commands that are not stops ({STOP_WORKERS_RESERVED} kept from them for stops)"
    )
    command_pool = new_command_pool(budget.command_workers)
    general_pool = new_general_pool(max_workers)
    server = grpc.server(
        general_pool,
        # The router first: gRPC takes the executor from the handler the
        # whole pipeline returns.
        interceptors=[
            CommandPoolRouter(command_pool),
            _RequestLoggingInterceptor(),
            LongLivedCallBudget(budget.long_lived_calls),
        ],
        options=[
            ('grpc.keepalive_time_ms', 30000),
            ('grpc.keepalive_timeout_ms', 10000),
            # Headroom above the 10 MB upload cap, so a too-large or near-limit upload reaches
            # UploadFile's own size check (a clear INVALID_ARGUMENT) instead of being rejected
            # by the transport with a bare RESOURCE_EXHAUSTED.
            ('grpc.max_receive_message_length', MAX_RECEIVE_MESSAGE_BYTES),
        ]
    )

    address = f"{host}:{port}"
    # Each open Watch holds a worker thread, so the number of watchers is
    # capped well below the number of workers (see call_budget).
    health_servicer = HealthServicer(max_concurrent_watchers=budget.health_watchers)
    linuxcnc_servicer = None
    try:
        # Health check service. The overall status ("") and the LinuxCNC
        # service follow the connection to LinuxCNC; they start as
        # NOT_SERVING and the servicer reports when it connects.
        health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)

        # Filled in once the HAL servicer exists; the listener below runs
        # before that if LinuxCNC is found gone while connecting.
        hal_servicers = []

        def report_linuxcnc_connection(connected: bool) -> None:
            serving_status = (
                health_pb2.HealthCheckResponse.SERVING if connected
                else health_pb2.HealthCheckResponse.NOT_SERVING
            )
            health_servicer.set(LINUXCNC_HEALTH_SERVICE, serving_status)
            health_servicer.set("", serving_status)
            if not connected:
                # The servicer reports False only once it has found the
                # LinuxCNC it was attached to gone. HAL belongs to that
                # LinuxCNC, so what the HAL service reads is stale too, and
                # its RPCs answer UNAVAILABLE from now on.
                health_servicer.set(HAL_HEALTH_SERVICE, serving_status)
                for hal_servicer_to_tell in hal_servicers:
                    hal_servicer_to_tell.declare_linuxcnc_gone()
            logger.info(f"LinuxCNC connection: {'up' if connected else 'down'}")

        health_servicer.set(LINUXCNC_HEALTH_SERVICE, health_pb2.HealthCheckResponse.NOT_SERVING)
        health_servicer.set("", health_pb2.HealthCheckResponse.NOT_SERVING)

        # Register services
        linuxcnc_servicer = LinuxCNCServiceServicer(
            nc_files_dir=nc_files_dir,
            error_channel_mode=error_channel_mode,
            require_linuxcnc=require_linuxcnc,
            on_connection_change=report_linuxcnc_connection,
            on_unrecoverable=on_unrecoverable,
            command_helper=command_helper,
            status_read_timeout=status_read_timeout,
            max_concurrent_commands=budget.commands,
        )
        linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(linuxcnc_servicer, server)
        hal_servicer = HalServiceServicer()
        hal_servicers.append(hal_servicer)
        if linuxcnc_servicer.linuxcnc_is_gone:
            hal_servicer.declare_linuxcnc_gone()
        hal_pb2_grpc.add_HalServiceServicer_to_server(hal_servicer, server)
        if not linuxcnc_servicer.linuxcnc_is_gone:
            # (Already found gone while connecting: the listener has set
            # every service NOT_SERVING, and that stays.)
            health_servicer.set(HAL_HEALTH_SERVICE, health_pb2.HealthCheckResponse.SERVING)

        # If LinuxCNC is not up yet, keep checking and connect when it is.
        linuxcnc_servicer.start_waiting_for_linuxcnc()
        # Once connected, notice when that LinuxCNC goes away (shut down or
        # restarted while this process lives on), also with no RPCs coming.
        linuxcnc_servicer.start_watching_linuxcnc_instance()

        # The servicer runs background threads (the wait for LinuxCNC and
        # the error channel reader) and the command helper process. Stop
        # them with the server, whoever stops it, so a stopped server does
        # not keep reading LinuxCNC's error channel.
        stop_grpc_server = server.stop

        def shut_down_the_pools_after(stopped):
            """
            Shut both pools down once the transport has terminated (at most
            SHUTDOWN_WAIT_TIMEOUT, as serve() waits), in a thread of its own so
            stop() returns as gRPC's does. A handler still running finishes
            in its thread.
            """

            def shut_down():
                if stopped is not None:
                    stopped.wait(SHUTDOWN_WAIT_TIMEOUT)
                command_pool.shutdown(wait=False)
                general_pool.shutdown(wait=False)

            try:
                threading.Thread(
                    target=shut_down, name="linuxcnc-pool-shutdown", daemon=True
                ).start()
            except RuntimeError:
                shut_down()

        def stop_server_and_servicer(grace):
            # Health watchers are told first: every service turns
            # NOT_SERVING. Then the transport, and only then the servicer.
            # Closing the servicer takes time (it waits for its lock, its
            # threads and the command helper, each with a limit); the
            # transport's shutdown and its grace period must not start late
            # because of that. Every step runs whatever the others did; the
            # first failure is raised once all three have run.
            failures = []
            stopped = None
            try:
                health_servicer.enter_graceful_shutdown()
            except Exception as health_failure:
                failures.append(health_failure)
            try:
                stopped = stop_grpc_server(grace)
            except Exception as transport_failure:
                failures.append(transport_failure)
            try:
                linuxcnc_servicer.close()
            except Exception as close_failure:
                failures.append(close_failure)
            # Both pools stay usable until the transport has terminated:
            # gRPC can still hand them a call while it stops.
            shut_down_the_pools_after(stopped)
            for later_failure in failures[1:]:
                logger.error(
                    "Another step of stopping the server failed as well",
                    exc_info=later_failure,
                )
            if failures:
                raise failures[0]
            return stopped

        server.stop = stop_server_and_servicer
        logger.info(f"Server configured; binding {address}")

        # Bind last: this is the last statement that can fail. A gRPC server
        # that was never started cannot give its port back (stop() does
        # nothing on it), so the port is only taken once nothing else can
        # fail. A bad address or a port in use fails here, and the cleanup
        # below stops what was built.
        server.bound_port = server.add_insecure_port(address)
    except BaseException:
        # No server will be returned, so nothing else would ever stop the
        # LinuxCNC servicer's background threads (an error reader that
        # reads without subscribers would go on taking LinuxCNC's messages). No port is bound
        # and nothing was started, so there is no transport to stop. A
        # cleanup step that fails is logged: the caller must see the failure
        # that brought us here, not one from the cleanup.
        try:
            health_servicer.enter_graceful_shutdown()
        except Exception:
            logger.exception("Cleaning up after a failed start: the health service failed")
        # Nothing was started, so no call can reach them.
        command_pool.shutdown(wait=False)
        general_pool.shutdown(wait=False)
        if linuxcnc_servicer is not None:
            try:
                linuxcnc_servicer.close()
            except Exception:
                logger.exception(
                    "Cleaning up after a failed start: closing the LinuxCNC servicer failed"
                )
        raise

    return server


def _websocket_origin_problem(origin) -> str | None:
    """What keeps `origin` from ever matching a browser's Origin header, or None."""
    if not isinstance(origin, str):
        return "it is not a string"
    if origin != origin.strip() or any(character.isspace() for character in origin):
        return "it contains white space"
    try:
        origin_parts = urlsplit(origin)
        origin_port = origin_parts.port
    except ValueError as error:
        return str(error)
    if not _ORIGIN_SCHEME_PATTERN.fullmatch(origin_parts.scheme) or not origin_parts.hostname:
        return "it has no scheme or no host"
    if "@" in origin_parts.netloc:
        return "it contains a user name"
    if origin != f"{origin_parts.scheme}://{origin_parts.netloc}":
        return "it has a path, a trailing slash, a query or a fragment"
    if origin != origin.lower():
        return "browsers send the scheme and the host in lower case"
    if origin_port is not None and origin_port == _DEFAULT_PORT_BY_SCHEME.get(origin_parts.scheme):
        return f"browsers leave out the default port {origin_port}"
    return None


def validate_websocket_options(
    port: int,
    websocket_port: int | None,
    websocket_host: str | None,
    websocket_origins: list[str] | None,
) -> None:
    """
    Check the WebSocket options of `serve()` and of the command line.

    Raises:
        ValueError: An option cannot work. The text names the command line
            flag and says what is expected.
    """
    if websocket_port is None:
        if websocket_host is not None:
            raise ValueError(
                "--websocket-host has no effect without --websocket-port: "
                "give --websocket-port as well, or leave --websocket-host out"
            )
        if websocket_origins:
            raise ValueError(
                "--websocket-origin has no effect without --websocket-port: "
                "give --websocket-port as well, or leave --websocket-origin out"
            )
        return
    if (
        isinstance(websocket_port, bool)
        or not isinstance(websocket_port, int)
        or not 0 <= websocket_port <= 65535
    ):
        raise ValueError(
            f"--websocket-port must be a port number from 1 to 65535, or 0 for a "
            f"free port, not {websocket_port!r}"
        )
    if websocket_port != 0 and websocket_port == port:
        raise ValueError(
            f"--websocket-port and --port are both {port}: the WebSocket endpoint "
            f"needs a port of its own, whatever the two hosts are"
        )
    for origin in websocket_origins or []:
        origin_problem = _websocket_origin_problem(origin)
        if origin_problem is not None:
            raise ValueError(
                f"--websocket-origin {origin!r} can match no browser ({origin_problem}). "
                f"Expected scheme://host or scheme://host:port with nothing after it, "
                f"for example http://192.168.1.20:3000"
            )


def _load_websocket_bridge_class():
    """
    Import the WebSocket bridge, which needs the optional `websockets` package.

    Raises:
        RuntimeError: `websockets` is not installed. The text names the extra
            to install.
    """
    try:
        import websockets.sync.server  # noqa: F401
    except ImportError:
        raise RuntimeError(
            "--websocket-port needs the 'websockets' package, which is not installed. "
            "Install it with: pip install 'linuxcnc-grpc[websocket]'"
        ) from None
    from .websocket_bridge import WebSocketBridge
    return WebSocketBridge


def serve(
    host: str = "0.0.0.0",
    port: int = 50051,
    nc_files_dir: str | None = None,
    error_channel_mode: str = ERROR_CHANNEL_AUTO,
    require_linuxcnc: bool = False,
    command_helper: bool = True,
    status_read_timeout: float | None = DEFAULT_STATUS_READ_TIMEOUT,
    websocket_port: int | None = None,
    websocket_host: str | None = None,
    websocket_origins: list[str] | None = None,
):
    """
    Start the gRPC server and run until interrupted.

    Args:
        host: Host address to bind to
        port: Port number to listen on
        nc_files_dir: Override directory for NC files
        error_channel_mode: When the server reads LinuxCNC's error channel
            ("auto", the default, "on-demand", "always" or "off"; see
            create_server)
        require_linuxcnc: Fail instead of waiting if LinuxCNC is not running
        command_helper: Send commands through a helper process (see
            create_server)
        status_read_timeout: Seconds a status or error read waits, or None
            for LinuxCNC's own NML file (see create_server)
        websocket_port: Also serve the API over WebSocket on this port (0
            picks a free one). None (the default) means no WebSocket endpoint
        websocket_host: Address the WebSocket endpoint binds to; None means
            the same as `host`
        websocket_origins: Origins a web page may connect from, each as
            scheme://host[:port]. None or empty allows every origin

    Raises:
        ValueError: A WebSocket option cannot work (see
            `validate_websocket_options`). Nothing has been started
        UnrecoverableConnectionError: after stopping the server, if this
            process can no longer connect to LinuxCNC, or the LinuxCNC it
            was attached to is gone, and it has to be restarted.
    """
    # Refused before anything is built (see nml_file for the range).
    status_read_timeout = checked_status_read_timeout(status_read_timeout)
    # Checked before anything is started, so a bad option or a missing
    # package stops the server before a servicer has begun a background thread.
    validate_websocket_options(port, websocket_port, websocket_host, websocket_origins)
    websocket_bridge_class = None
    if websocket_port is not None:
        websocket_bridge_class = _load_websocket_bridge_class()
        from .websocket_bridge import websocket_grpc_target
    websocket_bridge = None

    # Handle shutdown signals gracefully. The handler only records the
    # request: it runs in the main thread between two instructions of whatever
    # that thread was doing, so anything that takes a lock there (stopping the
    # server, logging, even threading.Event.set) can deadlock against a lock
    # the interrupted code already holds.
    shutdown_signals_received = []

    def signal_handler(signum, frame):
        shutdown_signals_received.append(signum)

    # Filled in from a background thread of the servicer if this process can
    # no longer connect, or finds the LinuxCNC it was attached to gone. Like
    # the signal handler it only records; the loop below acts on it.
    unrecoverable_errors = []

    def record_unrecoverable_error(error_text):
        unrecoverable_errors.append(error_text)

    # What was installed before, to put back when serve() ends: a signal
    # arriving later must not land in this call's list, where nobody looks.
    previous_signal_handlers = {}
    server = None
    # True until the body below has run to its end, so the cleanup knows
    # whether a failure is already on its way to the caller.
    failure_is_propagating = True

    try:
        # Installed before the server is created, which can take as long as
        # a check for LinuxCNC: a signal during that time is recorded and
        # ends the loop below on its first pass, with a normal stop.
        for shutdown_signal in (signal.SIGINT, signal.SIGTERM):
            previous_signal_handlers[shutdown_signal] = signal.signal(
                shutdown_signal, signal_handler
            )

        server = create_server(
            host,
            port,
            nc_files_dir=nc_files_dir,
            error_channel_mode=error_channel_mode,
            require_linuxcnc=require_linuxcnc,
            on_unrecoverable=record_unrecoverable_error,
            command_helper=command_helper,
            status_read_timeout=status_read_timeout,
        )

        server.start()
        logger.info("=" * 60)
        logger.info("LinuxCNC + HAL gRPC Server")
        logger.info("=" * 60)
        # With port 0 the server chose one, which the bridge has to forward to.
        grpc_port = server.bound_port if port == 0 else port
        logger.info(f"Listening on {host}:{grpc_port}")
        logger.info("")
        logger.info("Services available:")
        logger.info("  - LinuxCNCService (linuxcnc.proto)")
        logger.info("  - HalService (hal.proto)")
        logger.info("  - Health (grpc.health.v1)")
        logger.info("")

        # After the gRPC server: the bridge forwards every call to its port.
        if websocket_bridge_class is not None:
            websocket_bridge = websocket_bridge_class(
                grpc_target=websocket_grpc_target(host, grpc_port),
                host=host if websocket_host is None else websocket_host,
                port=websocket_port,
                allowed_origins=websocket_origins,
                max_message_bytes=MAX_RECEIVE_MESSAGE_BYTES + WEBSOCKET_ENVELOPE_BYTES,
                max_long_running_calls=WEBSOCKET_LONG_RUNNING_CALLS,
                max_short_calls=WEBSOCKET_SHORT_CALLS,
            )
            websocket_bridge.start()
            logger.info(f"WebSocket bridge on port {websocket_bridge.bound_port}")
            logger.info("")
        logger.info("Press Ctrl+C to stop")
        logger.info("=" * 60)

        # Wait for a shutdown signal. Polling, because the handler must not
        # touch anything the waiting code could be holding.
        while not shutdown_signals_received and not unrecoverable_errors:
            time.sleep(SHUTDOWN_POLL_INTERVAL)
        if unrecoverable_errors:
            logger.error(
                f"This process must be restarted ({unrecoverable_errors[0]}); "
                "stopping server..."
            )
        else:
            logger.info("Shutdown signal received, stopping server...")
        failure_is_propagating = False
    finally:
        # Also on a failure above (a server.start() that raised included),
        # so the servicer's threads never outlive serve(). If create_server
        # failed there is no server, and it has cleaned up after itself.
        try:
            try:
                # The bridge first: it cancels the streams it forwarded and
                # gives the unary calls of its connections up to 5 s. A
                # command was handed on as it arrived; other unary calls go
                # on at most 6 at a time, and those still waiting for a place
                # in the bridge are handed on in that time or dropped. So the
                # server below finds none of the bridge's calls left to wait
                # for. Until it has returned, the gRPC server works as before
                # and its health service still says SERVING: the calls the
                # bridge is waiting for need it to.
                bridge_close_failure = None
                try:
                    if websocket_bridge is not None:
                        websocket_bridge.close()
                except BaseException as close_failure:
                    # The server must be stopped whatever the bridge did
                    # (an interrupt included: the servicer's threads must
                    # not outlive serve()); the failure is raised once it
                    # has been. When the process can no longer connect to
                    # LinuxCNC it is only logged: the caller has to see
                    # UnrecoverableConnectionError, which tells a supervisor
                    # to restart the process.
                    if unrecoverable_errors and isinstance(close_failure, Exception):
                        logger.exception("Closing the WebSocket bridge failed")
                    else:
                        bridge_close_failure = close_failure
                if server is not None:
                    stopped = server.stop(grace=SHUTDOWN_GRACE_PERIOD)
                    # Bounded: a transport that never reports having stopped
                    # (one whose start failed half-way, for example) must
                    # not hold serve() for ever.
                    if not stopped.wait(SHUTDOWN_WAIT_TIMEOUT):
                        logger.error(
                            f"The gRPC server did not finish stopping within "
                            f"{SHUTDOWN_WAIT_TIMEOUT:g} seconds; not waiting any longer"
                        )
                if bridge_close_failure is not None:
                    raise bridge_close_failure
            finally:
                for shutdown_signal, previous_handler in previous_signal_handlers.items():
                    # None means the previous handler was not set from
                    # Python. It cannot be put back, and leaving this call's
                    # handler would swallow later signals, so the default
                    # action is the closest there is.
                    signal.signal(
                        shutdown_signal,
                        signal.SIG_DFL if previous_handler is None else previous_handler,
                    )
        except Exception:
            # The caller must see the failure that ended serve(), not one
            # from cleaning up after it.
            if not failure_is_propagating:
                raise
            logger.exception("Stopping the server after a failure failed as well")
    logger.info("Server stopped")
    if unrecoverable_errors:
        # main() turns this into exit status 1, so a supervisor restarts
        # the process.
        raise UnrecoverableConnectionError(
            f"This process must be restarted: {unrecoverable_errors[0]}"
        )


def parse_status_read_timeout(value: str) -> float | None:
    """--status-read-timeout: seconds from 0.01 to 3600, or "off" (None)."""
    if value.strip().lower() == STATUS_READ_TIMEOUT_OFF:
        return None
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds or 'off': {value!r}") from None
    try:
        return checked_status_read_timeout(seconds)
    except ValueError as range_error:
        raise argparse.ArgumentTypeError(str(range_error)) from None


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="LinuxCNC + HAL gRPC Server",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Host address to bind to"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=50051,
        help="Port number to listen on"
    )
    parser.add_argument(
        "--nc-files",
        default=None,
        help="Directory for NC files (default: $LINUXCNC_NC_FILES or /home/linuxcnc/linuxcnc/nc_files)"
    )
    parser.add_argument(
        "--error-channel",
        choices=ERROR_CHANNEL_MODES,
        default=ERROR_CHANNEL_AUTO,
        help=(
            "When to read LinuxCNC's error channel. Messages the server reads are "
            "not shown by the machine's GUI, and with nobody reading, LinuxCNC "
            "stalls for 5 seconds per message once 25 are queued. auto (default): "
            "on-demand if the INI file's [DISPLAY]DISPLAY is a display known to "
            "read errors (see the docs), always otherwise (and until the INI "
            "file is read, when the server connects while the machine is in "
            "cycle). on-demand: "
            "only while a StreamErrors client is connected. always: from the "
            "connect on, so status and late subscribers get recent messages. "
            "off: never; StreamErrors is refused"
        ),
    )
    parser.add_argument(
        "--require-linuxcnc",
        action="store_true",
        help=(
            "Exit with an error if LinuxCNC is not running at startup, as "
            "versions up to 1.0 did. By default the server starts anyway and "
            "connects when LinuxCNC comes up"
        ),
    )
    parser.add_argument(
        "--in-process-commands",
        action="store_true",
        help=(
            "Send commands to LinuxCNC from the server's own process, as "
            "versions up to 1.0 did. By default a helper process sends them, "
            "so that a LinuxCNC task that does not answer cannot stall the "
            "whole server for 5 seconds per command"
        ),
    )
    parser.add_argument(
        "--status-read-timeout",
        type=parse_status_read_timeout,
        default=DEFAULT_STATUS_READ_TIMEOUT,
        metavar="SECONDS|off",
        help=(
            "How long a read of LinuxCNC's status or error buffer waits for the "
            f"buffer's lock, {MIN_STATUS_READ_TIMEOUT:g} to {MAX_STATUS_READ_TIMEOUT:g} s "
            f"(default {DEFAULT_STATUS_READ_TIMEOUT:g}; set in a private copy "
            "of LinuxCNC's NML file). Raise it if 'status-unreadable' appears while "
            "LinuxCNC's task is running: the default was chosen against a 36 ms maximum "
            "measured on a simulator. 'off' uses LinuxCNC's own NML file unchanged, as "
            "1.0 did: a task stopped while it holds the status buffer then stalls the "
            "whole server for 10 s per read"
        ),
    )
    parser.add_argument(
        "--websocket-port",
        type=int,
        default=None,
        help=(
            "Also serve the API over WebSocket on this port, for web pages. "
            "Needs the 'websocket' extra: pip install 'linuxcnc-grpc[websocket]'. "
            "0 picks a free port, which is logged. Not set: no WebSocket endpoint"
        ),
    )
    parser.add_argument(
        "--websocket-host",
        default=None,
        help="Host address the WebSocket endpoint binds to (default: the value of --host)",
    )
    parser.add_argument(
        "--websocket-origin",
        action="append",
        default=None,
        metavar="ORIGIN",
        help=(
            "Origin a web page may connect from, as scheme://host[:port] with no "
            "path or trailing slash, e.g. http://192.168.1.20:3000. Repeat for several. Not set: every origin is allowed, so any web page "
            "open on a machine that can reach the port can use the API"
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging"
    )

    args = parser.parse_args()

    try:
        validate_websocket_options(
            args.port, args.websocket_port, args.websocket_host, args.websocket_origin
        )
    except ValueError as invalid_option:
        parser.error(str(invalid_option))

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
        logger.debug("Debug logging enabled")

    try:
        serve(
            host=args.host,
            port=args.port,
            nc_files_dir=args.nc_files,
            error_channel_mode=args.error_channel,
            require_linuxcnc=args.require_linuxcnc,
            command_helper=not args.in_process_commands,
            status_read_timeout=args.status_read_timeout,
            websocket_port=args.websocket_port,
            websocket_host=args.websocket_host,
            websocket_origins=args.websocket_origin,
        )
    except Exception as e:
        logger.error(f"Server error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
