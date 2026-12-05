#!/usr/bin/env python3
"""Watch a LinuxCNC machine through linuxcnc-grpc and report job events.

Read-only: the program sends no commands. It needs a linuxcnc-grpc server 1.1
or newer. The guide that explains it:
https://doug.sh/docs/linuxcnc-grpc/guides/job-monitor/

Usage:
    python job_monitor.py --server localhost:50051
    python job_monitor.py --webhook https://hooks.example.com/cnc

Press Ctrl+C to stop.
"""

import argparse
import json
import queue
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime

import grpc
from linuxcnc_pb import linuxcnc_pb2, linuxcnc_pb2_grpc

RPC_TIMEOUT = 5.0  # seconds, for GetServerInfo
WEBHOOK_TIMEOUT = 5.0  # seconds, for each webhook POST
WEBHOOK_QUEUE_SIZE = 100  # events waiting for the webhook; more are dropped
MIN_RETRY_DELAY = 1.0  # seconds before the first reconnect
MAX_RETRY_DELAY = 30.0  # the delay doubles up to this
MIN_SILENCE_TIMEOUT = 30.0  # seconds without a status before the stream counts as dead
END_GRACE = 0.5  # seconds to wait for an error that explains the end of a run
MODE_CHECK_INTERVAL = 2.0  # seconds between checks that the server still reads errors anyway
STOP_CHECK_INTERVAL = 0.2  # seconds between looks at the stop flag
REASON_KEY = "linuxcnc-grpc-reason"
ERROR_TYPES = (linuxcnc_pb2.ErrorMessage.OPERATOR_ERROR, linuxcnc_pb2.ErrorMessage.NML_ERROR)


class ServerTooOld(Exception):
    """The server has no GetServerInfo RPC: it is older than 1.1."""


class Notifier:
    """Prints each event and, if a webhook URL is set, POSTs it as JSON.

    The POSTs are made by a worker thread from a bounded queue, so a slow
    webhook never holds up the thread that reads the status.
    """

    def __init__(self, webhook_url=None):
        self.webhook_url = webhook_url
        self.print_lock = threading.Lock()  # several threads report
        self.pending_posts = queue.Queue(maxsize=WEBHOOK_QUEUE_SIZE)
        if webhook_url:
            threading.Thread(target=self._post_pending, name="webhook", daemon=True).start()

    def report(self, event, message):
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.print_lock:
            print(f"{timestamp} {event}: {message}", flush=True)
        if not self.webhook_url:
            return
        try:
            self.pending_posts.put_nowait({"event": event, "message": message, "time": timestamp})
        except queue.Full:
            print(f"webhook is behind; {event} was not sent", file=sys.stderr, flush=True)

    def _post_pending(self):
        while True:
            payload = self.pending_posts.get()
            try:
                self.post(payload)
            finally:
                self.pending_posts.task_done()

    def post(self, payload):
        request = urllib.request.Request(
            self.webhook_url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT):
                pass
        except (OSError, ValueError) as error:  # URLError and timeouts are OSErrors
            print(f"webhook failed: {error}", file=sys.stderr, flush=True)

    def wait_until_sent(self, timeout):
        """Gives the worker up to timeout seconds to send what is queued."""
        deadline = time.monotonic() + timeout
        while self.pending_posts.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)


def is_running(status):
    """True while a program runs or is paused, False when none does, None if unknown."""
    task = status.task
    if (task.interp_state == linuxcnc_pb2.INTERP_STATE_UNSPECIFIED
            or task.task_mode == linuxcnc_pb2.TASK_MODE_UNSPECIFIED):
        return None  # the status says nothing: neither a start nor an end
    return (task.task_mode == linuxcnc_pb2.MODE_AUTO
            and task.interp_state != linuxcnc_pb2.INTERP_IDLE)


def is_paused(status):
    return status.task.interp_state == linuxcnc_pb2.INTERP_PAUSED


