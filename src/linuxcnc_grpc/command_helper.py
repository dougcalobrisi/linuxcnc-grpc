"""
Sending LinuxCNC commands through a helper process.

A ``linuxcnc.command()`` method writes its message to LinuxCNC's command
queue and then waits up to 5 seconds for the task to echo it, without
releasing the interpreter lock. With a task that does not answer, a send
made in the server's own process therefore stalls every thread of the
server. Here the send is made by a child process
(command_helper_process.py) and the server's thread waits on a pipe, which
releases the interpreter lock.

``HelperCommandChannel`` is what the servicer's handlers call in place of a
``linuxcnc.command()``: ``channel.mode(3)`` is forwarded to the helper and
returns, or raises, what the call did there.

This module does not import ``linuxcnc``; the exception type to raise for a
``linuxcnc.error`` in the helper is passed in.
"""

import builtins
import json
import logging
import math
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import nml_file

logger = logging.getLogger(__name__)

# The helper's program, run as a script with the server's own interpreter.
HELPER_SCRIPT_PATH = str(Path(__file__).with_name("command_helper_process.py"))
# How the helper is told which NML file to use, and that it must not check
# the status before it reports ready (command_helper_process.py).
NML_FILE_OPTION = "--nml-file"
WITHOUT_STATUS_CHECK_OPTION = "--without-status-check"
# Longest wait for the helper's first line. Starting took 14 to 23 ms on
# the simulator; this only bounds a helper that hangs. A command (a stop
# included) that needs a new helper can wait this long for it. A helper
# started for a stop makes no status read before it is ready.
HELPER_START_TIMEOUT = 5.0  # seconds
# How often a helper that ends before it writes anything (killed or crashed
# while starting) is started. Seen only on a loaded macOS test machine,
# rarely, with gRPC busy in the server when the helper was forked (not in
# 500 starts on Linux); once more is enough to get past it, and a helper
# that answers (ready or not) is never retried.
HELPER_START_ATTEMPTS = 2
# Longest wait for one reply. LinuxCNC gives up on a message after 5 seconds
# and no command method sends more than two, so a helper that has not
# answered by now is not in a send any more.
HELPER_REPLY_TIMEOUT = 30.0  # seconds
# Longest wait for one request to be written to the helper. The helper is
# idle and reading whenever a request is written (commands go one at a
# time), so this only bounds a helper that has stopped reading; without it
# a request larger than the pipe buffer would block for ever, holding the
# command lock.
HELPER_WRITE_TIMEOUT = 5.0  # seconds
# Longest wait, once a request is in the pipe, for the helper's "started"
# line, which it writes before it calls into LinuxCNC. A helper that is
# reading answers within a millisecond. When the wait ends without the
# line, the pipe is looked at once more without waiting; still nothing, and
# the helper (stopped, or not reading) is killed. If its pipe then holds
# nothing at all, LinuxCNC was given nothing.
HELPER_CALL_START_TIMEOUT = 1.0  # seconds
# How often a write that waits for the pipe looks whether it should give up
# (see HelperCommandChannel.give_up_writing).
HELPER_WRITE_LOOK_INTERVAL = 0.05  # seconds
# How long an idle helper gets to end after its pipe was closed.
HELPER_EXIT_WAIT = 0.5  # seconds

# What an admission gate (HelperCommandChannel.admission_gate) answers for
# a message about to be handed to a helper.
ADMIT_THROUGH_CURRENT_HELPER = "send"
ADMIT_THROUGH_FRESH_HELPER = "send through a helper started now"
REFUSE = "refuse"
# Rounds of "ask the gate, make a helper ready, ask again" before giving up.
# The gate's answer changes at most once, so two always suffice.
MAX_ADMISSION_ROUNDS = 3

COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE = (
    "The command helper process stopped while it had the command; the "
    "command may have been sent to LinuxCNC. Check the status before "
    "sending it again"
)


class CommandNotHandedOver(RuntimeError):
    """The request did not reach a helper, so nothing was sent to LinuxCNC."""


LINUXCNC_NOT_SUPPORTED_MESSAGE = (
    "LinuxCNC 2.9 or newer is required: this LinuxCNC's Python module has no command.serial"
)


class LinuxCNCNotSupported(RuntimeError):
    """
    The linuxcnc module has no usable ``command.serial`` (LinuxCNC 2.8 and
    older). The server tells its commands apart by that serial, and does
    not connect without it. Raised where a command channel is created: by
    a helper whose ready message carries no serial, and by the servicer's
    connect in-process.
    """


class CommandHelperLost(RuntimeError):
    """
    The helper died, or its pipe broke, after it was handed a request.

    The helper writes to LinuxCNC before it answers, so a missing answer
    does not mean the command was not sent.
    """


class CommandHelperNotRunning(CommandNotHandedOver):
    """
    No helper is running for a command that is not a stop. Such a command
    never starts one itself (the start, with its status check, can take
    seconds, and it would hold the turn meanwhile): the caller gives the
    turn back, starts one with restart_if_lost(), and tries again.
    """


class _WriteGaveUp(TimeoutError):
    """A request write ended early because give_up() said so; its text is the reason."""


class CommandHelperDidNotStart(CommandNotHandedOver):
    """
    The helper had the request but never began the call: no "started" line
    came within HELPER_CALL_START_TIMEOUT (or it ended), it is dead, and its
    pipe held nothing after the request. It writes that line before it
    calls into LinuxCNC, so nothing was sent.
    """


