#!/usr/bin/env python3
"""
HAL logger: write HAL values to CSV as they change.

It watches the named pins, signals or parameters with WatchValues and writes
one CSV row (timestamp, name, value) per change. It sends no commands. The
guide that explains it: https://doug.sh/docs/linuxcnc-grpc/guides/hal-logging/

Usage:
    python hal_logger.py                      # logs spindle.0.speed-out
    python hal_logger.py -p spindle.0.speed-out -p axis.x.pos-cmd
    python hal_logger.py --pattern "spindle.0.*" --output spindle.csv
    python hal_logger.py -p spindle.0.speed-out --prometheus-port 9105

Press Ctrl+C to stop.
"""

import argparse
import csv
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import grpc
from linuxcnc_pb import hal_pb2, hal_pb2_grpc

DEFAULT_PIN = "spindle.0.speed-out"  # commanded spindle speed, in RPM
RPC_TIMEOUT = 5.0  # seconds, for every call except the watch itself
MAX_WATCHED_NAMES = 1000  # the server's limit for one WatchValues call
MIN_INTERVAL_MS = 1
MAX_INTERVAL_MS = 60000  # the server treats longer intervals as 60 seconds
FIRST_RETRY_DELAY = 1.0  # seconds; doubles after each failed attempt
MAX_RETRY_DELAY = 30.0
CONNECTION_CHECK_INTERVAL = 30.0  # seconds between checks of a quiet watch
WATCH_ESTABLISHED_SECONDS = 2.0  # a watch open this long was accepted by the server
RETRYABLE_CODES = (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED)


class ValueNotReadable(Exception):
    """GetValue answered success=false: the server could not read the name."""


def log(message: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} {message}",
          file=sys.stderr, flush=True)