class JobTracker:
    """Follows one machine from status to status and returns the events.

    An event is an (event name, message) pair. clock is time.monotonic, or a
    stand-in for it in tests.
    """

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()  # the status, error and main threads all call in
        self.running = None  # None until a status says whether a program runs
        self.paused = False
        self.machine_state = None  # the last known task_state
        self.connection_id = ""
        self.older_connection_ids = set()
        self.run_started_at = None  # None when the start was not seen
        self.run_file = ""
        self.run_had_error = False
        self.pending_end = None  # (ended at, machine state, file, elapsed text), not yet reported
        self.interrupted_run_file = None  # the run in progress when the history broke
        self.interrupted_by_new_connection = False

    def is_from_an_older_connection(self, connection_id):
        """True for an error message read from a connection the server has since replaced."""
        with self.lock:
            return bool(connection_id) and connection_id in self.older_connection_ids

    def note_error(self):
        """Marks the run as failed."""
        with self.lock:
            self.run_had_error = True

    def update(self, status):
        with self.lock:
            events = self._due_end(force=False)
            if status.connection_id and status.connection_id != self.connection_id:
                if self.connection_id:
                    # The server connected to LinuxCNC again: what came before is another history.
                    self.older_connection_ids.add(self.connection_id)
                    events += self._break_history()
                    self.interrupted_by_new_connection = True
                self.connection_id = status.connection_id
            # The machine state is compared on its own, also across a break.
            events += self._machine_state_events(status.task.task_state)
            running = is_running(status)
            if running is not None:
                events += self._program_events(status, running)
            return events

    def connection_lost(self):
        """The statuses stopped coming: the next one starts from a new baseline."""
        with self.lock:
            return self._break_history()

    def due_events(self, force=False):
        """The end of a run whose grace time has passed (or any end, with force)."""
        with self.lock:
            return self._due_end(force)

    def _break_history(self):
        events = self._due_end(force=True)
        if self.running:
            self.interrupted_run_file = self.run_file
        self.running = None
        self.run_started_at = None  # no elapsed time and no error flag across a break
        self.run_had_error = False
        return events

    def _machine_state_events(self, machine_state):
        if machine_state == linuxcnc_pb2.TASK_STATE_UNSPECIFIED:
            return []
        previous_machine_state, self.machine_state = self.machine_state, machine_state
        if previous_machine_state is None or machine_state == previous_machine_state:
            return []
        if machine_state == linuxcnc_pb2.STATE_ESTOP:
            return [("estop", "E-stop is active")]
        if machine_state in (linuxcnc_pb2.STATE_ESTOP_RESET, linuxcnc_pb2.STATE_OFF):
            return [("machine-off", "The machine is off")]
        return [("machine-on", "The machine is on")]

    def _program_events(self, status, running):
        if self.running is None:  # the first status, or the first after a break
            events = self._take_baseline(status, running)
        else:
            events = self._compare(status, running)
        self.running = running
        self.paused = is_paused(status)
        return events

    def _take_baseline(self, status, running):
        events = []
        interrupted_run_file = self.interrupted_run_file
        same_run_goes_on = (running and not self.interrupted_by_new_connection
                            and status.task.file == interrupted_run_file)
        if interrupted_run_file is not None and not same_run_goes_on:
            events.append(("program-unknown",
                           f"{interrupted_run_file} was running; its outcome is unknown"))
        self.interrupted_run_file = None
        self.interrupted_by_new_connection = False
        self._start_run(status, start_seen=False)
        return events

    def _compare(self, status, running):
        """What changed since the last status that said whether a program runs."""
        events = []
        if running and not self.running:
            events += self._due_end(force=True)  # an earlier end still held back
            self._start_run(status, start_seen=True)
            events.append(("program-started", f"Started {self.run_file}"))
        elif self.running and not running:
            self._end_of_run()  # reported END_GRACE later, as finished or stopped
        elif running and is_paused(status) != self.paused:
            if is_paused(status):
                events.append(("program-paused", f"Paused at line {status.task.motion_line}"))
            else:
                events.append(("program-resumed", "Resumed"))
        return events

    def _start_run(self, status, start_seen):
        self.run_started_at = self.clock() if start_seen else None
        self.run_file = status.task.file
        self.run_had_error = False

    def _end_of_run(self):
        elapsed = ""
        if self.run_started_at is not None:
            minutes, seconds = divmod(int(self.clock() - self.run_started_at), 60)
            elapsed = f" after {minutes} min {seconds} s"
        # Not reported yet: the error that ended the run can arrive a moment later.
        self.pending_end = (self.clock(), self.machine_state, self.run_file, elapsed)

    def _due_end(self, force):
        """The end of the last run, once END_GRACE has passed (or now, if force)."""
        if self.pending_end is None:
            return []
        ended_at, machine_state, run_file, elapsed = self.pending_end
        if not force and self.clock() - ended_at < END_GRACE:
            return []
        self.pending_end = None
        if self.run_had_error or machine_state not in (linuxcnc_pb2.STATE_ON, None):
            return [("program-stopped", f"{run_file} stopped{elapsed}")]
        return [("program-finished", f"{run_file} finished{elapsed}")]