class CommandHelperEndedSilently(CommandHelperLost):
    """
    The helper ended before it wrote anything at all: killed or crashed
    while starting, before it could say whether it reached LinuxCNC.
    """


class _NoLineInTime(CommandHelperLost):
    """No complete line came from the helper within the wait."""


class _HelperEndedBeforeALine(CommandHelperLost):
    """The helper's pipe reached end of file before a complete line."""


def _parsed_reply(line: bytes) -> dict:
    """A line from the helper as a JSON object; CommandHelperLost if it is not one."""
    try:
        reply = json.loads(line)
    except ValueError:
        raise CommandHelperLost("the helper sent something that is not a reply") from None
    if not isinstance(reply, dict):
        raise CommandHelperLost("the helper sent something that is not a reply")
    return reply


class _HelperProcess:
    """One helper process and the two pipes to it."""

    def __init__(self, helper_argv: list[str]):
        # The server's interpreter and environment, as the reachability
        # check uses (a child without HOME could not reach LinuxCNC). A
        # session of its own, so a Ctrl+C in the server's terminal does not
        # reach it. Unbuffered pipes: every request is one write.
        self._popen = subprocess.Popen(
            helper_argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
            bufsize=0,
        )
        # Writes must be able to give up (see write_request).
        os.set_blocking(self._popen.stdin.fileno(), False)
        self._unread_reply_bytes = bytearray()
        self._any_reply_read = False
        self.process_id = self._popen.pid
        # Started for an ADMIT_THROUGH_FRESH_HELPER decision, so it is not
        # attached to anything older than that decision.
        self.started_for_fresh_messages = False
        # Started for a stop, without the status check: used for that stop
        # only, then taken off the channel (detach_helper_started_for_a_stop).
        self.started_without_status_check = False
        # Set by the servicer (confirm_attachment) once a check of its shared
        # memory segments passed after this helper had started: a LinuxCNC
        # that started again before then would have removed them. Until then
        # a message it writes is not claimed for the connection
        # (CommandResponse.connection_id).
        self.attachment_verified = False
        # command.serial in the helper after its latest call (None if the
        # bindings have none).
        self.command_serial: int | None = None

    def is_running(self) -> bool:
        return self._popen.poll() is None

    @property
    def exit_status(self):
        """The exit status once it has ended (negative: the signal), else None."""
        return self._popen.poll()

    def write_request(self, request_line: bytes, timeout: float, give_up=None) -> None:
        """
        Write one request line, giving up after ``timeout`` seconds, or as
        soon as ``give_up()`` (asked every HELPER_WRITE_LOOK_INTERVAL while
        the pipe is full) returns a reason (a text).

        Raises OSError if the pipe is broken, TimeoutError (an OSError) if
        the helper does not take the whole line in time or the write gave
        up. The line ends with its only newline, and os.write() reports
        exactly what it wrote, so when this raises, the newline has not been
        written and the helper, which acts only on a complete line, cannot
        act on the request.
        """
        request_descriptor = self._popen.stdin.fileno()
        writability_poller = select.poll()
        writability_poller.register(request_descriptor, select.POLLOUT)
        deadline = time.monotonic() + timeout
        bytes_written = 0
        waited_for_room = False
        while bytes_written < len(request_line):
            # Checked before every write but the first, also after a write
            # that made progress: a helper that takes a little at a time
            # must not keep this past the deadline. Once the whole line is
            # written the loop ends, and the request is handed over.
            seconds_remaining = deadline - time.monotonic()
            if bytes_written > 0 and seconds_remaining <= 0:
                raise TimeoutError(
                    f"the helper took {bytes_written} of {len(request_line)} bytes "
                    f"in {timeout:g} s"
                )
            if (waited_for_room or bytes_written > 0) and give_up is not None:
                # Asked again right before every write but the first (after
                # a wait for room, or a write that took part of the line): a
                # stop accepted meanwhile must not find the rest of this
                # line, newline included, written after it.
                reason_to_give_up = give_up()
                if reason_to_give_up:
                    raise _WriteGaveUp(reason_to_give_up)
            try:
                bytes_written += os.write(request_descriptor, request_line[bytes_written:])
                continue
            except BlockingIOError:
                pass
            if seconds_remaining <= 0:
                raise TimeoutError(
                    f"the helper took {bytes_written} of {len(request_line)} bytes "
                    f"in {timeout:g} s"
                )
            reason_to_give_up = give_up() if give_up is not None else None
            if reason_to_give_up:
                raise _WriteGaveUp(reason_to_give_up)
            writability_poller.poll(
                math.ceil(min(seconds_remaining, HELPER_WRITE_LOOK_INTERVAL) * 1000)
            )
            waited_for_room = True

    def read_line(self, timeout: float) -> bytes:
        """
        Read one line (without its newline), waiting at most ``timeout``
        seconds.

        The wait is a poll() on the pipe, which releases the interpreter
        lock. (Not select(): it fails for a descriptor numbered 1024 or
        more, which a helper started in a busy server can get.) Raises
        _NoLineInTime, _HelperEndedBeforeALine (end of file; what it wrote
        of a line stays unread), or CommandHelperLost if the read failed.
        """
        reply_descriptor = self._popen.stdout.fileno()
        reply_poller = select.poll()
        reply_poller.register(reply_descriptor, select.POLLIN)
        deadline = time.monotonic() + timeout
        while b"\n" not in self._unread_reply_bytes:
            seconds_remaining = deadline - time.monotonic()
            if seconds_remaining <= 0:
                raise _NoLineInTime("no reply in time")
            # poll() takes milliseconds; rounded up so a short remainder
            # is not a busy loop of zero-length waits.
            if not reply_poller.poll(math.ceil(seconds_remaining * 1000)):
                continue
            try:
                chunk = os.read(reply_descriptor, 65536)
            except OSError as read_error:
                raise CommandHelperLost(f"reading the reply failed: {read_error}") from None
            if not chunk:
                if not self._unread_reply_bytes and not self._any_reply_read:
                    raise CommandHelperEndedSilently("the helper process ended")
                raise _HelperEndedBeforeALine("the helper process ended")
            self._unread_reply_bytes.extend(chunk)
        self._any_reply_read = True
        line, _, remaining_bytes = bytes(self._unread_reply_bytes).partition(b"\n")
        self._unread_reply_bytes = bytearray(remaining_bytes)
        return line

    def read_reply(self, timeout: float) -> dict:
        """
        Read one reply line, waiting at most ``timeout`` seconds. Raises
        CommandHelperLost if the helper ended, sent something that is not a
        reply, or did not answer in time (see read_line).
        """
        return _parsed_reply(self.read_line(timeout))

    def line_already_written(self) -> bytes | None:
        """
        A complete line the helper has written by now, without waiting: from
        what was read already, else from one read of what the pipe holds.
        None if there is no complete line. Raises CommandHelperLost if the
        read failed.
        """
        if b"\n" not in self._unread_reply_bytes:
            reply_descriptor = self._popen.stdout.fileno()
            reply_poller = select.poll()
            reply_poller.register(reply_descriptor, select.POLLIN)
            if reply_poller.poll(0):
                try:
                    chunk = os.read(reply_descriptor, 65536)
                except OSError as read_error:
                    raise CommandHelperLost(f"reading the reply failed: {read_error}") from None
                self._unread_reply_bytes.extend(chunk)
        if b"\n" not in self._unread_reply_bytes:
            return None
        line, _, remaining_bytes = bytes(self._unread_reply_bytes).partition(b"\n")
        self._unread_reply_bytes = bytearray(remaining_bytes)
        return line

    def kill_and_read_the_rest(self) -> bytes:
        """
        Kill the process, wait until it has ended, and return everything it
        wrote that has not been read. The kill comes first, so nothing can
        be written after the read. Raises CommandHelperLost if the process
        could not be ended (nothing is certain then) or the read failed.
        """
        if self._popen.poll() is None:
            self._popen.kill()
        try:
            self._popen.wait(timeout=HELPER_EXIT_WAIT)
        except subprocess.TimeoutExpired:
            raise CommandHelperLost(
                f"the helper (pid {self.process_id}) could not be ended"
            ) from None
        reply_descriptor = self._popen.stdout.fileno()
        os.set_blocking(reply_descriptor, False)
        while True:
            try:
                chunk = os.read(reply_descriptor, 65536)
            except BlockingIOError:
                break
            except OSError as read_error:
                raise CommandHelperLost(f"reading the reply failed: {read_error}") from None
            if not chunk:
                break
            self._unread_reply_bytes.extend(chunk)
        rest = bytes(self._unread_reply_bytes)
        self._unread_reply_bytes = bytearray()
        return rest

    def end(self, kill_now: bool = False) -> None:
        """
        End the process and collect its exit status.

        Closes the request pipe, which is how the helper is told to end.
        Call only for a helper that is not in a call, or (``kill_now``) for
        one that has failed: a helper that does not end by itself is killed,
        and one in the middle of a send to LinuxCNC must not be.
        """
        for pipe in (self._popen.stdin, self._popen.stdout):
            try:
                pipe.close()
            except OSError:
                pass
        if not kill_now:
            try:
                self._popen.wait(timeout=HELPER_EXIT_WAIT)
                return
            except subprocess.TimeoutExpired:
                logger.warning(
                    f"Command helper (pid {self.process_id}) did not end after its "
                    "pipe was closed; killing it"
                )
        if self._popen.poll() is None:
            self._popen.kill()
        try:
            self._popen.wait(timeout=HELPER_EXIT_WAIT)
        except subprocess.TimeoutExpired:
            logger.error(f"Command helper (pid {self.process_id}) could not be ended")


