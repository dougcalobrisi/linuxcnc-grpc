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
import os
import signal
import time
import sys
import threading
from typing import Callable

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
from .auth import (
    TOKEN_ENVIRONMENT_VARIABLE,
    TOKEN_FILE_ENVIRONMENT_VARIABLE,
    CredentialFileError,
    TokenInterceptor,
    check_token,
    is_loopback_host,
    server_credentials,
    token_from_settings,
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
    token: str | None = None,
    tls_credentials: grpc.ServerCredentials | None = None,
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
        token: If given, every call but the health service's must carry
            the metadata 'authorization: Bearer <token>' and is refused with
            UNAUTHENTICATED otherwise (see auth.TokenInterceptor)
        tls_credentials: If given, the port is bound with TLS
            (auth.server_credentials); otherwise it is plain TCP

    Returns:
        Configured gRPC server (not yet started), with the port bound.

    The port is bound last. If this raises, no port is bound and the
    LinuxCNC servicer, if it was built, is closed; nothing is ever started
    here. A HAL component already created stays until the process exits.

    Start the returned server, or let the process end: gRPC does nothing
    when stop() is called on a server that was never started, so such a
    server keeps its port until the process exits or the object is
    collected.
    """
    # Refused before anything is built (see nml_file for the range).
    status_read_timeout = checked_status_read_timeout(status_read_timeout)
    if token is not None:
        # None is the only way to run without one: an empty or unusable
        # token is an error, never open access.
        check_token(token, "create_server's token")
    budget = worker_budget(max_workers)
    logger.info(
        f"{max_workers} worker threads: up to {budget.health_watchers} health watchers and "
        f"{budget.long_lived_calls} streams and WaitComplete calls at once; SendCommand in "
        f"its own {budget.command_workers} threads, up to {budget.commands} of them for "
        f"commands that are not stops ({STOP_WORKERS_RESERVED} kept from them for stops)"
    )
    command_pool = new_command_pool(budget.command_workers)
    general_pool = new_general_pool(max_workers)
    # gRPC takes the executor from the handler the whole pipeline returns.
    # The token check comes first: an accepted call gets the router's
    # handler unchanged (SendCommand in the command pool), and a refused one
    # a handler of its own in the general pool, so it never takes a command
    # pool thread a stop could need (auth.TokenInterceptor).
    interceptors = [TokenInterceptor(token)] if token is not None else []
    interceptors += [
        CommandPoolRouter(command_pool),
        _RequestLoggingInterceptor(),
        LongLivedCallBudget(budget.long_lived_calls),
    ]
    server = grpc.server(
        general_pool,
        interceptors=interceptors,
        options=[
            # No second process on the same port: with gRPC's default
            # SO_REUSEPORT on Linux, a server started with a token could bind
            # beside an old one without it, which would keep taking calls.
            ('grpc.so_reuseport', 0),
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
            auth_required=token is not None,
            tls=tls_credentials is not None,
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
        if tls_credentials is not None:
            server.add_secure_port(address, tls_credentials)
        else:
            server.add_insecure_port(address)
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


def serve(
    host: str = "0.0.0.0",
    port: int = 50051,
    nc_files_dir: str | None = None,
    error_channel_mode: str = ERROR_CHANNEL_AUTO,
    require_linuxcnc: bool = False,
    command_helper: bool = True,
    status_read_timeout: float | None = DEFAULT_STATUS_READ_TIMEOUT,
    token: str | None = None,
    tls_credentials: grpc.ServerCredentials | None = None,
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
        token: The token every call must carry, or None (see create_server)
        tls_credentials: TLS for the port, or None (see create_server)

    Raises:
        UnrecoverableConnectionError: after stopping the server, if this
            process can no longer connect to LinuxCNC, or the LinuxCNC it
            was attached to is gone, and it has to be restarted.
    """
    # Refused before anything is built (see nml_file for the range).
    status_read_timeout = checked_status_read_timeout(status_read_timeout)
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
            token=token,
            tls_credentials=tls_credentials,
        )

        server.start()
        logger.info("=" * 60)
        logger.info("LinuxCNC + HAL gRPC Server")
        logger.info("=" * 60)
        logger.info(
            f"Listening on {host}:{port} (token: {'required' if token else 'none'}, "
            f"TLS: {'on' if tls_credentials is not None else 'off'})"
        )
        for security_warning in security_warnings(host, bool(token), tls_credentials is not None):
            logger.warning(security_warning)
        logger.info("")
        logger.info("Services available:")
        logger.info("  - LinuxCNCService (linuxcnc.proto)")
        logger.info("  - HalService (hal.proto)")
        logger.info("  - Health (grpc.health.v1)")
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


def security_warnings(host: str, token_required: bool, tls_on: bool) -> list[str]:
    """What the startup log warns about this bind's security (none on loopback)."""
    if is_loopback_host(host):
        return []
    warnings = []
    if not token_required:
        warnings.append(
            f"NO TOKEN: anyone who can reach {host} can command this machine, move it "
            "included. Give --token-file (and --tls-cert/--tls-key), or bind 127.0.0.1 "
            "and use an SSH tunnel"
        )
    if not tls_on:
        warnings.append(
            "NO TLS: commands, files and status"
            + (", and the token," if token_required else "")
            + " cross the network in clear text. Give --tls-cert and --tls-key"
        )
    return warnings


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
        "--token-file",
        default=None,
        metavar="PATH",
        help=(
            "Require every call (but health checks) to carry this file's token as "
            "'authorization: Bearer <token>' metadata. The file must belong to this user "
            "or root, be private (chmod 600), and hold at least 32 printable characters "
            f"(e.g. `openssl rand -hex 32`). Default: ${TOKEN_FILE_ENVIRONMENT_VARIABLE}; "
            f"or give the token itself in ${TOKEN_ENVIRONMENT_VARIABLE} (not both); "
            "otherwise no token"
        ),
    )
    parser.add_argument(
        "--tls-cert",
        default=None,
        metavar="PATH",
        help="PEM certificate chain; with --tls-key, the port is served with TLS",
    )
    parser.add_argument(
        "--tls-key",
        default=None,
        metavar="PATH",
        help="PEM private key for --tls-cert (private, like the token file)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging"
    )

    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
        logger.debug("Debug logging enabled")

    if (args.tls_cert is None) != (args.tls_key is None):
        parser.error("--tls-cert and --tls-key go together")
    # An empty path is refused, never taken as "no TLS" or "no token".
    for option_name, option_value in (
        ("--tls-cert", args.tls_cert), ("--tls-key", args.tls_key),
        ("--token-file", args.token_file),
    ):
        if option_value is not None and not option_value.strip():
            parser.error(f"{option_name} needs a path; it was given an empty one")
    try:
        token = token_from_settings(args.token_file, os.environ)
        # Not passed on to the command helper or any other child process.
        os.environ.pop(TOKEN_ENVIRONMENT_VARIABLE, None)
        tls_credentials = (
            server_credentials(args.tls_cert, args.tls_key)
            if args.tls_cert is not None else None
        )
    except CredentialFileError as credential_error:
        # Exit status 2, as for a bad option: restarting will not help.
        logger.error(f"Cannot start: {credential_error}")
        sys.exit(2)

    try:
        serve(
            host=args.host,
            port=args.port,
            nc_files_dir=args.nc_files,
            error_channel_mode=args.error_channel,
            require_linuxcnc=args.require_linuxcnc,
            command_helper=not args.in_process_commands,
            status_read_timeout=args.status_read_timeout,
            token=token,
            tls_credentials=tls_credentials,
        )
    except Exception as e:
        logger.error(f"Server error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