def describe_failure(error):
    """Turns the error that ended a call into a sentence for the operator."""
    reason = dict(error.trailing_metadata() or ()).get(REASON_KEY)
    if error.code() == grpc.StatusCode.UNAVAILABLE and reason == "not-connected":
        return "The server is waiting for LinuxCNC to start"
    if error.code() == grpc.StatusCode.UNAVAILABLE and reason == "linuxcnc-gone":
        return "LinuxCNC shut down or restarted; the server is stopping"
    if error.code() == grpc.StatusCode.UNAVAILABLE and reason is None:
        return f"Cannot reach the server, or no reason given ({error.details()})"
    return f"{error.code().name}: {error.details()}"


class Monitor:
    def __init__(self, server, interval_ms, notifier):
        self.server = server
        self.interval_ms = interval_ms
        self.notifier = notifier
        self.tracker = JobTracker()
        self.stop_requested = False  # set by Ctrl+C or SIGTERM; the handler does nothing else
        self.server_instance = ""
        self.outage_reported = False
        self.connected_once = False
        self.silence_timeout = max(MIN_SILENCE_TIMEOUT, 2 * interval_ms / 1000 + 5)

    def request_stop(self, signal_number=None, frame=None):
        self.stop_requested = True

    def report_all(self, events):
        for event, message in events:
            self.notifier.report(event, message)

    def wait_unless_stopped(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.stop_requested and time.monotonic() < deadline:
            time.sleep(min(STOP_CHECK_INTERVAL, max(0.0, deadline - time.monotonic())))

    def run(self):
        retry_delay = MIN_RETRY_DELAY
        while not self.stop_requested:
            received_status, failure = self.run_session()
            if self.stop_requested:
                break
            # An outage breaks the run history: report an end still held back, start over later.
            self.report_all(self.tracker.connection_lost())
            if failure and not self.outage_reported:
                self.notifier.report("connection-lost", failure)
                self.outage_reported = True
            if received_status:
                retry_delay = MIN_RETRY_DELAY
            self.wait_unless_stopped(retry_delay)
            retry_delay = min(retry_delay * 2, MAX_RETRY_DELAY)
        self.report_all(self.tracker.due_events(force=True))

    def run_session(self):
        """Streams until the status stream ends. Returns (received a status, failure text)."""
        channel = grpc.insecure_channel(self.server)
        stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(channel)
        try:
            info = stub.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest(), timeout=RPC_TIMEOUT)
        except grpc.RpcError as error:
            channel.close()
            if error.code() == grpc.StatusCode.UNIMPLEMENTED:
                raise ServerTooOld() from None
            return False, describe_failure(error)
        if info.server_instance and self.server_instance and info.server_instance != self.server_instance:
            self.notifier.report("server-restarted", "The server was restarted")
        self.server_instance = info.server_instance or self.server_instance

        session_over = threading.Event()
        status_stream = stub.StreamStatus(linuxcnc_pb2.StreamStatusRequest(interval_ms=self.interval_ms))
        # Only read errors when the server reads them anyway; see the guide.
        error_stream = None
        if info.error_channel_mode == "always":
            error_stream = stub.StreamErrors(linuxcnc_pb2.StreamErrorsRequest())
            threading.Thread(target=self.read_errors, args=(error_stream,), daemon=True).start()
            threading.Thread(target=self.recheck_error_mode, args=(stub, error_stream, session_over),
                             daemon=True).start()

        session = {"last_status_at": time.monotonic(), "received": False, "failure": None}
        status_thread = threading.Thread(target=self.read_statuses, args=(status_stream, session), daemon=True)
        status_thread.start()
        silence_reported = False
        while status_thread.is_alive() and not self.stop_requested:
            status_thread.join(timeout=STOP_CHECK_INTERVAL)
            self.report_all(self.tracker.due_events())  # an end of run whose grace time has passed
            silent_for = time.monotonic() - session["last_status_at"]
            if silent_for > self.silence_timeout and not silence_reported:
                session["failure"] = f"No status for {silent_for:.0f} s"
                silence_reported = True
                status_stream.cancel()  # reconnect: the connection may be dead
        session_over.set()
        status_stream.cancel()
        if error_stream is not None:
            error_stream.cancel()
        status_thread.join()
        channel.close()
        return session["received"], session["failure"]

    def recheck_error_mode(self, stub, error_stream, session_over):
        """Closes the error stream once the server no longer reads errors all the time.

        A server that connected to LinuxCNC during a program reports "always"
        until it has read the INI file. If the machine has a GUI, the mode then
        becomes "on-demand", and an open StreamErrors would take the GUI's messages.
        """
        while not session_over.wait(MODE_CHECK_INTERVAL):
            try:
                info = stub.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest(), timeout=RPC_TIMEOUT)
            except grpc.RpcError:
                continue  # the status stream reports a lost connection
            except ValueError:
                return  # the channel was closed: the session is over
            if info.error_channel_mode != "always":
                error_stream.cancel()  # the GUI reads errors now: leave them to it
                return

    def read_statuses(self, status_stream, session):
        try:
            for status in status_stream:
                session["last_status_at"] = time.monotonic()
                if not session["received"]:
                    session["received"] = True
                    if self.outage_reported or not self.connected_once:
                        self.report_connected(status)
                self.report_all(self.tracker.update(status))
            session["failure"] = session["failure"] or "The server ended the status stream"
        except grpc.RpcError as error:
            # CANCELLED is ours when we stop or the stream went silent; any other is a failure.
            if not (error.code() == grpc.StatusCode.CANCELLED and (self.stop_requested or session["failure"])):
                session["failure"] = describe_failure(error)

    def read_errors(self, error_stream):
        try:
            for error_message in error_stream:
                if self.tracker.is_from_an_older_connection(error_message.connection_id):
                    continue  # it belongs to a history that is over
                kind = linuxcnc_pb2.ErrorMessage.ErrorType.Name(error_message.type)
                if error_message.type in ERROR_TYPES:
                    self.tracker.note_error()
                    self.notifier.report("error", f"{kind}: {error_message.message}")
                else:
                    self.notifier.report("message", f"{kind}: {error_message.message}")
        except grpc.RpcError as error:
            # The status stream reports a lost connection; say only what is new here.
            if error.code() not in (grpc.StatusCode.CANCELLED, grpc.StatusCode.UNAVAILABLE):
                print(f"error stream ended: {describe_failure(error)}", file=sys.stderr, flush=True)

    def report_connected(self, status):
        self.outage_reported = False
        self.connected_once = True
        machine_state = linuxcnc_pb2.TaskState.Name(status.task.task_state)
        running = is_running(status)
        if running is None:
            activity = "program state unknown"
        else:
            activity = f"running {status.task.file}" if running else "no program running"
        self.notifier.report("connected", f"Connected to {self.server}: {machine_state}, {activity}")