class HelperCommandChannel:
    """
    Stands in for ``linuxcnc.command()``; every call is made by the helper.

    One thread at a time may send (the servicer's command lock sees to
    that). ``close()`` may be called from any thread at any time.

    ``serial`` is the serial of the last message LinuxCNC took through this
    channel, like ``linuxcnc.command().serial``: it changes when a write to
    LinuxCNC succeeded and stays when the write failed. Replacing the helper
    process does not change it. None only before the first helper started
    (a helper without one is refused: LinuxCNCNotSupported).

    ``messages_taken`` counts the messages LinuxCNC took during the current
    command (since ``begin_command()``). That, and not a comparison of
    ``serial`` before and after, tells whether a command reached LinuxCNC:
    a helper started during the command counts from its own serial, and a
    LinuxCNC that was restarted counts from the start again, so the serial
    it hands out can equal the one from before.

    A helper that is gone is replaced: by ``begin_command()`` before a
    command, and by ``restart_if_lost()`` after one. Starting a helper is
    safe while LinuxCNC may be down, because the helper makes the
    connection check itself and a failed check costs only that process.
    A helper started for a stop (``begin_command(for_a_stop=True)``) skips
    the status poll of that check (see command_helper_process): it is ready
    once its command channel is open, which does not show that LinuxCNC
    runs; a write that LinuxCNC does not take is seen from the serial
    instead. After ``close()`` a helper
    is started for each call that still arrives (a stop, or the rest of a
    command that had begun) and ended after it.
    """

    def __init__(
        self,
        linuxcnc_error_type: type = RuntimeError,
        helper_argv: list[str] | None = None,
        nml_file_path: str | None = None,
    ):
        self._linuxcnc_error_type = linuxcnc_error_type
        self._helper_argv = (
            list(helper_argv) if helper_argv is not None
            else [sys.executable, HELPER_SCRIPT_PATH]
        )
        # The server's private copy of the NML file, passed to every helper
        # (it does not make one of its own; see nml_file). None: the
        # linuxcnc module's default file.
        self._nml_file_path = nml_file_path
        self._process: _HelperProcess | None = None
        self._serial: int | None = None
        self._next_request_id = 1
        self._closed = False
        self._call_in_flight = False
        # Asked under _process_lock right before every request is handed to
        # a helper, with no argument; answers (decision, refusal text). The
        # one place where "may this message go out, and through which
        # helper" is decided (the servicer sets it; see
        # LinuxCNCServiceServicer._admit_helper_message). None admits all.
        self.admission_gate = None
        # Asked, with no argument, while a request of a command that is not a
        # stop waits for room in the helper's pipe: a text ends the wait (the
        # request is not sent; the text is the refusal), None goes on. The
        # servicer gives one when a stop has overtaken the command. Unset, a
        # write gives up only after HELPER_WRITE_TIMEOUT.
        self.give_up_writing = None
        # Called with the process id of a helper that ended, or was killed,
        # after it had a whole request and without a reply that says what it
        # did: it may have died inside its call to LinuxCNC. Called only
        # once its exit has been collected. The servicer logs it if the
        # helper left a buffer's semaphore taken
        # (LinuxCNCServiceServicer._log_buffers_held_by_a_dead_helper).
        # Called by the thread of the call, which holds the turn.
        self.on_helper_killed_in_a_call = None
        # Whether the command in progress is a stop: a helper started for
        # it skips the status check (see begin_command).
        self._current_command_is_a_stop = False
        # Guards _process, _call_in_flight and the request pipe. Never held
        # while waiting for a reply.
        self._process_lock = threading.Lock()
        # Kept for the command in progress; reset by begin_command().
        self.requests_handed_over = 0
        self.messages_taken = 0
        self.helper_was_lost = False
        # Whether the last message LinuxCNC took in this command was written
        # by a helper whose attachment no check has confirmed: one started
        # for a stop without the status check, or a checked one started
        # (restart_if_lost) after the last check of the shared memory
        # segments. Recorded from the process that answered, at its reply,
        # so a helper another thread installs afterwards does not change it.
        self.last_message_taken_through_unverified_helper = False

    @property
    def serial(self) -> int | None:
        return self._serial

    @property
    def process_id(self) -> int | None:
        """The running helper's process id, or None."""
        process = self._process
        return process.process_id if process is not None else None

    @property
    def closed(self) -> bool:
        return self._closed

    def start(self) -> None:
        """
        Start the first helper. Raises CommandNotHandedOver if it cannot be
        started or cannot reach LinuxCNC.
        """
        with self._process_lock:
            self._start_process(without_status_check=False)
            self._serial = self._process.command_serial

    def _start_process(self, without_status_check: bool) -> None:
        """Start a helper and wait until it is ready. Caller holds _process_lock."""
        self._process = self._new_ready_process(without_status_check)

    def _new_ready_process(self, without_status_check: bool) -> "_HelperProcess":
        """
        Start a helper process and wait until it is ready; returns it
        without making it the channel's. Raises CommandNotHandedOver.
        Needs no lock, so it can run outside _process_lock.
        """
        started = time.monotonic()
        # LinuxCNC reads the file when the helper opens its channels; a copy
        # that is no longer safe to use is replaced by a fresh one first.
        self._nml_file_path = nml_file.ensure_present(self._nml_file_path)
        helper_argv = list(self._helper_argv)
        if self._nml_file_path is not None:
            helper_argv += [NML_FILE_OPTION, self._nml_file_path]
        if without_status_check:
            helper_argv.append(WITHOUT_STATUS_CHECK_OPTION)
        for attempt in range(1, HELPER_START_ATTEMPTS + 1):
            try:
                process = _HelperProcess(helper_argv)
            except OSError as spawn_error:
                raise CommandNotHandedOver(
                    f"The command helper process could not be started: {spawn_error}"
                ) from None
            try:
                ready_message = process.read_reply(HELPER_START_TIMEOUT)
                break
            except CommandHelperEndedSilently as start_error:
                process.end(kill_now=True)
                if attempt < HELPER_START_ATTEMPTS:
                    logger.warning(
                        f"Command helper (pid {process.process_id}) ended before it said "
                        f"anything (exit status {process.exit_status}); starting it once more"
                    )
                    continue
                raise CommandNotHandedOver(
                    f"The command helper process did not start: {start_error}"
                ) from None
            except CommandHelperLost as start_error:
                process.end(kill_now=True)
                raise CommandNotHandedOver(
                    f"The command helper process did not start: {start_error}"
                ) from None
            except BaseException:
                # Anything else (an interrupt, an unexpected error) is raised
                # as it is, but the child must not outlive it: nothing refers
                # to it yet, so nothing else could ever end it.
                process.end(kill_now=True)
                raise
        if ready_message.get("ready") is not True:
            process.end(kill_now=True)
            raise CommandNotHandedOver(
                "The command helper process could not connect to LinuxCNC: "
                f"{ready_message.get('error')}"
            )
        process.command_serial = _int32_or_none(ready_message.get("serial"))
        if process.command_serial is None:
            process.end(kill_now=True)
            raise LinuxCNCNotSupported(LINUXCNC_NOT_SUPPORTED_MESSAGE)
        process.started_without_status_check = without_status_check
        logger.info(
            f"Command helper started (pid {process.process_id}) in "
            f"{(time.monotonic() - started) * 1000:.0f} ms"
            + (" for a stop, without a status check" if without_status_check else "")
        )
        return process

    def _process_ready_for_a_call(self, without_status_check: bool | None = None) -> _HelperProcess:
        """
        The running helper, started first if there is none (for a stop
        without the status check; without_status_check None means "as the
        command in progress needs").

        Caller holds _process_lock. Raises CommandNotHandedOver.
        """
        if without_status_check is None:
            without_status_check = self._current_command_is_a_stop
        process = self._process
        if process is not None and process.is_running() and (
            without_status_check or not process.started_without_status_check
        ):
            return process
        if not without_status_check:
            # A command that is not a stop does not start a helper while it
            # holds the turn (nor after close()), nor use one started for a
            # stop without the status check (see CommandHelperNotRunning).
            raise CommandHelperNotRunning(
                "No command helper process that has passed its status check is running; "
                "the command was not sent"
            )
        if process is not None:
            logger.warning(
                f"Command helper (pid {process.process_id}) has ended; starting another"
            )
            self._process = None
            process.end(kill_now=True)
        self._start_process(without_status_check)
        return self._process

    def begin_command(self, for_a_stop: bool = False) -> None:
        """
        Prepare for one command: have a helper running, forget the counts
        of the previous command.

        Raises CommandHelperNotRunning for a command that is not a stop and
        finds no helper (it never starts one; see there). For a stop nothing
        is started here: its call starts one if needed, without the status
        check, once the admission gate has said which kind it needs.
        """
        self._current_command_is_a_stop = for_a_stop
        self.requests_handed_over = 0
        self.messages_taken = 0
        self.helper_was_lost = False
        self.last_message_taken_through_unverified_helper = False
        if self._closed or for_a_stop:
            # A stop's helper is chosen once, at its call, where the
            # admission gate decides which helper it may use (see
            # _decide_process_for_this_message).
            return
        with self._process_lock:
            self._process_ready_for_a_call()
            if self._closed:
                # close() came during the start and left the helper to us.
                self._end_idle_process()

    def has_running_helper(self) -> bool:
        """
        Whether a helper a command that is not a stop may use is running:
        one that passed its status check. Takes no lock (a holder of the
        turn asks it; see LinuxCNCServiceServicer._preparation_still_holds).
        """
        process = self._process
        return (
            process is not None
            and not process.started_without_status_check
            and process.is_running()
        )

    def helper_for_an_attachment_check(self) -> "_HelperProcess | None":
        """
        The helper a check of the shared memory segments about to begin can
        confirm (confirm_attachment): the running one that passed its status
        check, or None. Taken before the check, so a helper installed during
        it is not confirmed by it. Takes no lock (one attribute read).
        """
        process = self._process
        if (
            process is None
            or process.started_without_status_check
            or not process.is_running()
        ):
            return None
        return process

    @staticmethod
    def confirm_attachment(process: "_HelperProcess | None") -> None:
        """
        Record that a check of the shared memory segments that began after
        ``process`` had started found the LinuxCNC this server is attached
        to still there, so the helper is attached to that LinuxCNC too.
        """
        if process is not None:
            process.attachment_verified = True

    def restart_if_lost(self, raise_on_failure: bool = False) -> None:
        """
        Start a new helper if there is none running that passed its status
        check (one started for a stop without it is replaced), so the next command
        (which may be a stop) does not have to wait for the start. Called
        outside the turn: after a command that lost its helper, and by a
        command before it waits for its turn. A failure is logged, and
        raised (CommandNotHandedOver) with raise_on_failure; a stop's
        begin_command() starts a helper of its own.

        The new helper is started (with its status check, which can take up
        to HELPER_START_TIMEOUT) without _process_lock held, so a stop that
        needs the channel meanwhile does not wait for it: the stop starts
        its own helper (without the check) if it gets there first, and the
        one started here is then ended unused.
        """
        if self._closed:
            return
        with self._process_lock:
            if self._call_in_flight:
                # The next command is already using the helper. If that one
                # has died, the call's own loss handling deals with it, and
                # the command after that starts a new one.
                return
            process = self._process
            if (
                process is not None
                and not process.started_without_status_check
                and process.is_running()
            ):
                return
            self._process = None
        # Ended outside _process_lock, so a stop that needs the channel
        # meanwhile never waits for an ending process.
        if process is not None:
            process.end(kill_now=True)
        try:
            new_process = self._new_ready_process(without_status_check=False)
        except CommandNotHandedOver as start_error:
            logger.error(f"The command helper could not be restarted: {start_error}")
            if raise_on_failure:
                raise
            return
        with self._process_lock:
            current = self._process
            to_end = None
            if self._closed or self._call_in_flight or (
                current is not None
                and not current.started_without_status_check
                and current.is_running()
            ):
                # Closed meanwhile, a call is using the helper there is (a
                # stop's, say), or another call started a checked one first.
                to_end = new_process
            else:
                # Replaces nothing, a dead helper, or an idle one a stop
                # started without the check.
                to_end = current
                self._process = new_process
        if to_end is not None:
            to_end.end()

    def detach_helper_started_for_a_stop(self) -> "_HelperProcess | None":
        """
        Take the helper off the channel if it was started for a stop,
        without the status check, and is idle; returns it (end it with
        reap_detached_helper), or None. Called by the stop's RPC while it
        still holds the turn, so no later command, a stop included, can be
        given that helper: it is not reused merely because it is alive (one
        opened while LinuxCNC was only partly up could keep refusing writes).
        """
        with self._process_lock:
            process = self._process
            if (
                process is None
                or not process.started_without_status_check
                or self._call_in_flight
            ):
                return None
            self._process = None
            return process

    @staticmethod
    def reap_detached_helper(process: "_HelperProcess | None") -> None:
        """End a detached helper in a thread of its own (outside the turn)."""
        if process is None:
            return
        ending = threading.Thread(target=process.end, name="linuxcnc-helper-retire", daemon=True)
        try:
            ending.start()
        except RuntimeError:
            process.end()

    def close(self) -> None:
        """
        End the helper. Returns within about twice HELPER_EXIT_WAIT.

        A helper that is in a call is left alone: its command is already on
        its way to LinuxCNC, and the thread waiting for the reply ends the
        helper afterwards. If that thread never returns, the helper still
        ends when this process does, because its pipe closes then.
        """
        self._closed = True
        if not self._process_lock.acquire(timeout=HELPER_EXIT_WAIT):
            # A helper is being started or written to; that call sees the
            # flag and ends the helper when it is done.
            return
        try:
            if self._call_in_flight:
                return
            self._end_idle_process()
        finally:
            self._process_lock.release()

    def _end_idle_process(self) -> None:
        """End the helper, which is not in a call. Caller holds _process_lock."""
        process = self._process
        self._process = None
        if process is not None:
            process.end()

    def _admission_decision(self) -> tuple[str, str | None]:
        if self.admission_gate is None:
            return ADMIT_THROUGH_CURRENT_HELPER, None
        return self.admission_gate()

    def _process_admitted_for_this_message(self) -> "_HelperProcess":
        """
        As _decide_process_for_this_message, but a refusal on a closed
        channel also ends the helper it may have prepared: close() can have
        given up waiting for _process_lock while the helper was being
        started, and nothing else would end that idle helper then (no reply
        is awaited, restart_if_lost() does nothing on a closed channel). It
        ends without destroying its channel objects, as every helper does.
        Caller holds _process_lock.
        """
        try:
            return self._decide_process_for_this_message()
        except CommandNotHandedOver:
            if self._closed:
                self._end_idle_process()
            raise

    def _decide_process_for_this_message(self) -> "_HelperProcess":
        """
        The helper the next request goes to, as the admission gate decides.
        Caller holds _process_lock and writes the request right after.

        The gate is asked again once the helper is ready, immediately before
        the write: getting a helper ready can mean starting one, which takes
        up to HELPER_START_TIMEOUT, and LinuxCNC may be found gone meanwhile.
        If the answer then differs, the new one is acted on: a refusal
        refuses; a stop that now needs a helper started after the
        transition gets one, unless the one just prepared was started for
        such a decision. The gate changes its answer at most once (LinuxCNC
        is found gone once), so MAX_ADMISSION_ROUNDS rounds always suffice;
        should they not, nothing is sent.
        """
        for _ in range(MAX_ADMISSION_ROUNDS):
            decision, refusal_text = self._admission_decision()
            if decision == REFUSE:
                raise CommandNotHandedOver(refusal_text or "The command was not sent")
            if decision == ADMIT_THROUGH_FRESH_HELPER:
                process = self._process
                if process is not None and not process.started_for_fresh_messages:
                    # Older than the decision: it may be attached to a
                    # LinuxCNC that is gone. Commands go one at a time, so it
                    # is idle; it ends without destroying its channels.
                    self._process = None
                    process.end()
            process = self._process_ready_for_a_call()
            if decision == ADMIT_THROUGH_FRESH_HELPER:
                # Ready under a decision taken after the transition: started
                # after it, or kept because it was.
                process.started_for_fresh_messages = True
            decision_now, refusal_text = self._admission_decision()
            if decision_now == REFUSE:
                raise CommandNotHandedOver(refusal_text or "The command was not sent")
            if decision_now == ADMIT_THROUGH_CURRENT_HELPER:
                return process
            if process.started_for_fresh_messages:
                return process
            # A stop, and LinuxCNC was found gone while this helper was being
            # made ready: it may predate the transition. Another round.
        raise CommandNotHandedOver(
            "No command helper could be made ready after LinuxCNC was found gone; "
            "the command was not sent"
        )

    def _hand_over(self, method_name: str, arguments: tuple) -> "tuple[_HelperProcess, int]":
        """
        Hand one request to a helper and wait until the helper has started
        the call: returns (the process, the request id). Raises
        CommandNotHandedOver (nothing was sent) if the gate refuses, no
        helper is ready, the line could not be written whole, or the helper
        certainly did not start the call (CommandHelperDidNotStart). In each
        of those cases LinuxCNC was given nothing, and a helper that may
        hold part of the request is ended, so it can never act on it. Once
        the whole line is written, anything else (an unexpected line, a
        failed read, a failure while looking at a killed helper) raises
        CommandHelperLost: the outcome is not known.
        """
        with self._process_lock:
            # The line is made before the gate is asked for the last time, so
            # that between that answer and the write there is only the write
            # (a long MDI line takes a while to serialize). The id is used
            # only if the gate admits the message.
            request_id = self._next_request_id
            request_line = (
                json.dumps({"id": request_id, "method": method_name, "args": list(arguments)})
                + "\n"
            ).encode()
            process = self._process_admitted_for_this_message()
            self._next_request_id += 1
            give_up = None if self._current_command_is_a_stop else self.give_up_writing
            try:
                process.write_request(request_line, HELPER_WRITE_TIMEOUT, give_up)
            except OSError as write_error:
                # The helper acts only on a complete line, and this one did
                # not get through (see write_request), so nothing was sent.
                # The helper is ended either way: it may hold part of the
                # line, which must never be completed.
                if self._process is process:
                    self._process = None
                process.end(kill_now=True)
                if isinstance(write_error, _WriteGaveUp):
                    raise CommandNotHandedOver(str(write_error)) from None
                raise CommandNotHandedOver(
                    "The command could not be handed to the command helper process "
                    f"({write_error}); it was not sent"
                ) from None
            self._call_in_flight = True
        call_started = False
        certainly_not_started = False
        failure_text = "the wait for the start was interrupted"
        try:
            certainly_not_started, failure_text = self._wait_for_the_start(process, request_id)
            call_started = failure_text is None
        except Exception as inspection_error:
            # Whatever went wrong while finding out what the helper did
            # leaves that unknown: it had the whole request.
            failure_text = (
                f"finding out whether it started failed: "
                f"{type(inspection_error).__name__}: {inspection_error}"
            )
        finally:
            # Also on an exception this does not catch: the channel is never
            # left with a call in flight, and the helper is not used again.
            if not call_started:
                self._forget_helper_after_a_failed_start(process, certainly_not_started)
        if call_started:
            return process, request_id
        if certainly_not_started:
            logger.error(
                f"Command helper (pid {process.process_id}) did not start {method_name} "
                f"({failure_text}); it was ended before the call, so nothing was sent"
            )
            raise CommandHelperDidNotStart(
                "The command helper process did not start the call in time and was ended "
                "before it; the command was not sent"
            )
        logger.error(
            f"Command helper (pid {process.process_id}) lost while starting "
            f"{method_name}: {failure_text}"
        )
        raise CommandHelperLost(COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE)

    def _wait_for_the_start(self, process, request_id: int) -> "tuple[bool, str | None]":
        """
        Wait for the helper's "started" line for request_id. Returns
        (certainly not started, failure text): failure text None once the
        call is under way. Certain only when the helper is dead and wrote
        nothing after the request: it writes "started" before it calls into
        LinuxCNC, so without that line it never began the call, and dead it
        never will. Any other line, or anything left in its pipe, leaves the
        outcome unknown (a final reply without its "started" line may come
        from a call that ran). Raises on a failed read (unknown, too).
        """
        try:
            first_reply = process.read_reply(HELPER_CALL_START_TIMEOUT)
        except _NoLineInTime:
            # One more look, without waiting, before anything is killed: a
            # line that came as the wait ended means the call is under way,
            # and a helper inside its call to LinuxCNC is not killed (it
            # could leave the command buffer's semaphore taken; LinuxCNC
            # takes its semaphores without SEM_UNDO).
            line = process.line_already_written()
            if line is None:
                rest = process.kill_and_read_the_rest()
                if not rest:
                    return True, f"no started line within {HELPER_CALL_START_TIMEOUT:g} s"
                # Most likely the started line, written between the look
                # and the kill: the helper may have died inside its call.
                return False, (
                    f"it wrote {rest[:100]!r} after the wait for its started line "
                    "ended, and was killed"
                )
            first_reply = _parsed_reply(line)
        except _HelperEndedBeforeALine:
            rest = process.kill_and_read_the_rest()
            if not rest:
                return True, "the helper process ended without starting it"
            return False, f"the helper process ended after writing {rest[:100]!r}"
        # Compared field by field with their types: in Python True == 1, so
        # a dict comparison would take {"id": true, "started": 1} for it.
        reply_id = first_reply.get("id")
        if (
            set(first_reply) == {"id", "started"}
            and type(reply_id) is int
            and reply_id == request_id
            and first_reply.get("started") is True
        ):
            return False, None
        return False, f"its first line was not the started line: {str(first_reply)[:200]}"

    def _forget_helper_after_a_failed_start(self, process, certainly_not_started: bool) -> None:
        """
        The helper had a request and did not, as far as is known, start it:
        it is ended and forgotten, and unless nothing was certainly sent,
        the command counts as lost with it.
        """
        if not certainly_not_started:
            self.helper_was_lost = True
        with self._process_lock:
            self._call_in_flight = False
            if self._process is process:
                self._process = None
        try:
            process.end(kill_now=True)
        except Exception:
            logger.exception(f"Ending command helper (pid {process.process_id}) failed")
        if not certainly_not_started:
            self._report_helper_killed_in_a_call(process)

    def _report_helper_killed_in_a_call(self, process) -> None:
        """
        Tell on_helper_killed_in_a_call about a helper that may have died
        inside a call, only once its exit has been collected: a helper that
        could not be ended (or whose end failed) may still be in its call,
        and what it holds then says nothing.
        """
        listener = self.on_helper_killed_in_a_call
        if listener is None or process.exit_status is None:
            return
        try:
            listener(process.process_id)
        except Exception:
            logger.exception(
                f"Looking at LinuxCNC's buffers after command helper "
                f"(pid {process.process_id}) ended failed"
            )

    def _lose_process_in_a_call(self, process, method_name: str, lost_error) -> None:
        """
        The helper went away after it started a call, or answered in a way
        that says nothing: the request's fate is unknown, and the helper is
        not used again.
        """
        logger.error(
            f"Command helper (pid {process.process_id}) lost during {method_name}: "
            f"{lost_error}"
        )
        self.helper_was_lost = True
        with self._process_lock:
            self._call_in_flight = False
            # Only the process this call used is forgotten: a helper
            # started meanwhile by someone else stays referenced, so it
            # is still ended by close().
            if self._process is process:
                self._process = None
        try:
            # Either it has ended already, or it has been silent for
            # longer than any send to LinuxCNC takes.
            process.end(kill_now=True)
        except Exception:
            logger.exception(f"Ending command helper (pid {process.process_id}) failed")
        self._report_helper_killed_in_a_call(process)

    def _forward(self, method_name: str, arguments: tuple) -> None:
        """
        Have the helper call ``command.<method_name>(*arguments)``.

        A stop whose request certainly did not reach LinuxCNC (the pipe was
        broken, or the helper never started the call) is tried once more,
        on a helper started for it; once the helper has started the call,
        its outcome is what the reply says, or not known.
        """
        attempts = 2 if self._current_command_is_a_stop else 1
        for attempt in range(1, attempts + 1):
            try:
                process, request_id = self._hand_over(method_name, arguments)
                break
            except CommandNotHandedOver as not_handed_over:
                if attempt == attempts or isinstance(not_handed_over, CommandHelperNotRunning):
                    raise
                if self._admission_decision()[0] == REFUSE:
                    raise
                logger.warning(
                    f"A stop ({method_name}) did not reach the command helper "
                    f"({not_handed_over}); sending it once more through a new helper"
                )
        self.requests_handed_over += 1

        try:
            reply = process.read_reply(HELPER_REPLY_TIMEOUT)
            if reply.get("id") != request_id:
                raise CommandHelperLost("the helper answered another request")
            serial_after_call = _int32_or_none(reply.get("serial"))
            if serial_after_call is None:
                # The request was handed over, so the reply is the only
                # evidence of what LinuxCNC did with it; without a usable
                # serial there is none.
                raise CommandHelperLost(
                    f"the helper's reply has no usable serial: {reply.get('serial')!r}"
                )
        except Exception as lost_error:
            self._lose_process_in_a_call(process, method_name, lost_error)
            raise CommandHelperLost(COMMAND_MAY_HAVE_BEEN_SENT_MESSAGE) from None

        if serial_after_call != process.command_serial:
            # The helper's command.serial moved: LinuxCNC took a message.
            # Compared with what this same process reported before, never
            # with the channel's value, which may come from another helper.
            self._serial = serial_after_call
            self.messages_taken += 1
            self.last_message_taken_through_unverified_helper = (
                process.started_without_status_check or not process.attachment_verified
            )
        process.command_serial = serial_after_call
        with self._process_lock:
            self._call_in_flight = False
            if self._closed:
                self._end_idle_process()

        if reply.get("ok") is True:
            return
        error_text = str(reply.get("error", ""))
        if reply.get("is_linuxcnc_error"):
            raise self._linuxcnc_error_type(error_text)
        # The same type the call raised in the helper, where this process
        # has one of that name that can be built from the text alone.
        error_type = getattr(builtins, str(reply.get("error_type", "")), None)
        if isinstance(error_type, type) and issubclass(error_type, Exception):
            try:
                error_to_raise = error_type(error_text)
            except Exception:
                error_to_raise = RuntimeError(error_text)
        else:
            error_to_raise = RuntimeError(error_text)
        raise error_to_raise

    def __getattr__(self, method_name: str):
        if method_name.startswith("_"):
            raise AttributeError(method_name)
        return lambda *arguments: self._forward(method_name, arguments)


def _int32_or_none(value) -> int | None:
    """
    The value if it is a real int (not a bool) in the signed 32-bit range,
    else None. LinuxCNC's command serial is a C int.
    """
    if isinstance(value, int) and not isinstance(value, bool) and -(2**31) <= value < 2**31:
        return value
    return None