def now_iso() -> str:
    """The time on this machine, UTC, to the millisecond."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def value_to_text(hal_value: hal_pb2.HalValue) -> str:
    """One CSV cell: 1/0 for bits, the number otherwise, empty if unset."""
    kind = hal_value.WhichOneof("value")
    if kind is None or kind == "port_value":
        return ""  # a port, or a value the server could not read
    if kind == "bit_value":
        return "1" if hal_value.bit_value else "0"
    if kind == "float_value":
        return repr(hal_value.float_value)  # shortest exact form; nan stays nan
    return str(getattr(hal_value, kind))  # s32, u32, s64 or u64


class LatestValues:
    """The last value of each name, shared with the Prometheus endpoint."""

    def __init__(self):
        self.lock = threading.Lock()
        self.values = {}
        self.connected = False
        self.connected_at = 0.0

    def update(self, name: str, text: str) -> None:
        with self.lock:
            self.values[name] = text

    def connect(self, first_values: dict[str, str]) -> None:
        """Publish the first values and the connected gauge in one step."""
        with self.lock:
            self.values = dict(first_values)
            self.connected = True
            self.connected_at = time.monotonic()

    def disconnect(self) -> float:
        """Drop the values. Returns how many seconds the watch was open."""
        with self.lock:
            seconds_connected = time.monotonic() - self.connected_at if self.connected else 0.0
            self.values.clear()  # no stale numbers while the server is away
            self.connected = False
            return seconds_connected

    def prometheus_text(self) -> str:
        lines = ["# HELP linuxcnc_hal_value Latest value of a watched HAL item.",
                 "# TYPE linuxcnc_hal_value gauge"]
        with self.lock:
            for name, text in sorted(self.values.items()):
                if text == "":
                    continue
                special = {"nan": "NaN", "inf": "+Inf", "-inf": "-Inf"}
                sample = special.get(text, repr(float(text)))
                label = name.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
                lines.append(f'linuxcnc_hal_value{{name="{label}"}} {sample}')
            lines += ["# HELP linuxcnc_hal_logger_connected 1 while the watch is open.",
                      "# TYPE linuxcnc_hal_logger_connected gauge",
                      f"linuxcnc_hal_logger_connected {int(self.connected)}"]
        return "\n".join(lines) + "\n"


def start_prometheus_endpoint(port: int, latest: LatestValues) -> None:
    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/metrics":
                self.send_error(404)
                return
            body = latest.prometheus_text().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # keep stderr for the logger's own messages

    # 127.0.0.1 only: the endpoint has no authentication.
    http_server = ThreadingHTTPServer(("127.0.0.1", port), MetricsHandler)
    threading.Thread(target=http_server.serve_forever, daemon=True).start()
    log(f"Prometheus metrics on http://127.0.0.1:{port}/metrics")


def resolve_names(stub, exact_names: list[str], patterns: list[str]) -> list[str]:
    """Exact names first, then every pin and signal matching a pattern."""
    names = list(exact_names)
    for pattern in patterns:
        pins = stub.QueryPins(hal_pb2.QueryPinsCommand(pattern=pattern), timeout=RPC_TIMEOUT)
        signals = stub.QuerySignals(hal_pb2.QuerySignalsCommand(pattern=pattern),
                                    timeout=RPC_TIMEOUT)
        for response in (pins, signals):
            if not response.success:
                raise ValueError(f"Query for '{pattern}' failed: {response.error}")
        matches = sorted({item.name for item in list(pins.pins) + list(signals.signals)})
        log(f"Pattern '{pattern}' matches {len(matches)} names")
        names += matches
    names = list(dict.fromkeys(names))  # drop duplicates, keep the order
    if not names:
        raise ValueError("No names to watch")
    if len(names) > MAX_WATCHED_NAMES:
        log(f"{len(names)} names; watching the first {MAX_WATCHED_NAMES}")
        names = names[:MAX_WATCHED_NAMES]
    return names


def check_connection(stream, stub, probe_name, watch_ended, failures) -> None:
    """Cancel a quiet watch whose server no longer answers."""
    while not watch_ended.wait(CONNECTION_CHECK_INTERVAL):
        try:
            # Only whether the server answers matters here. An answer with
            # success=false means the name is gone, and the watch then ends
            # on its own with INTERNAL.
            stub.GetValue(hal_pb2.GetValueCommand(name=probe_name), timeout=RPC_TIMEOUT)
        except grpc.RpcError as error:
            if error.code() in RETRYABLE_CODES:
                failures.append(error)
                stream.cancel()
                return
        except ValueError:
            return  # the channel was closed: the watch is over


def watch_and_write(stub, names, interval_ms, csv_writer, output_file, latest) -> None:
    """Write one row per value, then one per change, until the watch ends."""
    stream = stub.WatchValues(hal_pb2.WatchRequest(names=names, interval_ms=interval_ms))
    watch_ended = threading.Event()
    failures = []
    try:
        # The watch sends only changes, so read every value once first.
        # Opening the watch before this keeps the gap between the two short.
        first_rows = []
        for name in names:
            response = stub.GetValue(hal_pb2.GetValueCommand(name=name), timeout=RPC_TIMEOUT)
            if not response.success:
                raise ValueNotReadable(f"Cannot read '{name}': {response.error}")
            first_rows.append([now_iso(), name, value_to_text(response.value)])
        # Every value was read. If the server has not refused the watch by
        # now, write the rows, then show the values and "connected" to
        # Prometheus together, never one without the other.
        if stream.is_active():
            csv_writer.writerows(first_rows)
            output_file.flush()
            latest.connect({name: text for _, name, text in first_rows})
            log(f"Watching {len(names)} HAL items every {interval_ms} ms")
            threading.Thread(target=check_connection, daemon=True,
                             args=(stream, stub, names[0], watch_ended, failures)).start()

        for batch in stream:
            timestamp = now_iso()  # this machine's clock, like the rows above
            for change in batch.changes:
                text = value_to_text(change.new_value)
                csv_writer.writerow([timestamp, change.name, text])
                latest.update(change.name, text)
            output_file.flush()
    except grpc.RpcError as error:
        if failures and error.code() == grpc.StatusCode.CANCELLED:
            raise failures[0] from None  # cancelled by the connection check
        raise
    finally:
        watch_ended.set()
        stream.cancel()


def stop_on_sigterm(signum, frame):
    raise KeyboardInterrupt  # stop the same way as Ctrl+C


def main() -> int:
    parser = argparse.ArgumentParser(description="Log HAL values to CSV")
    parser.add_argument("--server", default="localhost:50051", help="host:port")
    parser.add_argument("-p", "--pin", action="append", default=[],
                        help="exact pin, signal or parameter name (repeatable; "
                             f"default {DEFAULT_PIN})")
    parser.add_argument("--pattern", action="append", default=[],
                        help="glob matched against pin and signal names at start (repeatable)")
    parser.add_argument("--interval-ms", type=int, default=100,
                        help="how often the server checks for changes, 1 to 60000")
    parser.add_argument("--output", help="CSV file to append to (default: stdout)")
    parser.add_argument("--prometheus-port", type=int,
                        help="serve the latest values on 127.0.0.1:PORT/metrics")
    args = parser.parse_args()
    if not args.pin and not args.pattern:
        args.pin = [DEFAULT_PIN]
    if "" in args.pattern:
        parser.error("an empty --pattern would match everything")
    if not MIN_INTERVAL_MS <= args.interval_ms <= MAX_INTERVAL_MS:
        parser.error("--interval-ms must be from 1 to 60000")

    signal.signal(signal.SIGTERM, stop_on_sigterm)
    output_file = open(args.output, "a", newline="") if args.output else sys.stdout
    csv_writer = csv.writer(output_file)
    if not args.output or output_file.tell() == 0:
        csv_writer.writerow(["timestamp", "name", "value"])
    latest = LatestValues()
    if args.prometheus_port:
        start_prometheus_endpoint(args.prometheus_port, latest)

    names = None
    watched_before = False  # after a good watch, retry every failure: LinuxCNC may be restarting
    retry_delay = FIRST_RETRY_DELAY
    try:
        while True:
            channel = grpc.insecure_channel(args.server)  # a new one per attempt
            stub = hal_pb2_grpc.HalServiceStub(channel)
            failure = None  # (text, whether it may pass once a watch has worked)
            try:
                if names is None:
                    names = resolve_names(stub, args.pin, args.pattern)
                watch_and_write(stub, names, args.interval_ms, csv_writer, output_file, latest)
                log("The watch ended without a status")
            except grpc.RpcError as error:
                reason = dict(error.trailing_metadata() or ()).get("linuxcnc-grpc-reason")
                if error.code() in RETRYABLE_CODES:
                    log(f"No watch: {error.code().name}: {error.details()} "
                        f"(linuxcnc-grpc-reason: {reason or 'none'})")
                else:
                    failure = (f"{error.code().name}: {error.details()}", True)
            except ValueNotReadable as error:
                failure = (str(error), True)
            except ValueError as error:  # no names, or a pattern query that failed
                failure = (str(error), False)
            finally:
                channel.close()
            if latest.disconnect() >= WATCH_ESTABLISHED_SECONDS:
                watched_before = True
                retry_delay = FIRST_RETRY_DELAY  # it worked before it failed
            if failure is not None:
                failure_text, passes_after_a_good_watch = failure
                # After a good watch, retry every failure: while LinuxCNC
                # restarts, its pins are missing for a moment.
                if not (watched_before and passes_after_a_good_watch):
                    log(f"Giving up: {failure_text}")
                    return 1
                log(f"No watch: {failure_text}")
            log(f"Reconnecting in {retry_delay:g} s")
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, MAX_RETRY_DELAY)
    except KeyboardInterrupt:
        log("Stopped")
        return 0
    finally:
        output_file.flush()
        if output_file is not sys.stdout:
            output_file.close()


if __name__ == "__main__":
    sys.exit(main())