def webhook_url_problem(webhook_url):
    """Why the URL cannot be used, or None."""
    try:
        parts = urllib.parse.urlsplit(webhook_url)
        parts.port  # raises ValueError for a port that is not a number
    except ValueError as error:
        return str(error)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "it must look like https://host/path"
    return None


def main():
    parser = argparse.ArgumentParser(description="Report LinuxCNC job events. Sends no commands.")
    parser.add_argument("--server", default="localhost:50051", help="host:port of the server")
    parser.add_argument("--webhook", help="URL to POST each event to as JSON")
    parser.add_argument("--interval-ms", type=int, default=250, help="status interval, 1 to 60000")
    args = parser.parse_args()
    if not 1 <= args.interval_ms <= 60000:
        parser.error("--interval-ms must be from 1 to 60000")
    if args.webhook is not None and webhook_url_problem(args.webhook):
        parser.error(f"--webhook {args.webhook!r}: {webhook_url_problem(args.webhook)}")

    notifier = Notifier(args.webhook)
    monitor = Monitor(args.server, args.interval_ms, notifier)
    for signal_number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signal_number, monitor.request_stop)
    try:
        monitor.run()
    except ServerTooOld:
        print(f"The server at {args.server} has no GetServerInfo RPC. "
              "job_monitor.py needs a linuxcnc-grpc server 1.1 or newer.", file=sys.stderr, flush=True)
        return 1
    notifier.wait_until_sent(WEBHOOK_TIMEOUT)
    print("Stopped.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
