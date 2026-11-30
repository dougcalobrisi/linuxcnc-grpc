#!/usr/bin/env python3
"""
WebSocket Status Example

Reads the machine status through the server's WebSocket bridge instead of the
gRPC port: one GetStatus, then a few StreamStatus updates. It sends no
commands.

The server must be started with --websocket-port, and this example needs the
websocket extra (pip install "linuxcnc-grpc[websocket]").

Usage:
    python websocket_status.py --url ws://HOST:PORT [--updates 5] [--interval 500]
"""

import argparse
import sys

WEBSOCKET_EXTRA_HINT = "pip install 'linuxcnc-grpc[websocket]'"


def is_missing_websockets(import_error: ImportError) -> bool:
    """Whether the import failed because the websockets package is not installed."""
    missing_module = getattr(import_error, "name", None) or ""
    return missing_module.partition(".")[0] == "websockets"


def is_missing_this_package(import_error: ImportError) -> bool:
    """Whether the import failed because this project's packages are not installed."""
    missing_module = getattr(import_error, "name", None) or ""
    return missing_module.partition(".")[0] in ("linuxcnc_pb", "linuxcnc_grpc")


def exit_for_missing_websockets(import_error: ImportError):
    print(f"Error: {import_error}", file=sys.stderr)
    print(f"This example needs the websocket extra: {WEBSOCKET_EXTRA_HINT}", file=sys.stderr)
    sys.exit(1)


# Try the installed package first, fall back to this checkout. Only a missing
# linuxcnc_pb or linuxcnc_grpc is a reason to fall back: a missing websockets
# package would fail the same way there, behind a second traceback.
try:
    from linuxcnc_pb import linuxcnc_pb2
    from linuxcnc_grpc.websocket_client import (
        LinuxCNCWebSocketStub,
        WebSocketClient,
        WebSocketRpcError,
    )
    from websockets.exceptions import WebSocketException
except ImportError as installed_import_error:
    if is_missing_websockets(installed_import_error):
        exit_for_missing_websockets(installed_import_error)
    if not is_missing_this_package(installed_import_error):
        raise
    from pathlib import Path
    repository_root = Path(__file__).parent.parent.parent
    sys.path.insert(0, str(repository_root / "packages" / "python"))
    sys.path.insert(0, str(repository_root / "src"))
    try:
        from linuxcnc_pb import linuxcnc_pb2
        from linuxcnc_grpc.websocket_client import (
            LinuxCNCWebSocketStub,
            WebSocketClient,
            WebSocketRpcError,
        )
        from websockets.exceptions import WebSocketException
    except ImportError as checkout_import_error:
        if is_missing_websockets(checkout_import_error):
            exit_for_missing_websockets(checkout_import_error)
        raise

RPC_TIMEOUT = 5.0  # seconds
CONNECT_TIMEOUT = 10.0  # seconds

# The server accepts intervals up to 60 seconds.
MIN_INTERVAL_MS = 1
MAX_INTERVAL_MS = 60000

# Time the stream gets beyond one interval per update: the first update comes
# at once, so this is room for a slow start.
STREAM_DEADLINE_MARGIN = 5.0  # seconds


def format_position(position) -> str:
    """Format a position for display."""
    return f"X:{position.x:8.3f} Y:{position.y:8.3f} Z:{position.z:8.3f}"


def stream_deadline_seconds(update_count: int, interval_ms: int) -> float:
    """How long the stream may take to deliver update_count updates."""
    return update_count * interval_ms / 1000.0 + STREAM_DEADLINE_MARGIN


def websocket_status(url: str, update_count: int, interval_ms: int) -> int:
    """
    Print the status once, then the given number of streamed updates.

    Returns the exit code: 0 once all the updates arrived (or on Ctrl+C), 1 if
    anything failed, including a stream that ended, or ran past its deadline,
    before it delivered them all.
    """
    try:
        # Opening the connection fails with an OSError (refused, timed out) or
        # a websockets exception (a URL that is not a WebSocket URI, a refused
        # handshake such as HTTP 403 for an origin the server does not allow).
        # A URL that cannot be parsed at all (ws://[::1, ws://host:abc/) is a
        # ValueError, raised before anything is tried.
        client = WebSocketClient(url, open_timeout=CONNECT_TIMEOUT)
    except ValueError as error:
        print(f"Not a WebSocket URL: {url}: {error}", file=sys.stderr)
        return 1
    except (OSError, WebSocketException) as error:
        print(f"Could not connect to {url}: {error}", file=sys.stderr)
        return 1

    # Leaving the block closes the connection: calls still running on it end
    # here with UNAVAILABLE, and the bridge cancels the streams.
    with client:
        stub = LinuxCNCWebSocketStub(client)
        try:
            # A unary call, with a deadline
            status = stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=RPC_TIMEOUT)
            print(f"Connected to {url}")
            print(f"  Mode:  {linuxcnc_pb2.TaskMode.Name(status.task.task_mode)}")
            print(f"  State: {linuxcnc_pb2.TaskState.Name(status.task.task_state)}")
            print(f"  Position: {format_position(status.position.actual_position)}")

            # A stream: take a few updates, with a deadline so that a stream
            # that sends nothing cannot keep the example waiting. Leaving the
            # `with` block cancels it.
            print(f"\nStreaming {update_count} updates (interval: {interval_ms}ms)")
            request = linuxcnc_pb2.StreamStatusRequest(interval_ms=interval_ms)
            received = 0
            stream_timeout = stream_deadline_seconds(update_count, interval_ms)
            with stub.StreamStatus(request, timeout=stream_timeout) as updates:
                for update in updates:
                    received += 1
                    position = format_position(update.position.actual_position)
                    print(f"  [{received}] {position} V:{update.trajectory.current_vel:7.2f}")
                    if received == update_count:
                        break
            if received < update_count:
                print(f"The stream ended after {received} of {update_count} updates",
                      file=sys.stderr)
                return 1
        except WebSocketRpcError as error:
            print(f"RPC error: {error.code.name}: {error.details}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            pass
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Read LinuxCNC status through the WebSocket bridge")
    parser.add_argument("--url", required=True,
                        help="WebSocket bridge URL, for example ws://localhost:8080")
    parser.add_argument("--updates", type=int, default=5,
                        help="Number of streamed updates to print (default: 5)")
    parser.add_argument("--interval", type=int, default=500,
                        help="Update interval in milliseconds, 1 to 60000 (default: 500)")
    args = parser.parse_args()

    if args.updates < 1:
        print("Error: --updates must be at least 1", file=sys.stderr)
        sys.exit(1)
    if not MIN_INTERVAL_MS <= args.interval <= MAX_INTERVAL_MS:
        print("Error: --interval must be a whole number of milliseconds from 1 to 60000",
              file=sys.stderr)
        sys.exit(1)

    try:
        exit_code = websocket_status(args.url, args.updates, args.interval)
    except KeyboardInterrupt:
        # Ctrl+C while connecting or closing the connection: stopping is
        # what was asked for, as during the calls.
        exit_code = 0
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
