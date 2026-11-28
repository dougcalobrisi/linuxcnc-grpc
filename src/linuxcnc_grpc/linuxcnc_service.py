"""
LinuxCNCService gRPC implementation.

Provides real LinuxCNC machine control and status via gRPC.
Requires the linuxcnc Python module and a running LinuxCNC instance.
"""

import ctypes
import errno
import math
import os
import stat as stat_module
import subprocess
import sys
import time
import logging
import threading
import secrets
from collections import OrderedDict, deque
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

import grpc
import linuxcnc
# The package itself, for __version__ (read when GetServerInfo is called).
# __init__.py sets it before it imports anything and loads this module only
# on demand, so this import cannot form a cycle.
import linuxcnc_grpc
from linuxcnc_pb import linuxcnc_pb2, linuxcnc_pb2_grpc
from .linuxcnc_mapper import LinuxCNCMapper
from .machine_config import build_machine_config
from .error_broker import (
    ERROR_CHANNEL_ALWAYS,
    ERROR_CHANNEL_AUTO,
    ERROR_CHANNEL_ON_DEMAND,
    BufferedError,
    ErrorBroker,
    auto_mode_for_display,
)
from .command_helper import (
    ADMIT_THROUGH_CURRENT_HELPER,
    ADMIT_THROUGH_FRESH_HELPER,
    REFUSE,
    CommandNotHandedOver,
    HelperCommandChannel,
)
from . import linuxcnc_instance
from . import nml_file

logger = logging.getLogger(__name__)

# Reconnection constants
INITIAL_RECONNECT_INTERVAL = 1  # seconds
MAX_RECONNECT_INTERVAL = 30  # seconds
# Longest pause between checks while waiting for LinuxCNC to appear. Shorter
# than MAX_RECONNECT_INTERVAL: a check is cheap, and nobody wants to wait half
# a minute after starting LinuxCNC.
MAX_WAIT_FOR_LINUXCNC_INTERVAL = 5.0  # seconds
# The reachability check runs in a separate Python process (see
# _linuxcnc_is_reachable for why). This is that process's whole program. It
# polls twice: the first poll in a process also opens LinuxCNC's tool table
# memory, and if that is not there yet (LinuxCNC still starting) the poll
# succeeds but every later poll in the process fails (see
# _linuxcnc_is_reachable). Only the second poll shows that. It ends with
# os._exit, so its stat object is never destroyed (see _never_destroy): a
# probe made while LinuxCNC is being restarted can hold the old status.
REACHABILITY_PROBE_CODE = (
    "import os, sys\n"
    "try:\n"
    "    import linuxcnc\n"
    # The server's private copy of the NML file, if it has one (see nml_file).
    "    if len(sys.argv) > 1 and sys.argv[1]:\n"
    "        linuxcnc.nmlfile = sys.argv[1]\n"
    "    s = linuxcnc.stat(); s.poll(); s.poll()\n"
    "except BaseException:\n"
    "    os._exit(1)\n"
    "os._exit(0)\n"
)
REACHABILITY_PROBE_TIMEOUT = 10.0  # seconds
# How many times the waiting thread tries to connect after a check found
# LinuxCNC running. One failed attempt normally leaves the linuxcnc module
# unable to connect for the rest of the process; the further tries are for a
# failure that was something else.
MAX_CONNECT_ATTEMPTS_AFTER_GOOD_PROBE = 3
# Consecutive failed starts of the command helper, each after a passing
# reachability probe, after which the waiting thread gives up and reports
# through on_unrecoverable. A failed helper start does not affect this
# process, so it is retried at the thread's normal intervals, but a helper
# that can never start means a server that can never send a command.
MAX_HELPER_START_FAILURES_AFTER_GOOD_PROBE = 10
# Longest close() waits for the servicer lock. Nothing holds that lock for
# long any more, but shutdown must not depend on it.
CLOSE_LOCK_TIMEOUT = 1.0  # seconds
# Longest close() waits for the waiting thread to end.
CLOSE_JOIN_TIMEOUT = 2.0  # seconds

# A status poll that fails with anything but linuxcnc.error this many times
# in a row, over at least MIN_STATUS_POLL_FAILURE_SPAN, means the status
# channel is broken for good: measured on the 2.9 simulator, a server that
# connected while LinuxCNC was being restarted got SystemError from every
# poll and never recovered. A single odd failure must not stop the server,
# hence both a count and a time span. Every poll counts, whichever RPC or
# thread makes it; a successful one starts the count again.
MAX_CONSECUTIVE_STATUS_POLL_FAILURES = 5
MIN_STATUS_POLL_FAILURE_SPAN = 2.0  # seconds
# How often the instance watch thread (start_watching_linuxcnc_instance)
# looks whether the LinuxCNC this process is attached to still exists. Each
# look reads two small /proc files and polls the status once.
LINUXCNC_INSTANCE_CHECK_INTERVAL = 2.0  # seconds
# Where LinuxCNC's packages put the NML file, used when neither the linuxcnc
# module nor the INI file names one.
DEFAULT_NML_FILE = "/usr/share/linuxcnc/linuxcnc.nml"

# What linuxcnc.stat().poll() raises once a read of the status buffer could
# not get the buffer's semaphore in time (nml_file.STATUS_READ_TIMEOUT).
# The read that timed out returns normally, with the data of the read
# before it; the object then fails every later poll with this text, also
# once the semaphore is free again (emcmodule.cc check_stat: valid() is
# asked before every read, and NML::valid() stays false after the
# CMS_MISC_ERROR that SHMEM::main_access records for a failed semaphore
# wait). A new object reads normally. Measured on the 2.9.4 simulator.
STATUS_READ_TIMED_OUT_ERROR = "emcStatusBuffer invalid err=5"
# The same for the error channel: a read that timed out returns this kind
# (emcmodule.cc Error_poll passes NML::read()'s -1 on as the message type,
# with the text "unrecognized error -1"); it is not a LinuxCNC message.
# Later polls raise ERROR_CHANNEL_INVALID_ERROR.
TIMED_OUT_ERROR_KIND = -1
ERROR_CHANNEL_INVALID_ERROR = "Error buffer invalid"
# A status or error channel that cannot be read is replaced by a new one
# (see _poll_status). Where the buffer's semaphore can be read (Linux, the
# key known from the NML file; linuxcnc_instance.semaphore_value), a new
# channel is tried as soon as the semaphore reads free, at most once per
# CHANNEL_REPLACEMENT_FIRST_INTERVAL, also at once when the stall is found,
# so a short hold costs about the hold. Otherwise, and while the semaphore
# reads held, attempts follow a backoff: the first this long after the
# failure, then twice the previous interval, up to the maximum. Each attempt
# that is made while the task still holds the buffer makes a channel pinned
# for the life of the process (about 56 KiB per status channel and 16 KiB
# per error channel, measured) and holds the state lock for one read
# timeout. The backoff makes 13 attempts in the first 14 minutes, 17 in the
# first hour, then one every 10 minutes.
CHANNEL_REPLACEMENT_FIRST_INTERVAL = 0.1  # seconds
CHANNEL_REPLACEMENT_MAX_INTERVAL = 600.0  # seconds
# While the semaphore reads held, a new channel would only time out too, so
# attempts are made no closer together than this (and the backoff above
# still grows to its maximum). They are made at all only in case the value
# was misread, so a misread value cannot keep the status unreadable for
# good.
MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD = 60.0  # seconds
# Where the process holding the buffer cannot be checked (the semaphore or
# its holder cannot be read), a stall that has made this many new channels
# of one kind under the backoff without one that could be read (about 15
# hours) is taken as LinuxCNC being gone (_declare_linuxcnc_gone): the
# server stops, and a supervisor starts a fresh process, which waits
# disconnected until the status can be read. Without the limit a task killed
# while it held the buffer would keep the server making channels for good.
# Where the holder is checked and alive (a task stopped in a debugger), the
# limit only ends the backoff attempts; the server never stops on its own
# then. Attempts made because the semaphore reads free do not count.
MAX_CHANNELS_PER_STALL = 100
# While the semaphore reads held, how often its holder is checked: the
# process that took it (GETPID) must still exist. LinuxCNC's semaphores are
# taken without SEM_UNDO, so a task killed or crashed while it held one
# leaves it taken until LinuxCNC is restarted, and the status can never be
# read again from this LinuxCNC: LinuxCNC is declared gone, once the same
# holder has been found ended on two checks at least
# SEMAPHORE_HOLDER_CONFIRM_INTERVAL apart with the semaphore held both times
# (a dead holder keeps it held for good, so that costs about a second).
SEMAPHORE_HOLDER_CHECK_INTERVAL = 1.0  # seconds
SEMAPHORE_HOLDER_CONFIRM_INTERVAL = 1.0  # seconds
# Channels made for stalls stay pinned until the process exits (about 56 KiB
# per status channel, 16 KiB per error channel, measured), and nothing bounds
# their total over the life of the process: a machine whose task often
# holds a buffer past the read timeout keeps adding some. Every this many,
# of either kind, a warning gives the total and the advice to raise
# --status-read-timeout.
STALL_CHANNELS_WARNING_STEP = 100
STATUS_CHANNEL_KIB = 56
ERROR_CHANNEL_KIB = 16

# What the servicer keeps as LinuxCNC's version when the linuxcnc module does
# not give one. LinuxCNCStatus.version reports it as it is (1.0 behaviour);
# GetServerInfo reports an empty string instead.
UNKNOWN_LINUXCNC_VERSION = "unknown"

LINUXCNC_UNAVAILABLE_MESSAGE = (
    "LinuxCNC is not running, or the server has not connected to it yet"
)
# Trailing metadata sent with that UNAVAILABLE status, so a client can tell
# it from an UNAVAILABLE of the transport without reading the text.
REASON_METADATA_KEY = "linuxcnc-grpc-reason"
REASON_NOT_CONNECTED = "not-connected"
# The UNAVAILABLE status once the server has found that the LinuxCNC it is
# attached to has shut down or been restarted (see _declare_linuxcnc_gone).
# This process cannot attach to the new one; it is stopping, and a new
# server process can.
LINUXCNC_GONE_MESSAGE = (
    "The LinuxCNC this server was attached to has shut down or been "
    "restarted; the server is stopping so that a new server process can "
    "connect"
)
REASON_LINUXCNC_GONE = "linuxcnc-gone"
# The UNAVAILABLE status of an RPC that needs LinuxCNC's status while the
# status cannot be read (see _poll_status). LinuxCNC is still connected and
# commands still go out; the server tries again on its own.
STATUS_UNREADABLE_MESSAGE = (
    "LinuxCNC's status cannot be read right now: LinuxCNC's task holds the "
    "status buffer and is not running (stopped, for example). The server "
    "keeps trying; try again later"
)
REASON_STATUS_UNREADABLE = "status-unreadable"

# Input validation limits
MAX_MDI_COMMAND_LENGTH = 10000  # characters
MAX_UPLOAD_SIZE = 10 * 1024 * 1024  # 10 MB
# Most file bytes one ReadFile response carries. Well under the 4 MB that gRPC
# clients accept by default, so a client needs no special channel options.
MAX_READ_CHUNK_BYTES = 1024 * 1024  # 1 MiB
# An upload is written under a private name of this form, next to its
# destination, and only then given the destination's name. A random token
# follows the prefix. ListFiles leaves these names out.
UPLOAD_TEMPORARY_PREFIX = ".linuxcnc-grpc-upload-"
UPLOAD_TEMPORARY_SUFFIX = ".tmp"

# WaitComplete polling
DEFAULT_WAIT_COMPLETE_TIMEOUT = 5.0  # seconds, used when the request gives none
WAIT_COMPLETE_POLL_INTERVAL = 0.05  # seconds slept between polls, lock released
# Longest single attempt at the lock, in seconds. Between attempts the wait
# checks that its client is still there.
LOCK_ACQUIRE_SLICE = 0.1

# LinuxCNC's serials are C ints and wrap at 32 bits.
SERIAL_HALF_RANGE = 2**31
SERIAL_FULL_RANGE = 2**32

# How many of the LinuxCNC serials this server issued are remembered, so a
# WaitComplete naming one can be checked against the current connection.
ISSUED_SERIALS_REMEMBERED = 4096
# Finished outstanding commands whose records are kept for the waits that
# captured them (see _finish_outstanding_dispatch). Commands go one at a
# time and a wait looks again every WAIT_COMPLETE_POLL_INTERVAL, so far
# fewer than this can finish between two looks; a wait that finds its
# command gone from the list falls back to the latest record.
FINISHED_DISPATCHES_REMEMBERED = 64

# CommandResponse.serial is an int32; the server's own counter wraps to 1
# after this value.
MAX_RESPONSE_SERIAL = 2**31 - 1

# Error delivery
STATUS_ERRORS_LIMIT = 20  # most recent error messages included in LinuxCNCStatus
STREAM_ERRORS_WAIT_INTERVAL = 0.25  # seconds a StreamErrors call waits before rechecking the client

# StreamStatus update interval
DEFAULT_STREAM_STATUS_INTERVAL_MS = 100
# Longer requested intervals are shortened to this. Each stream occupies a
# server worker thread, and a stream that sends nothing for a very long time
# is no use to its client either.
MAX_STREAM_STATUS_INTERVAL_MS = 60_000

# Default allowed NC file directory (override with LINUXCNC_NC_FILES env var)
DEFAULT_NC_FILES_DIR = "/home/linuxcnc/linuxcnc/nc_files"


# SendCommand's error_message when LinuxCNC took none of a command's messages
# (see _linuxcnc_took_a_message), which means the write to its command
# channel failed.
COMMAND_NOT_ACCEPTED_MESSAGE = (
    "The command was not accepted by LinuxCNC: the write to its command "
    "channel failed, so nothing was sent"
)


# SendCommand's error_message for a command whose turn at the command lock
# had not come when the server began to stop, or when its own client went
# away. Nothing is sent in either case, unless the command only stops
# things (see _only_stops_things).
SERVER_SHUTTING_DOWN_MESSAGE = (
    "The server is shutting down; the command was not sent"
)
REQUEST_NO_LONGER_ACTIVE_MESSAGE = (
    "The request was cancelled before its turn; the command was not sent"
)


# The sizes of the binding's status arrays, fixed in LinuxCNC (stat.joint
# has EMCMOT_MAX_JOINTS = 16 entries, stat.axis 9 for XYZABCUVW, stat.spindle
# EMCMOT_MAX_SPINDLES = 8). A stop whose index cannot be checked against
# the machine's own counts is checked against these.
BINDING_INDEX_BOUNDS = {"joint": 16, "axis": 9, "spindle": 8}


class _LinuxCNCFoundGone(Exception):
    """Leaves a status RPC's try block when LinuxCNC was found gone in it."""


class StatusUnreadable(Exception):
    """
    LinuxCNC's status cannot be read right now (see _poll_status).

    Not a linuxcnc.error on purpose: that one means the connection may be
    lost and leads to a reconnect, which this is not.
    """


class _ChannelReplacement:
    """
    The state of one channel kind ("status", "error") while it cannot be
    read: since when, when the next new channel may be made, how many were
    made, and who holds the buffer (see CHANNEL_REPLACEMENT_FIRST_INTERVAL).
    Guarded by the servicer's state lock.

    Two kinds of attempt. One made because the semaphore reads free has its
    own spacing, which starts at CHANNEL_REPLACEMENT_FIRST_INTERVAL and
    doubles after each such attempt that still times out (a holder that
    takes the semaphore again in the instant after each look), up to the
    maximum; it does not count towards MAX_CHANNELS_PER_STALL. Any other
    attempt follows the backoff schedule and counts.
    """

    def __init__(self, channel_description: str, read_timeout_description: str):
        self.channel_description = channel_description
        self.read_timeout_description = read_timeout_description
        self.reset()

    @property
    def pending(self) -> bool:
        """Whether the channel cannot be read and is waiting to be replaced."""
        return self.unreadable_since is not None

    def begin(self, now: float, failure_text: str) -> None:
        """The channel just turned out to be unreadable."""
        if self.pending:
            return
        self.unreadable_since = now
        self.interval = CHANNEL_REPLACEMENT_FIRST_INTERVAL
        self.next_attempt_time = now + self.interval
        # A semaphore that reads free allows an attempt at once.
        self.last_attempt_time = now - CHANNEL_REPLACEMENT_FIRST_INTERVAL
        self.free_attempt_interval = CHANNEL_REPLACEMENT_FIRST_INTERVAL
        logger.warning(
            f"LinuxCNC's {self.channel_description} channel could not be read within "
            f"{self.read_timeout_description} ({failure_text}): LinuxCNC's task holds the "
            f"buffer and is not running. The channel is replaced once it can be read "
            f"again; until then it is not read (no reconnect)"
        )

    def attempt_is_due(self, now: float, semaphore_value: int | None = None) -> bool:
        """
        Whether a new channel should be tried now. semaphore_value is the
        buffer semaphore's value if it could be read, else None.
        """
        if semaphore_value is not None and semaphore_value > 0:
            return now - self.last_attempt_time >= self.free_attempt_interval
        if semaphore_value == 0:
            return (
                now >= self.next_attempt_time
                and now - self.last_attempt_time >= MIN_ATTEMPT_SPACING_WHILE_SEMAPHORE_HELD
            )
        return now >= self.next_attempt_time

    def record_attempt(self, now: float, semaphore_read_free: bool = False) -> None:
        """A new channel is about to be made; schedule the attempt after it."""
        self.channels_created += 1
        self.last_attempt_time = now
        if semaphore_read_free:
            # If this one times out too, the next such attempt waits longer.
            self.free_attempt_interval = min(
                self.free_attempt_interval * 2, CHANNEL_REPLACEMENT_MAX_INTERVAL
            )
            return
        self.scheduled_attempts += 1
        self.interval = min(self.interval * 2, CHANNEL_REPLACEMENT_MAX_INTERVAL)
        self.next_attempt_time = now + self.interval

    def end(self, now: float) -> None:
        """A new channel was read successfully and has taken the old one's place."""
        if self.unreadable_since is not None:
            logger.warning(
                f"LinuxCNC's {self.channel_description} channel can be read again after "
                f"{now - self.unreadable_since:.1f} s ({self.channels_created} new "
                f"channel(s) made)"
            )
        self.reset()

    def reset(self) -> None:
        self.unreadable_since: float | None = None
        self.interval = CHANNEL_REPLACEMENT_FIRST_INTERVAL
        self.next_attempt_time = 0.0
        self.last_attempt_time = 0.0
        self.free_attempt_interval = CHANNEL_REPLACEMENT_FIRST_INTERVAL
        # Every new channel made in this stall, and those made under the
        # backoff schedule (the ones MAX_CHANNELS_PER_STALL counts).
        self.channels_created = 0
        self.scheduled_attempts = 0
        # The process seen holding the buffer, when it was last checked,
        # when it was first found to have exited (a second finding at least
        # SEMAPHORE_HOLDER_CONFIRM_INTERVAL later confirms it), and whether
        # the holder could be checked at all.
        self.holder: "linuxcnc_instance.ProcessIdentity | None" = None
        self.last_holder_check_time = 0.0
        self.holder_found_ended_at: float | None = None
        self.holder_checkable = False


# linuxcnc channel objects this process must never destroy (see
# _never_destroy). Also referenced here so they stay reachable.
_CHANNELS_NEVER_DESTROYED: list = []


def _never_destroy(*linuxcnc_channels) -> None:
    """
    Keep linuxcnc.stat(), error_channel() and command() objects alive until
    the process ends, also through the interpreter's shutdown.

    The rule: no NML channel object this software creates is ever
    destroyed. _connect pins every channel right after creating it, so it
    holds also for a connect that fails half-way, for the channels a
    reconnect replaces and for a server that stops without having noticed
    that its LinuxCNC is gone (stopping while LinuxCNC is being restarted
    is the dangerous moment). Child processes (the command helper, the
    reachability probe) end with os._exit instead.

    Destroying such an object makes LinuxCNC's NML library remove the
    semaphore of its buffer when this process is the last one attached to
    the buffer's shared memory. That is the case for a channel of a
    LinuxCNC that has shut down or been restarted (its shared memory was
    removed), and a restarted LinuxCNC uses the very same semaphore, under
    the same key (LinuxCNC's clean-up removes shared memory, not
    semaphores). Measured on the 2.9.4 simulator, a process holding the old
    channels that ended normally removed semaphore 0x3e9 (no client could
    send a command to the restarted LinuxCNC), 0x3ea (no client could read
    its status) and 0x3eb (its error channel). With one more reference to
    each object (here, through ctypes, so not even the interpreter's
    shutdown frees them) all three stayed and the restarted LinuxCNC worked.
    The memory is released by the kernel when the process ends. None is
    skipped; command helper channels are not linuxcnc objects (their
    process never runs the destructors, see command_helper_process).
    """
    for linuxcnc_channel in linuxcnc_channels:
        if linuxcnc_channel is None or isinstance(linuxcnc_channel, HelperCommandChannel):
            continue
        _CHANNELS_NEVER_DESTROYED.append(linuxcnc_channel)
        try:
            ctypes.pythonapi.Py_IncRef(ctypes.py_object(linuxcnc_channel))
        except Exception as reference_error:
            # Not CPython: the list above still keeps it while the module
            # lives, which covers everything but the interpreter's shutdown.
            logger.warning(f"Could not pin a LinuxCNC channel for good: {reference_error}")


def _is_timed_out_error_read(polled) -> bool:
    """Whether an error channel poll result is a read that timed out, not a message."""
    return (
        isinstance(polled, tuple)
        and len(polled) == 2
        and _as_plain_int(polled[0]) == TIMED_OUT_ERROR_KIND
    )


def _only_stops_things(request: linuxcnc_pb2.LinuxCNCCommand) -> bool:
    """
    Whether the command can only stop something, never start or move it.

    A client must always be able to stop: such a command is sent even when
    the server is shutting down or its client has gone, because sending a
    stop late is safe and dropping it is not. The list is deliberately
    short. Anything not named here (brake engage included: braking a
    turning spindle is not plainly harmless) is treated as able to start
    something.
    """
    command_type = request.WhichOneof("command")
    if command_type == "state":
        # E-stop and machine off; not E-stop reset, not machine on.
        return request.state.state in (linuxcnc_pb2.STATE_ESTOP, linuxcnc_pb2.STATE_OFF)
    if command_type == "jog":
        return request.jog.type == linuxcnc_pb2.JOG_STOP
    if command_type == "spindle":
        return request.spindle.command == linuxcnc_pb2.SPINDLE_CMD_OFF
    if command_type == "program":
        # Abort and pause; not open, run, step or resume. A false flag is
        # not a command at all (the handler rejects it).
        program_command = request.program.WhichOneof("command")
        if program_command == "abort":
            return request.program.abort
        if program_command == "pause":
            return request.program.pause
    return False


class DispatchRecord(NamedTuple):
    """
    What WaitComplete needs to know about one dispatched command.

    Attributes:
        linuxcnc_serial: LinuxCNC's own serial for the command, read from
            ``linuxcnc.command().serial`` after dispatch. None when the
            bindings don't expose it.
        echo_serial_before_dispatch: ``stat.echo_serial_number`` sampled just
            before dispatch. Only recorded when ``linuxcnc_serial`` is None,
            as the fallback baseline.
    """

    linuxcnc_serial: int | None
    echo_serial_before_dispatch: int | None


def _signed_serial_difference(serial: int, reference_serial: int) -> int:
    """
    How far serial is ahead of reference_serial, as a signed 32-bit number.

    LinuxCNC subtracts serials into a C int, so the counter can wrap and
    the newer serial still compares as ahead. A plain Python comparison
    would get the order wrong on either side of the wrap.
    """
    return (
        (serial - reference_serial + SERIAL_HALF_RANGE) % SERIAL_FULL_RANGE
    ) - SERIAL_HALF_RANGE


def _as_plain_int(value) -> int | None:
    """Return value if it is a real int (not bool, not a stand-in object), else None."""
    # Serials get compared and subtracted, so anything that merely looks like
    # a number (a bool, or a mock's auto-created attribute) must not get through.
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _require_finite(field_name: str, value: float) -> None:
    """Raise ValueError unless value is a finite number (not NaN, not infinite)."""
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite number, got {value}")


def _require_finite_and_not_negative(field_name: str, value: float) -> None:
    """Raise ValueError unless value is finite and zero or more."""
    # Finite first: NaN passes any comparison-based check.
    _require_finite(field_name, value)
    if value < 0:
        raise ValueError(f"{field_name} must not be negative, got {value}")


class LinuxCNCServiceServicer(linuxcnc_pb2_grpc.LinuxCNCServiceServicer):
    """
    gRPC servicer for LinuxCNC operations.

    By default the constructor needs a running LinuxCNC and raises if there
    is none. With require_linuxcnc=False it starts disconnected instead; the
    RPCs that need LinuxCNC then abort with UNAVAILABLE until the waiting
    thread (start_waiting_for_linuxcnc) has connected.

    If the waiting thread's own connection attempts fail although LinuxCNC
    is running, this process cannot connect any more (see
    _linuxcnc_is_reachable). The thread then gives up and reports it through
    on_unrecoverable; the servicer stays disconnected.

    Once connected, the servicer never reconnects to a LinuxCNC that was
    restarted. If it finds that the LinuxCNC it is attached to is gone (see
    _declare_linuxcnc_gone), it reports that through on_unrecoverable too,
    and the RPCs that need LinuxCNC answer UNAVAILABLE until the process is
    replaced.
    """

    def __init__(
        self,
        nc_files_dir: str | None = None,
        error_channel_mode: str = ERROR_CHANNEL_ON_DEMAND,
        require_linuxcnc: bool = True,
        on_connection_change: Callable[[bool], None] | None = None,
        on_unrecoverable: Callable[[str], None] | None = None,
        command_helper: bool = False,
        status_read_timeout: float | None = nml_file.DEFAULT_STATUS_READ_TIMEOUT,
    ):
        """
        Initialize the service with real LinuxCNC connection.

        Args:
            nc_files_dir: Override directory for NC files. If None, falls back
                to LINUXCNC_NC_FILES env var, then DEFAULT_NC_FILES_DIR.
            error_channel_mode: When the server reads LinuxCNC's error
                channel: "on-demand" (only while a StreamErrors client is
                connected; the default here, so a servicer built directly
                reads nothing on its own), "always", "off", or "auto"
                (create_server's default: decided on every connect from the
                INI file's [DISPLAY]DISPLAY, see _decide_auto_error_mode).
                See error_broker.
            require_linuxcnc: If True (the default), raise when LinuxCNC is
                not running. If False, start disconnected and leave
                connecting to start_waiting_for_linuxcnc().
            on_connection_change: Called with True when the servicer
                connects to LinuxCNC, from the thread that connected, and
                with False (only) when it finds that LinuxCNC gone, from
                the thread that found it. Called with the state lock held
                either way, so it must be quick and must not call close().
            on_unrecoverable: Called at most once, with a description, when
                the process has to be restarted: the waiting thread gave up
                because this process can no longer connect to LinuxCNC, or
                because the command helper process could not be started
                MAX_HELPER_START_FAILURES_AFTER_GOOD_PROBE times in a row; or
                the servicer found that the LinuxCNC it is attached to has
                shut down or been restarted. Called from a background thread
                (the waiting thread, or one started for the call) without
                any servicer lock. It is not
                called once the thread has seen close(), but nothing makes
                close() wait for it: the call can arrive while close() runs
                or just after it has returned. A caller that has decided to
                stop should ignore it. The condition is logged as an error.
            command_helper: If True, commands are sent to LinuxCNC by a
                helper process (see command_helper), so a send that waits
                for a task that does not answer cannot stall this process.
                If False (the default here; create_server turns it on),
                they are sent from this process, as versions up to 1.0 did.
            status_read_timeout: How long a status or error read waits for
                LinuxCNC's buffer, in seconds, set in a private copy of
                LinuxCNC's NML file (see nml_file). None leaves LinuxCNC's
                own file alone, with its 10 s: a task stopped while it holds
                the status buffer then stalls the whole server for that long.

        Raises:
            Exception: If require_linuxcnc is True and LinuxCNC is not
                running (whatever the linuxcnc module raised).
        """
        # Two locks. The state lock guards the status channel, the error
        # channel, the dispatch records and the connection state, and is
        # only ever held briefly. The command lock is held for one whole
        # command (every message of it) and for a connect, so commands go
        # to LinuxCNC one at a time and the command channel is never
        # replaced under a command. A send can wait seconds for LinuxCNC's
        # task; nothing that only needs the state lock waits with it.
        # Order: command lock first, then state lock, never the reverse.
        # Refused before anything is started (see nml_file for the range).
        status_read_timeout = nml_file.checked_status_read_timeout(status_read_timeout)
        self._lock = threading.RLock()
        self._command_lock = threading.RLock()
        # Before any channel exists in this process or a child: the private
        # copy of the NML file with short status and error read timeouts
        # (see nml_file). None if it could not be made; LinuxCNC's own file
        # is used then.
        if status_read_timeout is None:
            self._nml_file_path = None
            read_timeout_description = "LinuxCNC's own read timeout"
            logger.warning(
                "Reading LinuxCNC through its own NML file (--status-read-timeout off): a task "
                "stopped while it holds the status buffer stalls the whole server for that "
                "file's read timeout (10 s in LinuxCNC's stock file)"
            )
        else:
            self._nml_file_path = nml_file.use_private_nml_file(linuxcnc, status_read_timeout)
            read_timeout_description = (
                f"{status_read_timeout:g} s" if self._nml_file_path is not None
                else "LinuxCNC's own read timeout"
            )
        # The status and error channels while they cannot be read (guarded
        # by self._lock; see _poll_status and _poll_error_channel).
        self._status_replacement = _ChannelReplacement("status", read_timeout_description)
        self._error_channel_replacement = _ChannelReplacement("error", read_timeout_description)
        # Whether the INI file's NML file was compared with ours (_connect).
        self._ini_nml_file_compared = False
        # The NML buffers' keys, which are also their semaphores' keys, read
        # from the NML file at connect; empty if it could not be read.
        self._buffer_keys: dict[str, int] = {}
        # Channels made for stalls over the life of the process, by kind
        # (guarded by self._lock; see STALL_CHANNELS_WARNING_STEP).
        self._stall_channels_made = {"status": 0, "error": 0}
        self._uses_command_helper = command_helper
        self._command_serial = 0
        self._connected = False
        self._nc_files_dir = nc_files_dir
        self._on_connection_change = on_connection_change
        self._on_unrecoverable = on_unrecoverable
        # Channels to LinuxCNC; None until the first successful _connect().
        # The command channel (a linuxcnc.command() or a
        # HelperCommandChannel) is replaced only with both locks held, and
        # used only with the command lock held.
        self._stat = None
        self._command_channel = None
        self._handler_reached_command_channel = False
        # Whether the command being sent only stops things (set in
        # _send_in_turn, under the command lock). Once LinuxCNC is gone only
        # such a command may still send messages (see _command).
        self._sending_only_a_stop = False
        self._error_channel = None
        self._waiting_thread: threading.Thread | None = None
        self._stop_requested = threading.Event()
        # One event per StreamStatus call in progress, set to end the call's
        # wait between updates. close() sets them all.
        self._stream_wake_events: set[threading.Event] = set()
        self._stream_wake_events_lock = threading.Lock()

        # Dispatch bookkeeping for WaitComplete (guarded by self._lock):
        # what LinuxCNC knows the most recent command this server dispatched
        # as. Reset whenever we reconnect.
        self._latest_dispatch_record: DispatchRecord | None = None
        # A command whose messages are being sent right now (guarded by
        # self._lock): its number in _dispatch_sequence, or None. Set just
        # before the handler runs and cleared when the command's bookkeeping
        # is done, on every path. An untargeted WaitComplete that finds one
        # waits for it, as in 1.0, where it could not start before the send
        # had finished. _finished_dispatch_records maps the numbers of the
        # last FINISHED_DISPATCHES_REMEMBERED commands to the latest dispatch
        # record at the moment each was cleared, so a wait applies the rules
        # to the command it captured, not to one that finished after it.
        self._dispatch_sequence = 0
        self._outstanding_dispatch: int | None = None
        self._finished_dispatch_records: OrderedDict[int, DispatchRecord | None] = OrderedDict()
        # LinuxCNC serials handed out by SendCommand on the current
        # connection (guarded by self._lock, emptied by every _connect()).
        # WaitComplete only accepts a requested linuxcnc_serial found here.
        self._issued_linuxcnc_serials: deque[int] = deque(maxlen=ISSUED_SERIALS_REMEMBERED)
        # Incremented by every _connect(), so a WaitComplete in progress can
        # tell that the command channel it resolved its target on is gone.
        self._connection_generation = 0
        # Set once (guarded by self._lock, never cleared) when the LinuxCNC
        # this process is attached to turns out to be gone: a description of
        # how that was found. From then on the RPCs that need LinuxCNC answer
        # UNAVAILABLE and nothing connects again (see _declare_linuxcnc_gone).
        self._linuxcnc_gone_reason: str | None = None
        # Status polls that failed in a row with anything but linuxcnc.error,
        # and when the first of them failed (guarded by self._lock).
        self._consecutive_status_poll_failures = 0
        self._first_failed_status_poll_time = 0.0
        # The keys of LinuxCNC's shared memory segments (the NML buffers,
        # HAL and RTAPI), learnt at connect; only these are watched.
        self._linuxcnc_segment_keys = linuxcnc_instance.linuxcnc_segment_keys([])
        # Removed segments with only a guessed key that were logged already.
        self._guessed_segment_warnings_logged: set[str] = set()
        self._instance_watch_thread: threading.Thread | None = None
        # on_unrecoverable is called at most once, whichever condition
        # comes first.
        self._unrecoverable_reported = False
        self._unrecoverable_report_lock = threading.Lock()

        self._command_handlers = {
            "state": self._handle_state_cmd,
            "mode": self._handle_mode_cmd,
            "mdi": self._handle_mdi_cmd,
            "jog": self._handle_jog_cmd,
            "home": self._handle_home_cmd,
            "unhome": self._handle_unhome_cmd,
            "spindle": self._handle_spindle_cmd,
            "spindle_override": self._handle_spindle_override_cmd,
            "brake": self._handle_brake_cmd,
            "feedrate": self._handle_feedrate_cmd,
            "rapidrate": self._handle_rapidrate_cmd,
            "maxvel": self._handle_maxvel_cmd,
            "coolant": self._handle_coolant_cmd,
            "tool_offset": self._handle_tool_offset_cmd,
            "program": self._handle_program_cmd,
            "digital_output": self._handle_digital_output_cmd,
            "analog_output": self._handle_analog_output_cmd,
            "set_limit": self._handle_set_limit_cmd,
            "override_config": self._handle_override_config_cmd,
            "program_options": self._handle_program_options_cmd,
            "teleop": self._handle_teleop_cmd,
            "traj_mode": self._handle_traj_mode_cmd,
            "override_limits": self._handle_override_limits_cmd,
            "reset_interpreter": self._handle_reset_interpreter_cmd,
            "load_tool_table": self._handle_load_tool_table_cmd,
            "task_plan_sync": self._handle_task_plan_sync_cmd,
            "debug": self._handle_debug_cmd,
            "operator_message": self._handle_operator_message_cmd,
        }

        # Cache version from module attribute
        self._version = getattr(linuxcnc, 'version', UNKNOWN_LINUXCNC_VERSION)

        # The single reader of LinuxCNC's error channel. Created before the
        # first connect and started after it, so it never polls a channel
        # that does not exist yet.
        self._error_broker = ErrorBroker(self._poll_error_channel, mode=error_channel_mode)

        try:
            self._connect_at_construction(require_linuxcnc)
            self._error_broker.start()
        except BaseException:
            # Nobody gets this object to close, so whatever was started
            # (the command helper process above all) is stopped here.
            try:
                self.close()
            except Exception:
                logger.exception("Cleaning up after a failed servicer construction failed")
            raise

    def _connect_at_construction(self, require_linuxcnc: bool) -> None:
        """The constructor's connection attempt (see __init__)."""
        if not require_linuxcnc and not self._linuxcnc_is_reachable():
            # Do not even try to connect from this process: an attempt made
            # while LinuxCNC is down leaves the linuxcnc module unable to
            # connect for the rest of the process's life.
            logger.warning(
                "LinuxCNC is not running yet; starting disconnected and waiting for it"
            )
            return
        try:
            self._connect()
        except CommandNotHandedOver as helper_start_error:
            if require_linuxcnc:
                raise
            # The command helper is started first and makes its own
            # connection check; it failed (LinuxCNC went away after the
            # probe, say). This process has tried nothing, so it can wait
            # and connect later like a server started before LinuxCNC.
            logger.warning(
                f"Not connected: the command helper could not be started "
                f"({helper_start_error}); starting disconnected and waiting for LinuxCNC"
            )
            return
        logger.info(f"LinuxCNCService initialized (CONNECTED) - LinuxCNC v{self._version}")

    @property
    def _command(self):
        """
        The command channel, as the command handlers reach it.

        Reading it records that a handler got as far as the channel. A
        handler that failed without ever reading it has certainly sent
        nothing, which is what CommandResponse.not_sent reports. Everything
        that is not a handler uses _command_channel.

        Handlers read it right before every message they send, so it also
        refuses early, once LinuxCNC is gone, a message of a command that
        does not only stop things. That is a cheap first refusal only: what
        decides is the helper channel's admission gate at the hand-over
        (_admit_helper_message), since LinuxCNC can be found gone after
        this property was read. In-process there is no hand-over, and the
        command object is attached to the LinuxCNC that is gone anyway.
        """
        self._handler_reached_command_channel = True
        if self._linuxcnc_gone_reason is not None and not self._sending_only_a_stop:
            raise CommandNotHandedOver(LINUXCNC_GONE_MESSAGE)
        return self._command_channel

    @_command.setter
    def _command(self, command_channel) -> None:
        self._command_channel = command_channel

    def _connect(self) -> bool:
        """
        Establish connection to LinuxCNC.

        Returns False, without connecting, if close() has been called.
        Raises if LinuxCNC cannot be reached. Takes the command lock, so it
        waits for a command in progress; the caller must not hold the state
        lock unless it already holds the command lock.
        """
        with self._command_lock:
            # The helper is started first and outside the state lock. It
            # makes its own connection check, so if LinuxCNC is not there
            # this fails before anything is tried in this process.
            new_helper_channel = None
            if self._uses_command_helper:
                new_helper_channel = HelperCommandChannel(
                    linuxcnc_error_type=linuxcnc.error, nml_file_path=self._nml_file_path
                )
                new_helper_channel.admission_gate = self._admit_helper_message
                new_helper_channel.start()
            connection_published = False
            try:
                with self._lock:
                    # The flag is checked in the lock hold that publishes,
                    # so nothing connects once close() has passed the lock.
                    if self._stop_requested.is_set():
                        return False
                    # Nor once the LinuxCNC this process attached to is
                    # gone: the module's state in this process cannot be
                    # trusted with a new LinuxCNC (see _declare_linuxcnc_gone).
                    if self._linuxcnc_gone_reason is not None:
                        return False
                    # Build and prove the new channels in locals before
                    # touching anything shared. If any of this raises, the
                    # servicer keeps its previous channels, its latest
                    # dispatch record and its connection generation, so a
                    # WaitComplete in progress is not left comparing an old
                    # serial against a half-replaced connection.
                    # Each channel is pinned as soon as it exists, whether
                    # this connect succeeds or not (see _never_destroy).
                    self._nml_file_path = nml_file.ensure_present(self._nml_file_path)
                    new_stat = linuxcnc.stat()
                    _never_destroy(new_stat)
                    new_command_channel = (
                        new_helper_channel if new_helper_channel is not None
                        else linuxcnc.command()
                    )
                    _never_destroy(new_command_channel)
                    new_error_channel = linuxcnc.error_channel()
                    _never_destroy(new_error_channel)
                    # Twice, for the reason REACHABILITY_PROBE_CODE does:
                    # a process whose first poll came before LinuxCNC's
                    # tool table memory existed fails every later poll,
                    # and only the second poll shows that.
                    new_stat.poll()
                    new_stat.poll()

                    previous_command_channel = self._command_channel
                    self._stat = new_stat
                    self._command_channel = new_command_channel
                    self._error_channel = new_error_channel
                    # A new command channel starts its own serial bookkeeping,
                    # so the record made through the previous one no longer
                    # means anything.
                    self._latest_dispatch_record = None
                    self._issued_linuxcnc_serials.clear()
                    self._connection_generation += 1
                    # The new channels were just read; none is waiting to be
                    # replaced.
                    self._status_replacement.reset()
                    self._error_channel_replacement.reset()
                    connection_published = True
                    # In the same lock hold. The reader checks the mode
                    # once more under this lock right before it polls
                    # (_poll_error_channel), so no poll made after this
                    # point follows the previous connection's decision.
                    if self._error_broker.mode == ERROR_CHANNEL_AUTO:
                        self._decide_auto_error_mode(new_stat)
                    self._set_connected(True)
            finally:
                if not connection_published and new_helper_channel is not None:
                    new_helper_channel.close()
            if isinstance(previous_command_channel, HelperCommandChannel):
                previous_command_channel.close()
            # The INI file's NML_FILE, read once (outside the state lock) for
            # both the segment keys and the comparison with this server's file.
            ini_nml_files = self._nml_files_named_in_ini(new_stat)
            self._linuxcnc_segment_keys = self._find_linuxcnc_segment_keys(ini_nml_files)
            segment_keys = self._linuxcnc_segment_keys
            self._buffer_keys = (
                linuxcnc_instance.nml_buffer_keys(segment_keys.nml_file)
                if segment_keys.nml_file is not None else {}
            )
            if segment_keys.nml_file is not None:
                logger.info(
                    f"Watching LinuxCNC's shared memory keys read from {segment_keys.nml_file}"
                )
            else:
                logger.warning(
                    "No NML file could be read; LinuxCNC's stock NML keys are a guess, so a "
                    "removed segment with one of them alone does not stop the server"
                )
            self._compare_nml_file_with_ini(new_stat, ini_nml_files)
            # The first look at the shared memory segments: a process that
            # attached HAL or the status of a LinuxCNC that was shutting down
            # finds out here, before it answers anything.
            self._check_linuxcnc_instance()
            return True

    def _decide_auto_error_mode(self, connected_stat) -> None:
        """
        Decide what "auto" mode reads like on this connection, and log it.

        A display that reads LinuxCNC's error channel itself (one of
        DISPLAYS_THAT_READ_ERRORS) gets on-demand, so the server does not
        race it for its messages. Anything else gets always: without a
        reader the task waits 5 seconds for each message once the 25-message
        queue is full, and takes no command meanwhile. An INI file that names
        no display or cannot be read counts as anything else, because then
        nothing says a reader exists. Never raises: a connect must not fail
        over this. Caller holds self._lock.
        """
        display_value, reason_unknown = self._read_display_setting(connected_stat)
        effective_mode = auto_mode_for_display(display_value)
        self._error_broker.decide_auto_mode(effective_mode)
        if reason_unknown is not None:
            described_display = f"[DISPLAY]DISPLAY unknown ({reason_unknown})"
        else:
            described_display = f"[DISPLAY]DISPLAY = {display_value!r}"
        if effective_mode == ERROR_CHANNEL_ON_DEMAND:
            logger.info(
                f"Error channel auto: {described_display}, a display that reads LinuxCNC's "
                f"error messages; reading them as on-demand (only while a StreamErrors "
                f"client is connected)"
            )
        else:
            logger.info(
                f"Error channel auto: {described_display}, not a display known to read "
                f"LinuxCNC's error messages; reading them as {ERROR_CHANNEL_ALWAYS} (pass "
                f"--error-channel on-demand if this display reads LinuxCNC's error "
                f"messages itself)"
            )

    @staticmethod
    def _read_display_setting(connected_stat) -> "tuple[str | None, str | None]":
        """
        [DISPLAY]DISPLAY from the INI file the status names, as
        ``(value, None)``, or ``(None, why it could not be read)``. A missing
        entry is ``("", None)``: the file says nothing about a display.
        """
        # LinuxCNC 2.8's status has no ini_filename.
        ini_filename = getattr(connected_stat, "ini_filename", "")
        if not isinstance(ini_filename, str) or not ini_filename:
            return None, "LinuxCNC's status names no INI file"
        try:
            display_value = linuxcnc.ini(ini_filename).find("DISPLAY", "DISPLAY")
        except Exception as e:
            # linuxcnc.error when the file cannot be opened, for example by a
            # server that runs as a user who cannot read the config directory.
            return None, f"cannot read INI file {ini_filename!r}: {e}"
        if display_value is None:
            return "", None
        if not isinstance(display_value, str):
            return None, f"INI file {ini_filename!r} gave {type(display_value).__name__}"
        return display_value, None

    def _set_connected(self, connected: bool) -> None:
        """
        Record the connection state and report a change to the listener.

        The listener is called with the lock held, so it runs before any
        RPC can use the new connection. It must therefore be quick, must not
        call back into the servicer from another thread, and must not call
        close() (the error reader could not be joined while this lock is
        held).
        """
        with self._lock:
            state_changed = connected != self._connected
            self._connected = connected
            if state_changed and self._on_connection_change is not None:
                try:
                    self._on_connection_change(connected)
                except Exception as e:
                    logger.error(f"Connection change listener failed: {e}")

    def _connection_snapshot(self) -> tuple[bool, int]:
        """The connection state and generation, read together under the lock."""
        with self._lock:
            return self._connected, self._connection_generation

    def _connect_if_unchanged_since(self, snapshot: tuple[bool, int]) -> bool:
        """
        Connect, unless the connection changed since ``snapshot`` was taken.

        A reachability check takes time and runs without a lock, so by the
        time it answers another thread may have connected already. Returns
        False without connecting in that case, or if the servicer is closing:
        replacing a connection another thread has just made would clear its
        dispatch tracking and make a WaitComplete in progress report a false
        RCS_DONE. The check and the connect happen in one hold of the
        command lock, which every connect takes, so no other connect can
        come between them. Raises what _connect() raises.

        A command in progress is waited for, which takes seconds when
        LinuxCNC's task is not answering; the wait ends when close() is
        called.
        """
        while not self._command_lock.acquire(timeout=LOCK_ACQUIRE_SLICE):
            if self._stop_requested.is_set():
                return False
        try:
            with self._lock:
                if self._stop_requested.is_set():
                    return False
                if snapshot != (self._connected, self._connection_generation):
                    return False
            # _connect() looks at the stop flag again when it publishes.
            return self._connect() is not False
        finally:
            self._command_lock.release()

    def _abort_if_disconnected(
        self, context: grpc.ServicerContext, allow_when_linuxcnc_is_gone: bool = False
    ) -> bool:
        """
        Abort the RPC with UNAVAILABLE if there is no connection to LinuxCNC.

        Returns True if the RPC was aborted, so the caller can return. Once
        this has passed, the RPC can use the channels: a connection, once
        made, is only ever replaced by another one. Also aborts once the
        LinuxCNC the server is attached to has been found gone, unless
        allow_when_linuxcnc_is_gone.
        """
        with self._lock:
            connected = self._connected
            linuxcnc_is_gone = self._linuxcnc_gone_reason is not None
        if linuxcnc_is_gone and not allow_when_linuxcnc_is_gone:
            self._abort_linuxcnc_gone(context)
            return True
        if connected:
            return False
        self._abort_not_connected(context)
        return True

    @staticmethod
    def _abort_not_connected(context: grpc.ServicerContext) -> None:
        """Abort with UNAVAILABLE and the trailing metadata that says why."""
        # Set before the abort: abort() raises, and sends the trailing
        # metadata the context holds at that moment.
        context.set_trailing_metadata(((REASON_METADATA_KEY, REASON_NOT_CONNECTED),))
        context.abort(grpc.StatusCode.UNAVAILABLE, LINUXCNC_UNAVAILABLE_MESSAGE)

    @staticmethod
    def _abort_linuxcnc_gone(context: grpc.ServicerContext) -> None:
        """Abort with UNAVAILABLE: the LinuxCNC this server knew is gone."""
        context.set_trailing_metadata(((REASON_METADATA_KEY, REASON_LINUXCNC_GONE),))
        context.abort(grpc.StatusCode.UNAVAILABLE, LINUXCNC_GONE_MESSAGE)

    @staticmethod
    def _abort_status_unreadable(context: grpc.ServicerContext) -> None:
        """Abort with UNAVAILABLE: the status cannot be read right now."""
        context.set_trailing_metadata(((REASON_METADATA_KEY, REASON_STATUS_UNREADABLE),))
        context.abort(grpc.StatusCode.UNAVAILABLE, STATUS_UNREADABLE_MESSAGE)

    def _poll_status(self) -> None:
        """
        Read the status channel, counting failures. Caller holds self._lock.

        Every read of self._stat goes through here, and self._stat holds
        data from a read that succeeded whenever this returns normally.
        A failure other than linuxcnc.error counts towards
        MAX_CONSECUTIVE_STATUS_POLL_FAILURES; a success starts the count
        again. linuxcnc.error is raised as it is (it has its own reconnect
        path), except the one for a read that timed out:

        If LinuxCNC's task stops while it holds the status buffer's
        semaphore, a read waits nml_file.STATUS_READ_TIMEOUT and returns
        normally with the data of the read before, and the object fails
        every later poll with STATUS_READ_TIMED_OUT_ERROR (see there). So
        every read is two polls: the second raises at once if the first
        could not get the semaphore, however long it waited. The time a
        poll took is not used to decide: a wait cut short by a signal ends
        at once without data, and the second poll is exact either way.
        Healthy, the second poll costs about a microsecond and normally
        finds nothing new; if it is the one that times out, the data are
        those of the first, a real read. Then the status is unreadable: this raises StatusUnreadable,
        and so does every call until a new status channel has been read
        twice without an error (_replace_status_channel; the first read of a
        new object that times out leaves it all zero, without raising).
        Nothing else changes: no reconnect, the dispatch records, issued
        serials, connection generation, command helper and health stay as
        they are, since LinuxCNC is still there and commands still go out.
        StatusUnreadable does not count towards the failure limit.
        """
        if self._status_replacement.pending:
            self._replace_status_channel()
            return
        try:
            self._stat.poll()
            self._stat.poll()
        except linuxcnc.error as poll_error:
            if str(poll_error) != STATUS_READ_TIMED_OUT_ERROR:
                raise
            self._status_replacement.begin(time.monotonic(), str(poll_error))
        except Exception as poll_error:
            self._count_failed_status_poll(poll_error)
            raise
        else:
            self._consecutive_status_poll_failures = 0
            return
        # At once: if the hold is over already (the semaphore reads free), a
        # new channel reads now and the stall costs only the read that timed
        # out. Raises StatusUnreadable otherwise.
        self._replace_status_channel()

    def _buffer_semaphore_value(self, buffer_name: str) -> int | None:
        """The value of an NML buffer's semaphore, or None if it cannot be read."""
        buffer_key = self._buffer_keys.get(buffer_name)
        if buffer_key is None:
            return None
        return linuxcnc_instance.semaphore_value(buffer_key)

    def _replacement_attempt_allowed(
        self, replacement: _ChannelReplacement, buffer_name: str, now: float
    ) -> tuple[bool, bool]:
        """
        Whether a new channel may be tried now for a buffer that cannot be
        read, and whether that attempt is one made because the semaphore
        reads free. Caller holds self._lock.

        Also ends a stall that cannot end: LinuxCNC is declared gone when the
        process holding the buffer's semaphore has exited (confirmed twice;
        see _check_semaphore_holder), or, only where the holder cannot be
        checked at all, when MAX_CHANNELS_PER_STALL channels were made under
        the backoff without one that could be read. With a holder that is
        known to be alive (a task stopped in a debugger), the cap only stops
        the backoff attempts: the server keeps answering status-unreadable
        and tries again when the semaphore reads free.
        """
        semaphore_value = self._buffer_semaphore_value(buffer_name)
        if semaphore_value == 0:
            self._check_semaphore_holder(replacement, buffer_name, now)
        else:
            # Free or unreadable: nothing is held, or nothing can be said.
            replacement.holder_found_ended_at = None
            replacement.holder_checkable = False
        if self._linuxcnc_gone_reason is not None:
            return False, False
        semaphore_reads_free = semaphore_value is not None and semaphore_value > 0
        if not semaphore_reads_free and replacement.scheduled_attempts >= MAX_CHANNELS_PER_STALL:
            if replacement.holder_checkable:
                return False, False
            self._declare_linuxcnc_gone(
                f"LinuxCNC's {buffer_name} buffer has not been readable for "
                f"{now - replacement.unreadable_since:.0f} s; {replacement.scheduled_attempts} "
                "new channels were made without one that could be read, and the process "
                "holding the buffer cannot be checked"
            )
            return False, False
        return replacement.attempt_is_due(now, semaphore_value), semaphore_reads_free

    def _count_channel_made_for_a_stall(self, channel_kind: str) -> None:
        """
        One more channel made for a stall, kept for the life of the process;
        a warning every STALL_CHANNELS_WARNING_STEP of a kind. Caller holds
        self._lock.
        """
        self._stall_channels_made[channel_kind] += 1
        made = self._stall_channels_made[channel_kind]
        if made % STALL_CHANNELS_WARNING_STEP:
            return
        kept_kib = (
            self._stall_channels_made["status"] * STATUS_CHANNEL_KIB
            + self._stall_channels_made["error"] * ERROR_CHANNEL_KIB
        )
        logger.warning(
            f"{made} {channel_kind} channels have been made since the server started because "
            f"LinuxCNC's {channel_kind} buffer could not be read in time ({self._stall_channels_made['status']} "
            f"status and {self._stall_channels_made['error']} error channels, about "
            f"{kept_kib / 1024:.1f} MiB kept until the server exits). If LinuxCNC's task is "
            "running normally, raise --status-read-timeout"
        )

    def _check_semaphore_holder(
        self, replacement: _ChannelReplacement, buffer_name: str, now: float
    ) -> None:
        """
        While the buffer's semaphore reads held: whether the process that took
        it still exists, at most every SEMAPHORE_HOLDER_CHECK_INTERVAL. The
        holder is the process of the last operation on the semaphore
        (GETPID); its start time, where /proc tells it, guards against a
        reused process id, and a zombie counts as ended (it will never let
        go). LinuxCNC is declared gone only on evidence found twice, at least
        SEMAPHORE_HOLDER_CONFIRM_INTERVAL apart, with the semaphore reading
        held and the same process recorded as holder both times: a short-lived
        reader that held it at one look, then let go and exited, must not
        stop a healthy server. Anything that cannot be told counts as alive:
        a holder id of 0 (GETPID gives 0 for a process outside this PID
        namespace) means the holder cannot be checked. Caller holds
        self._lock, and has just read the value as 0.
        """
        if now - replacement.last_holder_check_time < SEMAPHORE_HOLDER_CHECK_INTERVAL:
            return
        replacement.last_holder_check_time = now
        buffer_key = self._buffer_keys.get(buffer_name)
        holder_process_id = (
            linuxcnc_instance.semaphore_holder(buffer_key) if buffer_key is not None else None
        )
        if holder_process_id is None:
            replacement.holder_checkable = False
            replacement.holder_found_ended_at = None
            return
        replacement.holder_checkable = True
        if replacement.holder is None or replacement.holder.process_id != holder_process_id:
            replacement.holder = linuxcnc_instance.process_identity(holder_process_id)
            replacement.holder_found_ended_at = None
        if not linuxcnc_instance.process_has_ended(replacement.holder):
            replacement.holder_found_ended_at = None
            return
        if replacement.holder_found_ended_at is None:
            replacement.holder_found_ended_at = now
            return
        if now - replacement.holder_found_ended_at < SEMAPHORE_HOLDER_CONFIRM_INTERVAL:
            return
        self._declare_linuxcnc_gone(
            f"the process that holds LinuxCNC's {buffer_name} buffer (pid "
            f"{holder_process_id}) has exited without letting go of it, so it cannot be "
            "read again from this LinuxCNC"
        )

    def _replace_status_channel(self) -> None:
        """
        Try a new status channel in place of one that cannot be read, if an
        attempt is due (see CHANNEL_REPLACEMENT_FIRST_INTERVAL). Caller holds
        self._lock.

        The new object is pinned like every channel (_never_destroy), and so
        is the one it replaces. It takes the old one's place only after two
        polls that did not raise: the first read of a new object that times
        out returns normally with all-zero data, and only the second poll
        shows it. Raises StatusUnreadable while it cannot be read. A
        linuxcnc.error from its first poll means LinuxCNC's status buffer
        cannot be opened at all, which is a lost connection, not a stopped
        task: it is raised as it is, so the RPC takes its reconnect path.
        Any other exception counts as a failed status poll.
        """
        replacement = self._status_replacement
        now = time.monotonic()
        attempt_allowed, semaphore_read_free = self._replacement_attempt_allowed(
            replacement, "emcStatus", now
        )
        if not attempt_allowed:
            raise StatusUnreadable(STATUS_UNREADABLE_MESSAGE)
        replacement.record_attempt(now, semaphore_read_free)
        self._count_channel_made_for_a_stall("status")
        self._nml_file_path = nml_file.ensure_present(self._nml_file_path)
        new_stat = linuxcnc.stat()
        _never_destroy(new_stat)
        try:
            new_stat.poll()
        except linuxcnc.error as first_poll_error:
            logger.error(
                f"A new status channel cannot be read at all ({first_poll_error}); "
                "treating it as a lost connection"
            )
            raise
        except Exception as poll_error:
            self._count_failed_status_poll(poll_error)
            raise
        try:
            new_stat.poll()
        except linuxcnc.error as second_poll_error:
            if str(second_poll_error) != STATUS_READ_TIMED_OUT_ERROR:
                raise
            raise StatusUnreadable(STATUS_UNREADABLE_MESSAGE) from None
        except Exception as poll_error:
            self._count_failed_status_poll(poll_error)
            raise
        self._stat = new_stat
        self._consecutive_status_poll_failures = 0
        replacement.end(time.monotonic())

    def _count_failed_status_poll(self, poll_error: Exception) -> None:
        """One more failed status poll; declares LinuxCNC gone at the limit."""
        now = time.monotonic()
        if self._consecutive_status_poll_failures == 0:
            self._first_failed_status_poll_time = now
        self._consecutive_status_poll_failures += 1
        failing_for = now - self._first_failed_status_poll_time
        if (
            self._consecutive_status_poll_failures >= MAX_CONSECUTIVE_STATUS_POLL_FAILURES
            and failing_for >= MIN_STATUS_POLL_FAILURE_SPAN
        ):
            self._declare_linuxcnc_gone(
                f"the status channel failed {self._consecutive_status_poll_failures} times "
                f"in a row over {failing_for:.1f} s "
                f"(last error: {type(poll_error).__name__}: {poll_error})"
            )

    def _declare_linuxcnc_gone(self, reason: str) -> None:
        """
        Record that the LinuxCNC this process is attached to is gone.

        What leads here: the status channel failing for good, a status that
        cannot belong to the LinuxCNC that took a command (see
        _send_in_turn), or the shared memory segments this process has
        attached having been removed (_check_linuxcnc_instance). Measured
        on the 2.9 simulator, a server can be left like that when it was
        started while LinuxCNC was being restarted.

        The servicer does not reconnect: in this process the linuxcnc
        module's channels were made against segments that no longer exist,
        and a failed connection attempt leaves the module unable to connect
        again (see _linuxcnc_is_reachable). Instead health turns NOT_SERVING
        (through on_connection_change), the RPCs that need LinuxCNC answer
        UNAVAILABLE with REASON_LINUXCNC_GONE, and on_unrecoverable is
        called from a thread of its own, so the caller can replace the
        process. Only the first call does anything. Takes self._lock; may
        be called with it held.
        """
        with self._lock:
            if self._linuxcnc_gone_reason is not None:
                return
            self._linuxcnc_gone_reason = reason
            logger.error(
                f"The LinuxCNC this server is attached to is gone: {reason}. "
                "The server stops answering for it; a new server process is needed"
            )
            if self._on_connection_change is not None and self._connected:
                try:
                    self._on_connection_change(False)
                except Exception as listener_error:
                    logger.error(f"Connection change listener failed: {listener_error}")
            # Open streams end now rather than at their next look: status
            # streams are woken (they then abort with the reason), and the
            # error broker stops, which wakes every StreamErrors call.
            with self._stream_wake_events_lock:
                stream_wake_events = list(self._stream_wake_events)
            for stream_wake_event in stream_wake_events:
                stream_wake_event.set()
            self._error_broker.end_delivery()
        # The listener may stop the server, closing the helper channel can
        # wait for its lock, and this can be called with either lock held,
        # so both are done in a thread of its own.
        reporting_thread = threading.Thread(
            target=self._end_the_helper_and_report_gone,
            args=(f"the LinuxCNC this server was attached to is gone: {reason}",),
            name="linuxcnc-gone-reporter",
            daemon=True,
        )
        try:
            reporting_thread.start()
        except RuntimeError as thread_error:
            # No thread can be started (the interpreter is shutting down);
            # the RPCs still refuse, which is what matters most.
            logger.error(f"Could not report that LinuxCNC is gone: {thread_error}")

    def _admit_helper_message(self) -> tuple[str, str | None]:
        """
        The helper channel's admission gate: asked under the channel's lock
        right before each message is handed to a helper, and the only place
        that decides whether it goes out and through which helper.

        Not gone: through the current helper. Gone and the command only
        stops things: through a helper started after the transition (one
        that predates it may be attached to the LinuxCNC that is gone).
        Gone otherwise: refused, nothing handed over. The gone flag is set
        once, in one assignment under the state lock, and never cleared, so
        reading it here sees the transition as soon as it is declared,
        whether or not the reporting thread has run.
        """
        if self._linuxcnc_gone_reason is None:
            return ADMIT_THROUGH_CURRENT_HELPER, None
        if self._sending_only_a_stop:
            return ADMIT_THROUGH_FRESH_HELPER, None
        return REFUSE, LINUXCNC_GONE_MESSAGE

    @property
    def linuxcnc_is_gone(self) -> bool:
        """Whether the LinuxCNC this servicer was attached to has been found gone."""
        return self._linuxcnc_gone_reason is not None

    def _stops_can_be_sent_when_gone(self) -> bool:
        """
        Whether a stop is still sent once LinuxCNC has been found gone.

        Only with the command helper. Its channel is closed then, so every
        call starts a helper of its own, a new process that attaches to
        whatever LinuxCNC is running now: a stop reaches a restarted
        LinuxCNC, or fails with not_sent when there is none. In-process the
        only command channel is attached to the LinuxCNC that is gone, so a
        stop would go nowhere and is refused like any command.
        """
        return isinstance(self._command_channel, HelperCommandChannel)

    def _end_the_helper_and_report_gone(self, error_text: str) -> None:
        """
        The thread _declare_linuxcnc_gone starts: closes the command helper
        channel (see _stops_can_be_sent_when_gone), then reports through
        on_unrecoverable. Holds no servicer lock.
        """
        command_channel = self._command_channel
        if isinstance(command_channel, HelperCommandChannel):
            try:
                command_channel.close()
            except Exception:
                logger.exception("Closing the command helper channel failed")
        self._report_unrecoverable(error_text, already_logged=True)

    @staticmethod
    def _nml_files_named_in_ini(connected_stat) -> list[str]:
        """The NML files the INI file the status names names (see nml_files_named_in_ini)."""
        # LinuxCNC 2.8's status has no ini_filename.
        ini_filename = getattr(connected_stat, "ini_filename", "")
        if not isinstance(ini_filename, str) or not ini_filename:
            return []
        return linuxcnc_instance.nml_files_named_in_ini(ini_filename)

    def _find_linuxcnc_segment_keys(
        self, ini_nml_files: list[str]
    ) -> "linuxcnc_instance.LinuxCNCSegmentKeys":
        """
        The keys of LinuxCNC's shared memory segments.

        The NML buffers' keys are read from the NML file the linuxcnc module
        uses (its ``nmlfile``), else the one the INI file names (see
        linuxcnc_instance.nml_files_named_in_ini), else DEFAULT_NML_FILE,
        else LinuxCNC's stock keys; HAL's and RTAPI's are fixed. Keys rather
        than "the segments that appeared when we connected": the HAL
        component is created by another servicer, can be attached long
        before the connect (a server started while LinuxCNC was shutting
        down attached the old HAL), and an embedding program may attach
        segments of its own at any time.
        """
        # LinuxCNC's file, not this process's copy of it (the keys are the
        # same, but the log line names the file).
        candidate_nml_files = [nml_file.source_nml_file_path(linuxcnc)]
        candidate_nml_files.extend(ini_nml_files)
        candidate_nml_files.append(DEFAULT_NML_FILE)
        return linuxcnc_instance.linuxcnc_segment_keys(candidate_nml_files)

    def _compare_nml_file_with_ini(self, connected_stat, ini_nml_files: list[str]) -> None:
        """
        Warn once if LinuxCNC's INI file names another NML file than the one
        this server reads LinuxCNC through.

        Before it connects the server knows the INI file only from
        INI_FILE_NAME, which LinuxCNC's launcher sets for the programs it
        starts; then the copy is made from the NML file that INI names (see
        nml_file._source_nml_file). Otherwise it is made from the file the
        linuxcnc module names (its nmlfile), and a different file named in
        the INI the status reports is not followed, only warned about.
        """
        if self._ini_nml_file_compared:
            return
        self._ini_nml_file_compared = True
        ini_filename = getattr(connected_stat, "ini_filename", "")
        source_path = nml_file.source_nml_file_path(linuxcnc)
        if not isinstance(ini_filename, str) or not ini_filename or source_path is None:
            return
        named_files = ini_nml_files
        if not named_files:
            return
        try:
            same_file = os.path.realpath(named_files[0]) == os.path.realpath(source_path)
        except (OSError, ValueError):
            return
        if not same_file:
            logger.warning(
                f"LinuxCNC's INI file {ini_filename} names the NML file {named_files[0]}, "
                f"but this server reads LinuxCNC's buffers as {source_path} describes them "
                "(the linuxcnc module's nmlfile), and its short status read timeout is set "
                "in a copy of that file. To use the INI's file, start the server from "
                "LinuxCNC's environment (loadusr in a HAL file, or [APPLICATIONS]APP), which "
                f"sets {nml_file.INI_FILE_ENVIRONMENT_VARIABLE}, or set "
                f"{nml_file.INI_FILE_ENVIRONMENT_VARIABLE}={ini_filename} for the server"
            )

    def _check_linuxcnc_instance(self) -> bool:
        """
        Whether the LinuxCNC this process is attached to still exists, as far
        as its shared memory segments tell.

        Reads /proc/self/maps and /proc/sysvipc/shm (no lock, no LinuxCNC
        call). Declares LinuxCNC gone and returns False if a segment this
        process has attached was removed. Returns True when all is well and
        when the check cannot be made (not Linux, /proc unreadable), and
        does nothing before the first connect or once LinuxCNC is gone.
        """
        if not self._connected or self._linuxcnc_gone_reason is not None:
            return self._linuxcnc_gone_reason is None
        gone_segments = linuxcnc_instance.gone_linuxcnc_segments(self._linuxcnc_segment_keys)
        if not gone_segments:
            return True
        certain = [segment.description for segment in gone_segments if segment.key_is_certain]
        if not certain:
            # Only keys guessed from LinuxCNC's stock NML file matched (the
            # real one could not be read): reported, but not enough on its
            # own to stop the server. The other two triggers still work.
            for segment in gone_segments:
                if segment.description not in self._guessed_segment_warnings_logged:
                    self._guessed_segment_warnings_logged.add(segment.description)
                    logger.warning(
                        f"A removed shared memory segment matches only a guessed LinuxCNC "
                        f"key ({segment.description}); not treated as LinuxCNC being gone"
                    )
            return True
        self._declare_linuxcnc_gone(
            "shared memory this process has attached was removed ("
            + "; ".join(certain) + ")"
        )
        return False

    def start_watching_linuxcnc_instance(self) -> None:
        """
        Start the thread that checks every LINUXCNC_INSTANCE_CHECK_INTERVAL
        that the LinuxCNC this process is attached to still exists.

        Each pass, once connected: the shared memory check
        (_check_linuxcnc_instance) and one status poll, so that a server
        nobody sends RPCs to still notices within a bounded time, both a
        LinuxCNC that removed its segments and a status channel that fails
        for good. It never connects or reconnects and changes nothing but
        the "gone" state. The thread ends at close() or once LinuxCNC is
        found gone. Called by create_server, not by the constructor, so a
        directly constructed servicer has no such thread. Does nothing if
        the thread was started already.
        """
        with self._lock:
            if self._instance_watch_thread is not None:
                return
            watch_thread = threading.Thread(
                target=self._watch_linuxcnc_instance,
                name="linuxcnc-instance-watch",
                daemon=True,
            )
            watch_thread.start()
            self._instance_watch_thread = watch_thread

    def _watch_linuxcnc_instance(self) -> None:
        """Instance watch thread (see start_watching_linuxcnc_instance)."""
        while not self._stop_requested.wait(LINUXCNC_INSTANCE_CHECK_INTERVAL):
            if self._linuxcnc_gone_reason is not None:
                return
            if not self._connected:
                continue
            if not self._check_linuxcnc_instance():
                return
            try:
                with self._lock:
                    if self._stop_requested.is_set() or self._linuxcnc_gone_reason is not None:
                        return
                    self._poll_status()
            except Exception as poll_error:
                # Counted by _poll_status; an RPC that polls reports it.
                logger.debug(f"Status poll of the instance watch failed: {poll_error}")

    def _linuxcnc_is_reachable(self=None) -> bool:
        """
        Whether LinuxCNC is running, checked from a separate Python process.

        This cannot be checked in this process (verified on the LinuxCNC 2.9
        simulator): a linuxcnc.stat() tried while LinuxCNC is down fails, and
        that one failed attempt breaks the linuxcnc module for the rest of
        the process. Every later attempt fails with "error return without
        exception set", even after LinuxCNC is up. The cause is in the
        module's stat poll (emcmodule.cc, LinuxCNC 2.9 without TOOL_NML):
        the first poll in a process opens the tool table memory, and if that
        fails it sets a process-wide flag after which every poll returns NULL
        without an exception. That first poll can still succeed when the
        status buffer is up and the tool table memory is not, as during a
        LinuxCNC start, so the check polls twice.

        A short-lived child process pays that price instead. It takes 7 ms
        with LinuxCNC running and 15 ms without, on the simulator. This
        process only ever calls _connect() right after a child succeeded.
        A check that cannot be made counts as "not running".

        The child opens its channel with this servicer's copy of the NML
        file. Called on the class (no servicer), it uses the process's
        newest copy.
        """
        if self is not None:
            self._nml_file_path = nml_file.ensure_present(self._nml_file_path)
            private_nml_file = self._nml_file_path
        else:
            private_nml_file = nml_file.ensure_present(nml_file.private_nml_file_path())
        try:
            probe = subprocess.run(
                [sys.executable, "-c", REACHABILITY_PROBE_CODE, private_nml_file or ""],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=REACHABILITY_PROBE_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as e:
            logger.debug(f"LinuxCNC reachability probe could not run: {e}")
            return False
        return probe.returncode == 0

    def start_waiting_for_linuxcnc(self) -> None:
        """
        Start the background thread that connects once LinuxCNC is running.

        It checks for LinuxCNC with exponential backoff
        (INITIAL_RECONNECT_INTERVAL doubling up to
        MAX_WAIT_FOR_LINUXCNC_INTERVAL, for as long as it takes), connects
        when it is there, and then ends. It does not watch the connection
        afterwards (start_watching_linuxcnc_instance does). It also ends, after reporting through on_unrecoverable,
        once MAX_CONNECT_ATTEMPTS_AFTER_GOOD_PROBE connection attempts have
        failed. Does nothing if LinuxCNC is already connected or the thread
        was already started.
        """
        with self._lock:
            if self._connected or self._waiting_thread is not None:
                return
            waiting_thread = threading.Thread(
                target=self._wait_for_linuxcnc,
                name="linuxcnc-connection-waiter",
                daemon=True,
            )
            # Keep the thread only once it runs: close() joins it, and a
            # thread that failed to start cannot be joined.
            waiting_thread.start()
            self._waiting_thread = waiting_thread

    def _wait_for_linuxcnc(self) -> None:
        """Waiting thread: check until LinuxCNC is running, connect, end."""
        retry_interval = INITIAL_RECONNECT_INTERVAL
        seconds_until_next_check = 0.0
        failed_connect_attempts = 0
        consecutive_helper_start_failures = 0
        while not self._stop_requested.wait(seconds_until_next_check):
            seconds_until_next_check = retry_interval
            retry_interval = min(retry_interval * 2, MAX_WAIT_FOR_LINUXCNC_INTERVAL)
            snapshot = self._connection_snapshot()
            if snapshot[0]:
                return
            if not self._linuxcnc_is_reachable():
                consecutive_helper_start_failures = 0
                continue
            try:
                # Does nothing if close() was called during the check.
                if self._connect_if_unchanged_since(snapshot):
                    logger.info(f"Connected to LinuxCNC v{self._version}")
            except CommandNotHandedOver as helper_start_error:
                # The command helper is started first and makes its own
                # connection check. If that fails, only the helper's process
                # has tried to connect, so this process is not affected and
                # the attempt does not count against the limit below. It has
                # a limit of its own: a helper that never starts leaves a
                # server that can never send a command.
                consecutive_helper_start_failures += 1
                if consecutive_helper_start_failures < MAX_HELPER_START_FAILURES_AFTER_GOOD_PROBE:
                    logger.warning(
                        f"Not connected: the command helper could not be started "
                        f"(attempt {consecutive_helper_start_failures} of "
                        f"{MAX_HELPER_START_FAILURES_AFTER_GOOD_PROBE}): {helper_start_error}"
                    )
                    continue
                self._report_unrecoverable(
                    f"the command helper process could not be started "
                    f"{consecutive_helper_start_failures} times in a row although LinuxCNC "
                    f"was reachable, so the server cannot send commands "
                    f"(last error: {helper_start_error})"
                )
                return
            except Exception as e:
                # LinuxCNC went away between the check and the connect. That
                # failed attempt normally leaves the linuxcnc module unable
                # to connect in this process, while the checks (made in
                # child processes) pass again once LinuxCNC is back. Trying
                # for ever would keep the server up and useless, so the
                # attempts are limited.
                failed_connect_attempts += 1
                if failed_connect_attempts < MAX_CONNECT_ATTEMPTS_AFTER_GOOD_PROBE:
                    logger.warning(
                        f"Connecting to LinuxCNC failed although it was reachable "
                        f"(attempt {failed_connect_attempts} of "
                        f"{MAX_CONNECT_ATTEMPTS_AFTER_GOOD_PROBE}): {e}"
                    )
                    continue
                self._report_unrecoverable(
                    f"connecting to LinuxCNC failed {failed_connect_attempts} times "
                    f"although LinuxCNC was reachable (last error: {e})"
                )
                return

    def _report_unrecoverable(self, error_text: str, already_logged: bool = False) -> None:
        """
        Log that this process has to be restarted, and tell the listener.

        Called from a background thread (the waiting thread, or the one
        _declare_linuxcnc_gone starts) with no lock held, so the listener
        may take its time or stop the server. Only the first call reports;
        the conditions behind it all end the same way. Says nothing once
        close() has been called: a server that is stopping needs no restart.
        The flag is read right before the listener is called, and the
        listener is called before anything is logged, to keep the time in
        which close() can slip in between as short as possible. It cannot
        be closed altogether without making close() wait for the listener.
        """
        if self._stop_requested.is_set():
            return
        with self._unrecoverable_report_lock:
            if self._unrecoverable_reported:
                return
            self._unrecoverable_reported = True
        if self._on_unrecoverable is not None:
            try:
                self._on_unrecoverable(error_text)
            except Exception as e:
                logger.error(f"Unrecoverable-connection listener failed: {e}")
        if not already_logged:
            logger.error(
                f"This process can no longer connect to LinuxCNC: {error_text}. "
                "The server stays disconnected until it is restarted."
            )

    def _reconnect(self, failed_connection: tuple[bool, int] | None = None) -> bool:
        """
        Attempt to reconnect with exponential backoff.

        Called by an RPC whose poll of LinuxCNC raised.

        Args:
            failed_connection: _connection_snapshot() of the connection whose
                failure is the reason for reconnecting, taken in the lock
                hold in which it failed. If another thread has replaced the
                connection since, this leaves the new one alone: replacing it
                would drop the command a WaitComplete is waiting on. Without
                it, the connection as it is now is the one replaced.

        Returns:
            True if there is a new connection (made here or by another
            thread meanwhile), False if all attempts failed or the servicer
            is closing.
        """
        snapshot = (
            failed_connection if failed_connection is not None
            else self._connection_snapshot()
        )
        interval = INITIAL_RECONNECT_INTERVAL
        while interval <= MAX_RECONNECT_INTERVAL:
            if self._stop_requested.is_set() or self._linuxcnc_gone_reason is not None:
                return False
            # Never try to connect from this process while LinuxCNC may be
            # down: one failed attempt breaks the linuxcnc module for good
            # (see _linuxcnc_is_reachable). Ask a child process first.
            if self._linuxcnc_is_reachable():
                try:
                    logger.info("Attempting to reconnect to LinuxCNC...")
                    if self._connect_if_unchanged_since(snapshot):
                        logger.info("Reconnected to LinuxCNC successfully")
                        return True
                    # Another RPC replaced the connection first (leave what
                    # it did alone), or the servicer is closing, or the
                    # LinuxCNC it was attached to is gone.
                    return not (
                        self._stop_requested.is_set()
                        or self._linuxcnc_gone_reason is not None
                    )
                except Exception as e:
                    logger.warning(f"Reconnect failed, retrying in {interval}s: {e}")
            else:
                logger.warning(f"LinuxCNC is not reachable, retrying in {interval}s")
            time.sleep(interval)
            interval *= 2
        logger.error("Failed to reconnect to LinuxCNC after max retries")
        return False

    def _poll_error_channel(self):
        """
        Read one message from LinuxCNC's error channel, for the error broker.

        Returns (kind, text) or None. A read that timed out is not a
        message: LinuxCNC's module returns it as kind TIMED_OUT_ERROR_KIND
        ("unrecognized error -1"), and the channel raises
        ERROR_CHANNEL_INVALID_ERROR from then on. Both leave the channel to
        be replaced (_replace_error_channel), as the status channel is, and
        nothing is returned for them.
        """
        with self._lock:
            # Nothing is read once close() has been called, also by a reader
            # that was waiting for the lock at the time.
            if (
                not self._connected
                or self._stop_requested.is_set()
                or self._linuxcnc_gone_reason is not None
            ):
                return None
            # The reader checked the mode before it waited for this lock;
            # a connect may have changed it meanwhile (auto deciding
            # on-demand where it read always). Only this check, made under
            # the lock the connect holds while it decides, is current.
            if not self._error_broker.may_read_now():
                return None
            # A replacement's first poll takes a message like any poll, so it
            # is made only under the same decision.
            if self._error_channel_replacement.pending:
                return self._replace_error_channel()
            try:
                polled = self._error_channel.poll()
            except linuxcnc.error as poll_error:
                if str(poll_error) != ERROR_CHANNEL_INVALID_ERROR:
                    raise
                self._error_channel_replacement.begin(time.monotonic(), str(poll_error))
                return self._replace_error_channel()
            if _is_timed_out_error_read(polled):
                self._error_channel_replacement.begin(
                    time.monotonic(), f"the read returned {polled!r}"
                )
                return self._replace_error_channel()
            return polled

    def _replace_error_channel(self):
        """
        Try a new error channel in place of one that cannot be read, if an
        attempt is due. Caller holds self._lock.

        Its first poll takes a message from LinuxCNC's queue like any poll,
        so a message it reads is returned, and the channel is in use from
        then on. A read that timed out leaves it unused (pinned, as every
        channel is) and returns None, as does an attempt that is not due. A
        linuxcnc.error from the new channel is raised (the broker logs it
        and waits); the next attempt is scheduled all the same.
        """
        replacement = self._error_channel_replacement
        now = time.monotonic()
        attempt_allowed, semaphore_read_free = self._replacement_attempt_allowed(
            replacement, "emcError", now
        )
        if not attempt_allowed:
            return None
        replacement.record_attempt(now, semaphore_read_free)
        self._count_channel_made_for_a_stall("error")
        self._nml_file_path = nml_file.ensure_present(self._nml_file_path)
        new_error_channel = linuxcnc.error_channel()
        _never_destroy(new_error_channel)
        polled = new_error_channel.poll()
        if _is_timed_out_error_read(polled):
            return None
        self._error_channel = new_error_channel
        replacement.end(time.monotonic())
        return polled

    def _error_to_proto(self, buffered_error: BufferedError) -> linuxcnc_pb2.ErrorMessage:
        """Convert a message held by the error broker to its protobuf form."""
        return linuxcnc_pb2.ErrorMessage(
            type=self._map_error_type(buffered_error.error_kind),
            message=buffered_error.message,
            timestamp=buffered_error.timestamp_ns,
            sequence=buffered_error.sequence,
        )

    def _recent_errors(self) -> list[linuxcnc_pb2.ErrorMessage]:
        """The newest error messages the server has read, for LinuxCNCStatus.errors."""
        return [
            self._error_to_proto(buffered_error)
            for buffered_error in self._error_broker.recent(STATUS_ERRORS_LIMIT)
        ]

    def _poll_and_map_status(self) -> linuxcnc_pb2.LinuxCNCStatus:
        """
        Poll LinuxCNC and build the status message. Caller must hold self._lock.
        """
        # The poll alone counts towards MAX_CONSECUTIVE_STATUS_POLL_FAILURES;
        # a value the mapper cannot handle says nothing about the channel.
        self._poll_status()
        mapper = LinuxCNCMapper(self._stat, version=self._version)
        return mapper.map_to_proto(errors=self._recent_errors())

    @staticmethod
    def _unexpected_failure_details(rpc_name: str, unexpected_error: Exception) -> str:
        """
        Log an exception no RPC expects from LinuxCNC and word it for the client.

        A status poll can fail with something other than linuxcnc.error (some
        builds return NULL without setting an exception, which Python raises
        as SystemError). Left alone it would reach the client as UNKNOWN.
        Call from inside the except block, so the traceback is logged.
        """
        logger.exception(f"Unexpected error in {rpc_name}")
        return f"{rpc_name} failed: {type(unexpected_error).__name__}: {unexpected_error}"

    def close(self) -> None:
        """
        Stop the servicer's background threads. Call when the server shuts down.

        Returns within CLOSE_LOCK_TIMEOUT plus the three thread joins (2 s
        each) and about a second for the command helper, even if the
        servicer lock is never released, so a thread can still be alive
        then. Normally nothing connects to LinuxCNC after this has returned.
        The exception is a connect that was already under way and held the
        lock for longer than CLOSE_LOCK_TIMEOUT: it can still finish
        afterwards. No connect starts and the error channel is not read
        after close() was called. May be called more than once.

        The command lock is never taken here: a command in progress can
        hold it for as long as LinuxCNC's task does not answer. The command
        helper is ended if it is idle. One that is in a send is left to
        finish it and is ended by the thread that waits for its reply.
        """
        # A connect checks this flag and publishes its channels in one lock
        # hold, so from here on no new connect starts.
        self._stop_requested.set()
        # Streams register their event before checking the stop flag, so one
        # that missed the flag is in this set. Woken before the wait for the
        # servicer lock, so they end even if that lock is never released.
        with self._stream_wake_events_lock:
            stream_wake_events = list(self._stream_wake_events)
        for stream_wake_event in stream_wake_events:
            stream_wake_event.set()
        # Passing through the lock waits out a connect that checked the flag
        # just before. The wait is bounded: shutdown must not hang on a lock
        # that is, for whatever reason, not released.
        if self._lock.acquire(timeout=CLOSE_LOCK_TIMEOUT):
            self._lock.release()
        else:
            logger.warning(
                "The servicer lock was not released in time during shutdown; "
                "going on without it"
            )
        # A connect still under way sees the flag when it publishes and ends
        # the helper it started, so this is the last one.
        command_channel = self._command_channel
        if isinstance(command_channel, HelperCommandChannel):
            command_channel.close()
        waiting_thread = self._waiting_thread
        self._error_broker.stop()
        if waiting_thread is not None and waiting_thread is not threading.current_thread():
            # Normally immediate. A reachability check in progress, or the
            # lock being held, can keep the thread longer; it exits right
            # after without connecting, so there is no need to wait that out.
            waiting_thread.join(timeout=CLOSE_JOIN_TIMEOUT)
        watch_thread = self._instance_watch_thread
        if watch_thread is not None and watch_thread is not threading.current_thread():
            # Wakes at once on the stop flag; at most one status poll or
            # /proc read is in progress.
            watch_thread.join(timeout=CLOSE_JOIN_TIMEOUT)

    def _next_serial(self) -> int:
        """Get next command serial number, within 1..MAX_RESPONSE_SERIAL."""
        with self._lock:
            self._command_serial = self._command_serial % MAX_RESPONSE_SERIAL + 1
            return self._command_serial

    def _acquire_lock_until(self, deadline: float, context: grpc.ServicerContext) -> bool:
        """
        Take self._lock, giving up at deadline (a time.monotonic() value)
        or when the RPC behind context is no longer active.

        Returns whether the lock was taken; the caller releases it. At or
        past the deadline the lock is still taken if it is free.
        """
        while True:
            seconds_remaining = max(0.0, deadline - time.monotonic())
            # Short attempts, so that a cancelled RPC gives up its worker
            # thread while another RPC still holds the lock. They also keep
            # the timeout far below threading.TIMEOUT_MAX, above which
            # acquire() raises OverflowError (an infinite deadline).
            if self._lock.acquire(timeout=min(seconds_remaining, LOCK_ACQUIRE_SLICE)):
                return True
            if seconds_remaining <= LOCK_ACQUIRE_SLICE:
                return False
            if not context.is_active():
                return False

    def _reason_not_to_send(
        self, request: linuxcnc_pb2.LinuxCNCCommand, context: grpc.ServicerContext
    ) -> str | None:
        """
        Why a command must not be sent to LinuxCNC any more, or None.

        Asked while the command waits for the command lock, and once more
        with that lock held, right before the command's handler runs. A
        command that only stops things is refused here only once LinuxCNC
        is gone and commands are sent in-process (_stops_can_be_sent_when_gone).
        """
        if self._linuxcnc_gone_reason is not None and not self._stops_can_be_sent_when_gone():
            return LINUXCNC_GONE_MESSAGE
        if _only_stops_things(request):
            return None
        if self._stop_requested.is_set():
            return SERVER_SHUTTING_DOWN_MESSAGE
        if self._linuxcnc_gone_reason is not None:
            return LINUXCNC_GONE_MESSAGE
        if not context.is_active():
            return REQUEST_NO_LONGER_ACTIVE_MESSAGE
        return None

    def _read_linuxcnc_command_serial(self) -> int | None:
        """
        Read LinuxCNC's serial for the command most recently sent.

        ``linuxcnc.command`` exposes it as the read-only ``serial`` member
        (LinuxCNC 2.8+); the helper channel has the same member. Returns
        None if the attribute is missing or isn't an int. Caller must hold
        the command lock.
        """
        return _as_plain_int(getattr(self._command_channel, "serial", None))

    def _sample_echo_serial_before_dispatch(self) -> int | None:
        """
        Sample the echo serial before a dispatch. Caller holds the command lock.

        It has to be taken *before* the handler runs: LinuxCNC's send blocks
        until the echo serial has caught up, so a sample taken afterwards
        would never be seen to advance. Two uses:

        - With bindings that expose ``command.serial``, the status check in
          _send_in_turn: on one LinuxCNC the echo serial read before a send
          is always behind the serial that send gets. A failed poll returns
          None (no check is made) and does not stop the command: a stop
          must still go out when the status cannot be read.
        - Without them, the WaitComplete fallback baseline. A failed poll is
          not swallowed there for a command that does not only stop things:
          without the sample the command could not be tracked, and
          WaitComplete would report on an older command or on none. The
          exception reaches SendCommand, which answers RCS_ERROR without
          dispatching. A stop is sent anyway, without a baseline: it then
          leaves no dispatch record, so an untargeted WaitComplete reports
          on the command before it (RCS_DONE at once if there was none), and
          acknowledged stays unset (there is no serial).
        """
        if self._read_linuxcnc_command_serial() is None:
            try:
                with self._lock:
                    self._poll_status()
                    return _as_plain_int(self._stat.echo_serial_number)
            except Exception as poll_error:
                if not self._sending_only_a_stop:
                    raise
                logger.warning(
                    f"Could not read the status before sending a stop ({poll_error}); "
                    "sent without a baseline, so its completion cannot be tracked"
                )
                return None
        try:
            with self._lock:
                self._poll_status()
                return _as_plain_int(self._stat.echo_serial_number)
        except Exception as poll_error:
            logger.warning(f"Could not read the status before sending a command: {poll_error}")
            return None

    def _record_dispatch(
        self,
        echo_serial_before_dispatch: int | None,
        accept_for_targeted_waits: bool = True,
    ) -> int | None:
        """
        Remember the command just dispatched as the one WaitComplete waits on.

        Call only after the handler succeeded, in the same hold of the
        command lock, so the serial read here belongs to this command.
        Caller must hold both locks. With accept_for_targeted_waits False
        the serial is not added to _issued_linuxcnc_serials, so a targeted
        WaitComplete refuses it.

        Returns LinuxCNC's serial for the command, or None if the bindings
        don't expose it.
        """
        linuxcnc_serial = self._read_linuxcnc_command_serial()
        if linuxcnc_serial is None and echo_serial_before_dispatch is None:
            return None
        self._latest_dispatch_record = DispatchRecord(
            linuxcnc_serial=linuxcnc_serial,
            echo_serial_before_dispatch=(
                None if linuxcnc_serial is not None else echo_serial_before_dispatch
            ),
        )
        if linuxcnc_serial is not None and accept_for_targeted_waits:
            self._issued_linuxcnc_serials.append(linuxcnc_serial)
        return linuxcnc_serial

    @staticmethod
    def _completion_state(
        dispatch_record: DispatchRecord | None,
        echo_serial_number: int,
        task_rcs_state: int,
    ) -> int | None:
        """
        Decide whether the awaited command has finished.

        Returns linuxcnc.RCS_DONE or linuxcnc.RCS_ERROR once it has, or None
        while the wait should go on.
        """
        if dispatch_record is None:
            # Nothing this server sent is being tracked (nothing sent yet, or
            # a reconnect cleared the records), so there is no command to
            # wait for: report done straight away, whatever the task is
            # doing. This is the server's own rule; linuxcnc's
            # wait_complete() has no such case.
            return linuxcnc.RCS_DONE

        task_is_idle = task_rcs_state in (linuxcnc.RCS_DONE, linuxcnc.RCS_ERROR)

        if dispatch_record.linuxcnc_serial is not None:
            serials_ahead = _signed_serial_difference(
                echo_serial_number, dispatch_record.linuxcnc_serial
            )
            if serials_ahead > 0:
                # A later command has been echoed. The task state now
                # belongs to that later command, so nothing more can be
                # learned about ours here; ours may even still be running
                # (a move, with an override sent after it). Same rule as
                # linuxcnc's own wait_complete().
                return linuxcnc.RCS_DONE
            if serials_ahead == 0 and task_is_idle:
                return task_rcs_state
            return None  # not picked up yet, or still executing ours

        # Fallback: no LinuxCNC serial, so wait for the echo serial to move
        # past where it was before we dispatched, and for the task to be idle.
        echo_has_advanced = _signed_serial_difference(
            echo_serial_number, dispatch_record.echo_serial_before_dispatch
        ) > 0
        if echo_has_advanced and task_is_idle:
            return task_rcs_state
        return None

    def _validate_joint_index(self, index: int, is_joint: bool = False) -> None:
        """
        Validate that a joint or axis index names one that exists.

        No negative index passes: home and unhome handle their own -1 ("all
        joints") before calling this.
        """
        bound_name = "joint" if is_joint else "axis"

        def bound_from_status():
            if is_joint:
                max_index = len(self._stat.joint)
                # stat.joint always has 16 entries; only the first
                # stat.joints of them are joints the machine has.
                configured_joint_count = _as_plain_int(getattr(self._stat, 'joints', None))
                if configured_joint_count is not None and 0 < configured_joint_count < max_index:
                    max_index = configured_joint_count
                return max_index
            return len(self._stat.axis)

        max_index = self._index_bound(bound_name, bound_from_status)
        if index == -1 and not is_joint:
            raise ValueError("axis index -1 is not valid")
        if index < 0 or index >= max_index:
            label = "joint" if is_joint else "axis"
            raise ValueError(f"{label} index {index} out of range (0..{max_index - 1})")

    def _index_bound(self, bound_name: str, bound_from_status: Callable[[], int]) -> int:
        """
        The bound an index is checked against: the machine's own count from
        a fresh status read, or, for a stop, the binding's fixed array size.

        A stop must not depend on a status read, nor on the counts of a
        LinuxCNC that is gone (a restarted one may have more joints or
        spindles). So a jog stop or spindle off is checked against
        BINDING_INDEX_BOUNDS once LinuxCNC is gone and whenever the status
        cannot be read. Whether LinuxCNC is gone is decided under the state
        lock, in the same hold as the read: it can be found gone while this
        waits for the lock, and the old machine's counts must not then be
        used. Negative indices are refused by the callers in every case.
        Anything that is not a stop re-raises a failed read.
        """
        try:
            with self._lock:
                if self._sending_only_a_stop and self._linuxcnc_gone_reason is not None:
                    return BINDING_INDEX_BOUNDS[bound_name]
                self._poll_status()
                return bound_from_status()
        except Exception as poll_error:
            if not self._sending_only_a_stop:
                raise
            logger.warning(
                f"Status unreadable ({type(poll_error).__name__}); checking the stop's "
                f"{bound_name} index against the fixed bound {BINDING_INDEX_BOUNDS[bound_name]}"
            )
            return BINDING_INDEX_BOUNDS[bound_name]

    def _refuse_while_status_unreadable(self) -> None:
        """
        Raise StatusUnreadable if LinuxCNC's status cannot be read right now
        (see _poll_status), for a command that has no index to check against
        the status but should not go out unseen: home and unhome of all
        joints. They are not stops, and a client cannot see the machine
        meanwhile. Every other failure of the read is ignored here, so they
        go out as before when the status is broken in another way.
        """
        with self._lock:
            try:
                self._poll_status()
            except StatusUnreadable:
                raise
            except Exception as poll_error:
                logger.debug(f"Status read before homing all joints failed: {poll_error}")

    def _validate_spindle_index(self, index: int) -> None:
        """Validate that a spindle index names a spindle the machine has."""

        def bound_from_status():
            max_index = len(self._stat.spindle)
            # stat.spindle always has 8 entries; only the first
            # stat.spindles of them are spindles the machine has.
            configured_spindle_count = _as_plain_int(getattr(self._stat, 'spindles', None))
            if configured_spindle_count is not None and 0 < configured_spindle_count < max_index:
                max_index = configured_spindle_count
            return max_index

        max_index = self._index_bound("spindle", bound_from_status)
        if index < 0 or index >= max_index:
            raise ValueError(f"spindle index {index} out of range (0..{max_index - 1})")

    def _resolved_nc_files_dir(self) -> Path:
        """
        The NC files directory with symlinks resolved.

        Raises OSError (ELOOP) on every Python version if the directory path
        goes through more symbolic links than the kernel follows (a loop, or
        a very long chain).
        """
        configured_dir = Path(
            self._nc_files_dir
            or os.getenv("LINUXCNC_NC_FILES", DEFAULT_NC_FILES_DIR)
        )
        try:
            resolved_dir = configured_dir.resolve()
        except RuntimeError:
            # Older Pythons report a symlink loop from resolve() this way.
            raise OSError(
                errno.ELOOP, "Too many levels of symbolic links", str(configured_dir)
            ) from None
        # Newer Pythons resolve a symlink loop without complaint and return a
        # path that still contains the link, so ask the kernel. Any other
        # failure (a directory that does not exist yet) is left to the caller.
        try:
            os.stat(configured_dir)
        except OSError as stat_error:
            if stat_error.errno == errno.ELOOP:
                raise
        return resolved_dir

    def _validate_nc_path(self, filename: str) -> Path:
        """Validate and resolve a filename relative to the NC files directory.

        Returns the resolved absolute Path.
        Raises ValueError on any validation failure.
        """
        if not filename or not filename.strip():
            raise ValueError("Filename must not be empty")
        if "\x00" in filename:
            raise ValueError("Filename must not contain null bytes")
        # Worded as the kernel words it: the cause may be a loop or just a
        # chain of links longer than the kernel follows.
        too_many_links_message = f"Too many levels of symbolic links: {filename}"
        try:
            allowed_dir = Path(
                self._nc_files_dir
                or os.getenv("LINUXCNC_NC_FILES", DEFAULT_NC_FILES_DIR)
            ).resolve()
            # Newer Pythons resolve a symlink loop without complaint and
            # return a path that still contains the link, so ask the kernel.
            try:
                os.stat(allowed_dir / filename)
            except OSError as stat_error:
                if stat_error.errno == errno.ELOOP:
                    raise ValueError(too_many_links_message) from None
            resolved = (allowed_dir / filename).resolve()
        except RuntimeError:
            # Older Pythons report a symlink loop from resolve() this way.
            raise ValueError(too_many_links_message) from None
        if not resolved.is_relative_to(allowed_dir):
            raise ValueError(
                f"Path must be within allowed directory: {allowed_dir}"
            )
        return resolved

    @staticmethod
    def _stat_if_exists(path: Path) -> os.stat_result | None:
        """
        One os.stat of path (following links), or None if nothing is there.

        Callers take existence and file type from this one result, so the
        two cannot disagree when the path changes meanwhile. A path that
        runs into a symbolic link loop names nothing either.
        """
        try:
            return os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as stat_error:
            if stat_error.errno == errno.ELOOP:
                return None
            raise

    @staticmethod
    def _is_upload_temporary_name(name: str) -> bool:
        """Whether name is one UploadFile gives the file it is still writing."""
        return name.startswith(UPLOAD_TEMPORARY_PREFIX) and name.endswith(
            UPLOAD_TEMPORARY_SUFFIX
        )

    @staticmethod
    def _remove_upload_temporary_file(temporary_path: Path) -> None:
        """Remove an upload's temporary file; a failure is logged, not raised."""
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        except OSError as unlink_error:
            logger.error(
                f"UploadFile: could not remove temporary file {temporary_path}: {unlink_error}"
            )

    def _write_upload_temporary_file(
        self, directory: Path, content: str, permission_bits: int | None
    ) -> Path:
        """
        Write content to a new temporary file in directory and return its path.

        The name holds a random token, so it cannot collide with a user's
        file or another upload, and the file is created exclusively without
        following a link. It is created with the mode a plain open() gives
        (0666 less the umask); permission_bits, when given, replaces that.
        If anything fails the temporary file is removed.
        """
        temporary_path = directory / (
            f"{UPLOAD_TEMPORARY_PREFIX}{secrets.token_hex(16)}{UPLOAD_TEMPORARY_SUFFIX}"
        )
        file_descriptor = os.open(
            temporary_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o666,
        )
        try:
            try:
                # Text mode with the default encoding, as write_text() used.
                temporary_file = os.fdopen(file_descriptor, "w")
            except BaseException:
                os.close(file_descriptor)
                raise
            with temporary_file:
                temporary_file.write(content)
                if permission_bits is not None:
                    os.fchmod(file_descriptor, permission_bits)
        except BaseException:
            self._remove_upload_temporary_file(temporary_path)
            raise
        return temporary_path

    # =========================================================================
    # GetStatus RPC
    # =========================================================================

    def GetStatus(
        self,
        request: linuxcnc_pb2.GetStatusRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.LinuxCNCStatus:
        """
        Get current LinuxCNC status.

        Polls the LinuxCNC stat channel and returns the current machine status.
        Attempts to reconnect if the connection is lost.
        """
        logger.debug("GetStatus called")
        if self._abort_if_disconnected(context):
            return
        connection_polled = None
        linuxcnc_found_gone = False
        status_unreadable = False
        try:
            with self._lock:
                # Checked in the lock hold of the poll: LinuxCNC may have been
                # found gone since the check at the top, and a status read
                # from it must not be returned as a success.
                if self._linuxcnc_gone_reason is not None:
                    linuxcnc_found_gone = True
                else:
                    connection_polled = self._connection_snapshot()
                    return self._poll_and_map_status()
        except StatusUnreadable:
            # Aborted below, outside the try.
            status_unreadable = True
        except linuxcnc.error as e:
            logger.error(f"LinuxCNC error in GetStatus: {e}")
            retry_failure_details = None
            if self._reconnect(connection_polled):
                try:
                    with self._lock:
                        if self._linuxcnc_gone_reason is None:
                            return self._poll_and_map_status()
                        linuxcnc_found_gone = True
                except StatusUnreadable:
                    status_unreadable = True
                except linuxcnc.error as retry_error:
                    logger.error(f"GetStatus failed after reconnect: {retry_error}")
                except Exception as retry_error:
                    # Recorded here and aborted below: the abort raises, and
                    # this clause would catch it.
                    retry_failure_details = self._unexpected_failure_details(
                        "GetStatus", retry_error
                    )
            if linuxcnc_found_gone:
                self._abort_linuxcnc_gone(context)
            elif status_unreadable:
                self._abort_status_unreadable(context)
            elif retry_failure_details is not None:
                context.abort(grpc.StatusCode.INTERNAL, retry_failure_details)
            else:
                context.abort(grpc.StatusCode.UNAVAILABLE, f"LinuxCNC unavailable: {e}")
            return
        except Exception as e:
            # Nothing in the try block aborts, so this cannot catch an abort.
            context.abort(
                grpc.StatusCode.INTERNAL, self._unexpected_failure_details("GetStatus", e)
            )
            return
        # Outside the try: the abort raises, and the clauses above would
        # catch it.
        if linuxcnc_found_gone:
            self._abort_linuxcnc_gone(context)
        elif status_unreadable:
            self._abort_status_unreadable(context)

    # =========================================================================
    # SendCommand RPC
    # =========================================================================

    def SendCommand(
        self,
        request: linuxcnc_pb2.LinuxCNCCommand,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.CommandResponse:
        """
        Send a command to LinuxCNC.

        Dispatches to the appropriate command handler based on the command type.

        RCS_DONE in the response means the command was *dispatched* to
        LinuxCNC, not that it finished executing. The response serial is
        request.serial if the client set one, otherwise this server's own
        counter; it is not LinuxCNC's serial and must not be compared with
        echo_serial_number.

        LinuxCNC's real serial for the command is returned separately in
        linuxcnc_serial (unset if nothing was dispatched or the bindings
        don't expose it). It identifies the command handed to LinuxCNC; it
        does not prove the task received it. LinuxCNC's send normally returns
        once the task has echoed the serial, but it gives up after about 5
        seconds without an error if the task does not answer. WaitComplete
        (which can be given that value to wait on this command's serial) or
        the status confirms receipt and completion.

        A command LinuxCNC did not take is refused. When the write to
        LinuxCNC's command channel fails, the bindings return normally and
        leave command.serial at the previous command's value. If LinuxCNC
        took none of the command's messages (counted through the helper,
        see _linuxcnc_took_a_message) the answer is RCS_ERROR with no
        linuxcnc_serial, and nothing is recorded as dispatched. This needs
        bindings that expose command.serial.

        The check sees only "no message was taken at all". A handler
        that sends several messages (coolant, set_limit, override_config,
        program_options, and program open, which LinuxCNC sends as a close
        followed by the open) is answered RCS_DONE if at least one message
        was taken, and linuxcnc_serial is then the serial of the last
        message LinuxCNC took, which need not be the last one sent.

        acknowledged says whether the task had echoed the command's serial
        when the send returned (see _task_has_echoed); not_sent is true when
        it is certain that nothing was written to LinuxCNC (see
        _nothing_was_written). Neither changes what the status means.

        Once the LinuxCNC the server is attached to has been found gone,
        every command is answered UNAVAILABLE, except, with the command
        helper, one that only stops things. That is sent through a helper
        started for it (see _stops_can_be_sent_when_gone): it reaches the
        LinuxCNC that is running now, or fails with not_sent if none is.
        Its linuxcnc_serial is not accepted by a targeted WaitComplete and
        acknowledged stays unset, because the status is not that LinuxCNC's.
        """
        if self._abort_if_disconnected(
            context,
            allow_when_linuxcnc_is_gone=(
                _only_stops_things(request) and self._stops_can_be_sent_when_gone()
            ),
        ):
            return
        serial = request.serial or self._next_serial()
        command_type = request.WhichOneof("command")
        logger.debug(f"SendCommand: {command_type} (serial={serial})")

        handler = self._command_handlers.get(command_type)
        if handler is None:
            logger.error(f"No handler for command type: {command_type}")
            return self._not_sent_response(serial, f"Unknown command type: {command_type}")
        try:
            return self._send_in_turn(request, context, serial, command_type, handler)
        except Exception as e:
            # Nothing is known here about what reached LinuxCNC, so not_sent
            # stays unset.
            logger.error(f"Command failed: {e}")
            return linuxcnc_pb2.CommandResponse(
                serial=serial,
                status=linuxcnc_pb2.RCS_ERROR,
                error_message=str(e)
            )

    @staticmethod
    def _not_sent_response(serial: int, error_message: str) -> linuxcnc_pb2.CommandResponse:
        """RCS_ERROR for a command of which certainly nothing went to LinuxCNC."""
        return linuxcnc_pb2.CommandResponse(
            serial=serial,
            status=linuxcnc_pb2.RCS_ERROR,
            error_message=error_message,
            not_sent=True,
        )

    def _send_in_turn(
        self,
        request: linuxcnc_pb2.LinuxCNCCommand,
        context: grpc.ServicerContext,
        serial: int,
        command_type: str,
        handler: Callable[[linuxcnc_pb2.LinuxCNCCommand], None],
    ) -> linuxcnc_pb2.CommandResponse:
        """
        Wait for the command lock, send the command, and build the response.

        The command lock is held for the whole command. The state lock is
        taken only for the short steps that read the status or change the
        dispatch records, never across a send.
        """
        # A command can wait here for seconds behind one that LinuxCNC's
        # task is not answering. One that may no longer be sent (the server
        # began to stop, or its client went away) gives up its place and its
        # worker thread without waiting for its turn.
        while not self._command_lock.acquire(timeout=LOCK_ACQUIRE_SLICE):
            reason_not_to_send = self._reason_not_to_send(request, context)
            if reason_not_to_send is not None:
                logger.warning(f"Command not sent: {command_type} ({reason_not_to_send})")
                return self._not_sent_response(serial, reason_not_to_send)
        command_channel = self._command_channel
        self._sending_only_a_stop = _only_stops_things(request)
        try:
            try:
                if isinstance(command_channel, HelperCommandChannel):
                    # Replaces a helper that died while idle, before the
                    # serial is read below.
                    command_channel.begin_command()
                echo_serial_before_dispatch = self._sample_echo_serial_before_dispatch()
            except Exception as preparation_error:
                # No handler has run, so nothing was sent.
                logger.error(f"Command not sent: {command_type} ({preparation_error})")
                return self._not_sent_response(serial, str(preparation_error))
            linuxcnc_serial_before_dispatch = self._read_linuxcnc_command_serial()
            # Every command looks at the shared memory segments first (two
            # small /proc reads): a command must not be written into the
            # queue of a LinuxCNC that has gone away.
            self._check_linuxcnc_instance()
            # Asked again here, with the command lock held and as the last
            # step before the handler: the answer may have changed while the
            # command waited for its turn or while a helper was started. A
            # command that only stops things is always sent.
            reason_not_to_send = self._reason_not_to_send(request, context)
            if reason_not_to_send is not None:
                logger.warning(f"Command not sent: {command_type} ({reason_not_to_send})")
                return self._not_sent_response(serial, reason_not_to_send)
            self._handler_reached_command_channel = False
            self._begin_outstanding_dispatch()
            try:
                handler(request)
            except Exception as handler_error:
                logger.error(f"Command failed: {handler_error}")
                response = linuxcnc_pb2.CommandResponse(
                    serial=serial,
                    status=linuxcnc_pb2.RCS_ERROR,
                    error_message=str(handler_error),
                )
                linuxcnc_serial_after_failure = self._read_linuxcnc_command_serial()
                if self._nothing_was_written(
                    command_channel,
                    linuxcnc_serial_before_dispatch,
                    linuxcnc_serial_after_failure,
                ):
                    response.not_sent = True
                elif self._linuxcnc_took_a_message(
                    command_channel,
                    linuxcnc_serial_before_dispatch,
                    linuxcnc_serial_after_failure,
                ):
                    # Some handlers send several LinuxCNC messages (coolant,
                    # set_limit, override_config, ...). If one fails after
                    # an earlier one went out, LinuxCNC has still been given
                    # something new to do, and that is what WaitComplete
                    # must wait on from now on.
                    with self._lock:
                        self._record_dispatch(
                            None,
                            accept_for_targeted_waits=self._status_can_judge(
                                command_type,
                                echo_serial_before_dispatch,
                                linuxcnc_serial_after_failure,
                            ),
                        )
                # Otherwise the previous record stays. That includes a
                # command lost with its helper before any of its messages
                # was known to have gone out; if an earlier message of it
                # is known to have gone out, that message was recorded just
                # above, as for any part-sent command.
                self._finish_outstanding_dispatch()
                return response
            with self._lock:
                linuxcnc_serial_after_dispatch = self._read_linuxcnc_command_serial()
                if self._linuxcnc_took_a_message(
                    command_channel,
                    linuxcnc_serial_before_dispatch,
                    linuxcnc_serial_after_dispatch,
                ) is False:
                    # LinuxCNC's send returns without raising when its
                    # write fails, and command.serial is then still the
                    # previous command's. Publishing or recording it
                    # would make a wait report on that other command.
                    logger.error(
                        f"Command not accepted by LinuxCNC: {command_type} "
                        f"(no message taken; command serial {linuxcnc_serial_after_dispatch})"
                    )
                    self._finish_outstanding_dispatch()
                    return self._not_sent_response(serial, COMMAND_NOT_ACCEPTED_MESSAGE)
                status_can_judge = self._status_can_judge(
                    command_type, echo_serial_before_dispatch, linuxcnc_serial_after_dispatch
                )
                linuxcnc_serial = self._record_dispatch(
                    echo_serial_before_dispatch, accept_for_targeted_waits=status_can_judge
                )
                self._finish_outstanding_dispatch()
            response = linuxcnc_pb2.CommandResponse(
                serial=serial,
                status=linuxcnc_pb2.RCS_DONE,
                error_message=""
            )
            if linuxcnc_serial is not None:
                response.linuxcnc_serial = linuxcnc_serial
            if linuxcnc_serial is not None and status_can_judge:
                # The command is dispatched and recorded; whatever happens
                # to this last look at the status cannot change that.
                acknowledged = self._task_has_echoed(linuxcnc_serial)
                if acknowledged is not None:
                    response.acknowledged = acknowledged
                if acknowledged is False:
                    logger.warning(
                        f"LinuxCNC's task has not taken the command: {command_type} "
                        f"(serial {linuxcnc_serial}). It stays in LinuxCNC's queue and "
                        "runs when the task answers again, as long as that LinuxCNC "
                        "is still running"
                    )
            return response
        finally:
            self._sending_only_a_stop = False
            try:
                # Normally done already; this covers an exception that
                # escaped the bookkeeping, so the marker never stays.
                self._finish_outstanding_dispatch()
            except Exception:
                logger.exception("Clearing the outstanding command failed")
            finally:
                self._command_lock.release()
            if isinstance(command_channel, HelperCommandChannel):
                # A helper lost with this command is replaced here, after
                # the bookkeeping above (which reads the serial the lost
                # helper last reported) and outside the command lock, so a
                # command queued behind this one (a stop, say) does not wait
                # for it while holding its turn. That command needs a helper
                # too: begin_command() takes the one started here, or starts
                # one itself, whichever comes first (both under the channel's
                # own lock). Messages are counted per helper process, so it
                # does not matter which helper a command ends up with.
                try:
                    command_channel.restart_if_lost()
                except Exception:
                    logger.exception("Restarting the command helper failed")

    def _status_can_judge(
        self,
        command_type: str,
        echo_serial_before_dispatch: int | None,
        linuxcnc_serial: int | None,
    ) -> bool:
        """
        Whether this server's status can say anything about a command LinuxCNC
        just took with linuxcnc_serial. Caller holds both locks.

        LinuxCNC hands out command serials from one counter for all its
        clients, and its task echoes them in the order they were written.
        So on one LinuxCNC the echo serial read before a send is always
        behind the serial that send gets: a command another client sent in
        between gets a serial between the two, and the echo serial only
        moves forward through values the counter had already handed out.
        If the echo serial read before was already at or past the new serial
        (a signed 32-bit difference, so a counter that wrapped compares
        right), the status this server reads is not that of the LinuxCNC
        that took the command. Measured: a server that kept the status of a
        LinuxCNC that had been restarted read echo 9 while a new helper got
        serials 1, 2 and 3 from the new LinuxCNC. Then LinuxCNC is declared
        gone, and False keeps the serial from a targeted WaitComplete and
        acknowledged unset. Also False once LinuxCNC is gone (a stop sent
        then). True when there is nothing to compare.
        """
        if self._linuxcnc_gone_reason is not None:
            return False
        if linuxcnc_serial is None or echo_serial_before_dispatch is None:
            return True
        if _signed_serial_difference(echo_serial_before_dispatch, linuxcnc_serial) < 0:
            return True
        logger.error(
            f"LinuxCNC took {command_type} with serial {linuxcnc_serial}, but the status "
            f"this server reads had already echoed serial {echo_serial_before_dispatch} "
            "before the send. On one LinuxCNC that cannot happen: the status belongs to "
            "another LinuxCNC than the one that took the command"
        )
        self._declare_linuxcnc_gone(
            f"the status had echoed serial {echo_serial_before_dispatch} before a send "
            f"that LinuxCNC gave serial {linuxcnc_serial}"
        )
        return False

    def _begin_outstanding_dispatch(self) -> None:
        """Mark the command about to be sent as outstanding (see __init__)."""
        with self._lock:
            self._dispatch_sequence += 1
            self._outstanding_dispatch = self._dispatch_sequence

    def _finish_outstanding_dispatch(self) -> None:
        """
        Clear the outstanding mark, after the command's dispatch record (if
        any) has been made. Does nothing if there is no mark.
        """
        with self._lock:
            if self._outstanding_dispatch is None:
                return
            self._finished_dispatch_records[self._outstanding_dispatch] = (
                self._latest_dispatch_record
            )
            while len(self._finished_dispatch_records) > FINISHED_DISPATCHES_REMEMBERED:
                self._finished_dispatch_records.popitem(last=False)
            self._outstanding_dispatch = None

    def _nothing_was_written(
        self,
        command_channel,
        linuxcnc_serial_before: int | None,
        linuxcnc_serial_after: int | None,
    ) -> bool:
        """
        Whether it is certain that a failed command wrote nothing to LinuxCNC.

        True only on evidence: the handler never reached the command
        channel (it failed validating the request), nothing was handed to
        the helper, or it is known that LinuxCNC took none of the command's
        messages (_linuxcnc_took_a_message). False means "not known", not
        "something was written". Caller holds the command lock.
        """
        if not self._handler_reached_command_channel:
            return True
        if isinstance(command_channel, HelperCommandChannel):
            if command_channel.helper_was_lost:
                # The helper went away holding a request; what it had done
                # with it by then is not known.
                return False
            if command_channel.requests_handed_over == 0:
                return True
        return self._linuxcnc_took_a_message(
            command_channel, linuxcnc_serial_before, linuxcnc_serial_after
        ) is False

    @staticmethod
    def _linuxcnc_took_a_message(
        command_channel,
        linuxcnc_serial_before: int | None,
        linuxcnc_serial_after: int | None,
    ) -> bool | None:
        """
        Whether LinuxCNC took at least one message of the current command.

        None when that cannot be known (bindings without a serial). Through
        the helper the messages are counted (messages_taken), because the
        serial before and after need not differ: a helper started during
        the command, after a restart of LinuxCNC, can be given the very
        serial the channel had before (LinuxCNC counts from the start
        again). In this process there is one command object, whose serial
        moves exactly when LinuxCNC takes a write, so before and after are
        compared. Caller holds the command lock.
        """
        if isinstance(command_channel, HelperCommandChannel):
            if linuxcnc_serial_after is None:
                return None
            return command_channel.messages_taken > 0
        if linuxcnc_serial_before is None or linuxcnc_serial_after is None:
            return None
        return linuxcnc_serial_after != linuxcnc_serial_before

    def _task_has_echoed(self, linuxcnc_serial: int) -> bool | None:
        """
        Whether LinuxCNC's task has taken the command with this serial.

        One status poll, made right after the send returned. LinuxCNC's
        send returns either when the task has echoed the serial or after
        giving up on it, so an echo serial still behind means the task is
        not answering. Returns None if the status cannot be read; a failure
        here must not turn a dispatched command into an error.
        """
        try:
            with self._lock:
                # In the same lock hold as the read: once LinuxCNC is gone
                # the status says nothing about the command.
                if self._linuxcnc_gone_reason is not None:
                    return None
                self._poll_status()
                if self._linuxcnc_gone_reason is not None:
                    return None
                echo_serial_number = _as_plain_int(self._stat.echo_serial_number)
        except Exception as poll_error:
            logger.warning(
                f"Could not read the status after sending command {linuxcnc_serial}: "
                f"{poll_error}"
            )
            return None
        if echo_serial_number is None:
            return None
        return _signed_serial_difference(echo_serial_number, linuxcnc_serial) >= 0

    def _handle_state_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle state command (estop, on, off)."""
        state = request.state.state
        state_map = {
            linuxcnc_pb2.STATE_ESTOP: linuxcnc.STATE_ESTOP,
            linuxcnc_pb2.STATE_ESTOP_RESET: linuxcnc.STATE_ESTOP_RESET,
            linuxcnc_pb2.STATE_ON: linuxcnc.STATE_ON,
            linuxcnc_pb2.STATE_OFF: linuxcnc.STATE_OFF,
        }
        if state in state_map:
            self._command.state(state_map[state])
            logger.info(f"State command: {state}")
        else:
            raise ValueError(f"Unknown state: {state}")

    def _handle_mode_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle mode command (manual, auto, mdi)."""
        mode = request.mode.mode
        mode_map = {
            linuxcnc_pb2.MODE_MANUAL: linuxcnc.MODE_MANUAL,
            linuxcnc_pb2.MODE_AUTO: linuxcnc.MODE_AUTO,
            linuxcnc_pb2.MODE_MDI: linuxcnc.MODE_MDI,
        }
        if mode in mode_map:
            self._command.mode(mode_map[mode])
            logger.info(f"Mode command: {mode}")
        else:
            raise ValueError(f"Unknown mode: {mode}")

    def _handle_mdi_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle MDI command (execute G-code string)."""
        command = request.mdi.command
        logger.debug(f"MDI command received: {command!r}")
        if not command or not command.strip():
            raise ValueError("MDI command must not be empty")
        if "\x00" in command:
            raise ValueError("MDI command must not contain null bytes")
        if len(command) > MAX_MDI_COMMAND_LENGTH:
            raise ValueError(
                f"MDI command too long ({len(command)} chars, max {MAX_MDI_COMMAND_LENGTH})"
            )
        self._command.mdi(command)
        logger.info(f"MDI command: {command}")

    def _handle_jog_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle jog command (stop, continuous, increment)."""
        jog = request.jog
        # Only the numbers the requested jog type forwards are checked, so a
        # stop is never refused over a field it does not use. Velocity keeps
        # its sign: that is the jog direction.
        if jog.type in (linuxcnc_pb2.JOG_CONTINUOUS, linuxcnc_pb2.JOG_INCREMENT):
            _require_finite("jog velocity", jog.velocity)
        if jog.type == linuxcnc_pb2.JOG_INCREMENT:
            _require_finite("jog increment", jog.increment)
        self._validate_joint_index(jog.index, jog.is_joint)
        if jog.type == linuxcnc_pb2.JOG_STOP:
            self._command.jog(linuxcnc.JOG_STOP, jog.is_joint, jog.index)
        elif jog.type == linuxcnc_pb2.JOG_CONTINUOUS:
            self._command.jog(linuxcnc.JOG_CONTINUOUS, jog.is_joint, jog.index, jog.velocity)
        elif jog.type == linuxcnc_pb2.JOG_INCREMENT:
            self._command.jog(linuxcnc.JOG_INCREMENT, jog.is_joint, jog.index, jog.velocity, jog.increment)
        else:
            raise ValueError(f"Unknown jog type: {jog.type}")
        logger.info(f"Jog command: type={jog.type}, is_joint={jog.is_joint}, index={jog.index}")

    def _handle_home_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle home command (-1 for all joints)."""
        joint = request.home.joint
        if joint != -1:
            self._validate_joint_index(joint, is_joint=True)
        else:
            self._refuse_while_status_unreadable()
        self._command.home(joint)
        logger.info(f"Home command: joint={joint}")

    def _handle_unhome_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle unhome command."""
        joint = request.unhome.joint
        if joint != -1:
            self._validate_joint_index(joint, is_joint=True)
        else:
            self._refuse_while_status_unreadable()
        self._command.unhome(joint)
        logger.info(f"Unhome command: joint={joint}")

    def _handle_spindle_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle spindle command (forward, reverse, off, increase, decrease, constant)."""
        sp = request.spindle
        turns_spindle_on = sp.command in (
            linuxcnc_pb2.SPINDLE_CMD_FORWARD, linuxcnc_pb2.SPINDLE_CMD_REVERSE
        )
        if turns_spindle_on:
            # LinuxCNC multiplies the speed by the direction, so a negative
            # speed would turn the spindle the opposite way to the one asked
            # for. Speed is not checked for the other operations, which do
            # not use it: a stop is never refused over it.
            _require_finite_and_not_negative("spindle speed", sp.speed)
        self._validate_spindle_index(sp.spindle)
        if turns_spindle_on:
            direction = (
                linuxcnc.SPINDLE_FORWARD
                if sp.command == linuxcnc_pb2.SPINDLE_CMD_FORWARD
                else linuxcnc.SPINDLE_REVERSE
            )
            # linuxcnc.command.spindle(direction, speed, spindle[, wait]).
            # The wait flag is passed only when set: leaving it out means
            # "don't wait", and LinuxCNC 2.8 takes no fourth argument.
            if sp.wait_for_at_speed:
                self._command.spindle(direction, sp.speed, sp.spindle, True)
            else:
                self._command.spindle(direction, sp.speed, sp.spindle)
        elif sp.command == linuxcnc_pb2.SPINDLE_CMD_OFF:
            # For every operation without a speed, the spindle number is the
            # second argument; anything after it is ignored.
            self._command.spindle(linuxcnc.SPINDLE_OFF, sp.spindle)
        elif sp.command == linuxcnc_pb2.SPINDLE_CMD_INCREASE:
            self._command.spindle(linuxcnc.SPINDLE_INCREASE, sp.spindle)
        elif sp.command == linuxcnc_pb2.SPINDLE_CMD_DECREASE:
            self._command.spindle(linuxcnc.SPINDLE_DECREASE, sp.spindle)
        elif sp.command == linuxcnc_pb2.SPINDLE_CMD_CONSTANT:
            self._command.spindle(linuxcnc.SPINDLE_CONSTANT, sp.spindle)
        else:
            raise ValueError(f"Unknown spindle command: {sp.command}")
        logger.info(f"Spindle command: cmd={sp.command}, speed={sp.speed}, spindle={sp.spindle}")

    def _handle_spindle_override_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle spindle override command."""
        so = request.spindle_override
        _require_finite_and_not_negative("spindle override scale", so.scale)
        self._validate_spindle_index(so.spindle)
        self._command.spindleoverride(so.scale, so.spindle)
        logger.info(f"Spindle override: scale={so.scale}, spindle={so.spindle}")

    def _handle_brake_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle brake command (engage/release)."""
        brake = request.brake
        self._validate_spindle_index(brake.spindle)
        if brake.state == linuxcnc_pb2.BRAKE_ENGAGE:
            self._command.brake(linuxcnc.BRAKE_ENGAGE, brake.spindle)
        elif brake.state == linuxcnc_pb2.BRAKE_RELEASE:
            self._command.brake(linuxcnc.BRAKE_RELEASE, brake.spindle)
        else:
            # An unrecognised value must not release the brake.
            raise ValueError(f"Unknown brake state: {brake.state}")
        logger.info(f"Brake command: state={brake.state}, spindle={brake.spindle}")

    def _handle_feedrate_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle feedrate override command."""
        scale = request.feedrate.scale
        _require_finite_and_not_negative("feedrate scale", scale)
        self._command.feedrate(scale)
        logger.info(f"Feedrate command: scale={scale}")

    def _handle_rapidrate_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle rapid rate override command."""
        scale = request.rapidrate.scale
        _require_finite_and_not_negative("rapidrate scale", scale)
        self._command.rapidrate(scale)
        logger.info(f"Rapidrate command: scale={scale}")

    def _handle_maxvel_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle max velocity command."""
        velocity = request.maxvel.velocity
        _require_finite_and_not_negative("maximum velocity", velocity)
        self._command.maxvel(velocity)
        logger.info(f"Maxvel command: velocity={velocity}")

    def _handle_coolant_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle coolant command (mist and flood)."""
        c = request.coolant
        if c.mist:
            self._command.mist(linuxcnc.MIST_ON)
        else:
            self._command.mist(linuxcnc.MIST_OFF)
        if c.flood:
            self._command.flood(linuxcnc.FLOOD_ON)
        else:
            self._command.flood(linuxcnc.FLOOD_OFF)
        logger.info(f"Coolant command: mist={c.mist}, flood={c.flood}")

    def _handle_tool_offset_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle tool offset command."""
        to = request.tool_offset
        for field_name, offset_value in (
            ("tool z_offset", to.z_offset),
            ("tool x_offset", to.x_offset),
            ("tool diameter", to.diameter),
            ("tool front_angle", to.front_angle),
            ("tool back_angle", to.back_angle),
        ):
            _require_finite(field_name, offset_value)
        self._command.tool_offset(
            to.tool_number, to.z_offset, to.x_offset,
            to.diameter, to.front_angle, to.back_angle, to.orientation
        )
        logger.info(f"Tool offset command: tool={to.tool_number}")

    def _handle_program_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle program command (open, run, pause, resume, step, abort)."""
        p = request.program
        cmd_type = p.WhichOneof("command")
        if cmd_type == "open":
            resolved = self._validate_nc_path(p.open)
            self._command.program_open(str(resolved))
        elif cmd_type == "run_from_line":
            self._command.auto(linuxcnc.AUTO_RUN, p.run_from_line)
        elif cmd_type == "pause" and p.pause:
            self._command.auto(linuxcnc.AUTO_PAUSE)
        elif cmd_type == "resume" and p.resume:
            self._command.auto(linuxcnc.AUTO_RESUME)
        elif cmd_type == "step" and p.step:
            self._command.auto(linuxcnc.AUTO_STEP)
        elif cmd_type == "abort" and p.abort:
            self._command.abort()
        else:
            raise ValueError(f"Unknown program command: {cmd_type}")
        logger.info(f"Program command: type={cmd_type}")

    def _handle_digital_output_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle digital output command."""
        do = request.digital_output
        self._command.set_digital_output(do.index, do.value)
        logger.info(f"Digital output command: index={do.index}, value={do.value}")

    def _handle_analog_output_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle analog output command."""
        ao = request.analog_output
        _require_finite("analog output value", ao.value)
        self._command.set_analog_output(ao.index, ao.value)
        logger.info(f"Analog output command: index={ao.index}, value={ao.value}")

    def _handle_set_limit_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle set limit command."""
        sl = request.set_limit
        # Everything is checked before the first of the two messages goes
        # out. An infinite limit would switch the soft limit off.
        _require_finite("min_limit", sl.min_limit)
        _require_finite("max_limit", sl.max_limit)
        if sl.min_limit >= sl.max_limit:
            raise ValueError(
                f"min_limit ({sl.min_limit}) must be less than max_limit ({sl.max_limit})"
            )
        # Also before the first message: a joint that does not exist. -1
        # means "all joints" only to home and unhome.
        self._validate_joint_index(sl.joint, is_joint=True)
        self._command.set_min_limit(sl.joint, sl.min_limit)
        self._command.set_max_limit(sl.joint, sl.max_limit)
        logger.info(f"Set limit command: joint={sl.joint}, min={sl.min_limit}, max={sl.max_limit}")

    def _handle_override_config_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle override configuration command."""
        oc = request.override_config
        # Checked before the first of the four messages, so a bad spindle
        # number changes none of the settings.
        self._validate_spindle_index(oc.spindle)
        self._command.set_feed_override(oc.feed_override_enable)
        self._command.set_spindle_override(oc.spindle_override_enable, oc.spindle)
        self._command.set_feed_hold(oc.feed_hold_enable)
        self._command.set_adaptive_feed(oc.adaptive_feed_enable)
        logger.info(f"Override config command: feed_enable={oc.feed_override_enable}, spindle_enable={oc.spindle_override_enable}")

    def _handle_program_options_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle program options command (optional stop, block delete)."""
        po = request.program_options
        self._command.set_optional_stop(po.optional_stop)
        self._command.set_block_delete(po.block_delete)
        logger.info(f"Program options command: optional_stop={po.optional_stop}, block_delete={po.block_delete}")

    def _handle_teleop_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle teleop command."""
        enable = request.teleop.enable
        self._command.teleop_enable(enable)
        logger.info(f"Teleop command: enable={enable}")

    def _handle_traj_mode_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle trajectory mode command (free, coord, teleop)."""
        mode = request.traj_mode.mode
        mode_map = {
            linuxcnc_pb2.TRAJ_MODE_FREE: linuxcnc.TRAJ_MODE_FREE,
            linuxcnc_pb2.TRAJ_MODE_COORD: linuxcnc.TRAJ_MODE_COORD,
            linuxcnc_pb2.TRAJ_MODE_TELEOP: linuxcnc.TRAJ_MODE_TELEOP,
        }
        if mode in mode_map:
            self._command.traj_mode(mode_map[mode])
            logger.info(f"Traj mode command: mode={mode}")
        else:
            raise ValueError(f"Unknown traj mode: {mode}")

    def _handle_override_limits_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle override limits command (for recovery from limit switches)."""
        self._command.override_limits()
        logger.info("Override limits command")

    def _handle_reset_interpreter_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle reset interpreter command."""
        self._command.reset_interpreter()
        logger.info("Reset interpreter command")

    def _handle_load_tool_table_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle load tool table command (reloads from INI file)."""
        self._command.load_tool_table()
        logger.info("Load tool table command")

    def _handle_task_plan_sync_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle task plan sync command."""
        self._command.task_plan_synch()
        logger.info("Task plan sync command")

    def _handle_debug_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle debug command."""
        level = request.debug.level
        self._command.debug(level)
        logger.info(f"Debug command: level={level}")

    def _handle_operator_message_cmd(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """Handle operator message command (error, text, display)."""
        om = request.operator_message
        if om.type == linuxcnc_pb2.OperatorMessageCommand.ERROR:
            self._command.error_msg(om.message)
        elif om.type == linuxcnc_pb2.OperatorMessageCommand.TEXT:
            self._command.text_msg(om.message)
        elif om.type == linuxcnc_pb2.OperatorMessageCommand.DISPLAY:
            self._command.display_msg(om.message)
        else:
            raise ValueError(f"Unknown operator message type: {om.type}")
        logger.info(f"Operator message command: type={om.type}, msg={om.message}")

    # =========================================================================
    # WaitComplete RPC
    # =========================================================================

    def WaitComplete(
        self,
        request: linuxcnc_pb2.WaitCompleteRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.CommandResponse:
        """
        Wait for command completion.

        Polls LinuxCNC status until the most recent command this server
        dispatched has finished, or the timeout expires. The lock is held
        only for each individual poll and released while sleeping, so other
        RPCs (an estop in particular) are never blocked behind a wait.

        request.serial is ignored, as it always has been: the wait is on the
        latest command dispatched when the call arrives, and the serial is
        only echoed back in the response. A command whose messages are being
        sent when the call arrives counts as that latest command: the wait
        goes on until its send is over and then applies the rules below to
        its record (RCS_EXEC at the timeout if the send outlasts it). If
        there is no command (nothing sent since connecting), it returns
        RCS_DONE at once. A command sent during the wait is not followed:
        once LinuxCNC has moved past the awaited one, the answer is
        RCS_DONE.

        If request.linuxcnc_serial is set (the value SendCommand returned),
        the wait applies the same serial rule to that serial instead. The
        serial must be one this server issued on its current connection to
        LinuxCNC; any other gets RCS_ERROR, and so does a reconnect during
        such a wait, because serials from before a restart of LinuxCNC mean
        nothing afterwards.

        Either way the rule is LinuxCNC's own (see _completion_state): once
        the echo serial is past the awaited one the answer is RCS_DONE,
        whatever became of the awaited command. The wait is exact only while
        nothing else is sent to LinuxCNC, by this server or any other client.
        A reconnect between the last poll and the response is not noticed.

        Returns RCS_DONE or RCS_ERROR ("Command failed") on completion, and
        RCS_EXEC with an empty error_message on timeout.

        request.timeout of 0, a negative number or NaN means the default. An
        infinite timeout waits until the command finishes, the client goes
        away or the server shuts down.
        """
        # NaN fails the comparison, so it gets the default like 0 does.
        timeout = request.timeout if request.timeout > 0 else DEFAULT_WAIT_COMPLETE_TIMEOUT
        deadline = time.monotonic() + timeout
        # Every lock acquisition below gives up at the deadline or when the
        # client has gone, so a wait cannot overrun its timeout, or outlive
        # its client, behind another RPC that holds the lock. Either way
        # the answer is the one for a timeout.
        timed_out_response = linuxcnc_pb2.CommandResponse(
            serial=request.serial,
            status=linuxcnc_pb2.RCS_EXEC,
            error_message="",
        )

        # Same check as _abort_if_disconnected, with the deadline.
        if not self._acquire_lock_until(deadline, context):
            return timed_out_response
        try:
            connected = self._connected
            linuxcnc_is_gone = self._linuxcnc_gone_reason is not None
        finally:
            self._lock.release()
        if linuxcnc_is_gone:
            self._abort_linuxcnc_gone(context)
            return
        if not connected:
            self._abort_not_connected(context)
            return
        logger.debug(f"WaitComplete called - serial={request.serial}, timeout={timeout}")

        try:
            waits_on_requested_serial = request.HasField("linuxcnc_serial")
            if not self._acquire_lock_until(deadline, context):
                return timed_out_response
            try:
                if (
                    waits_on_requested_serial
                    and request.linuxcnc_serial not in self._issued_linuxcnc_serials
                ):
                    # Not a serial SendCommand returned since this server
                    # connected: made up, very old, or from before a
                    # reconnect. Comparing it with the echo serial could
                    # report on some other command.
                    return linuxcnc_pb2.CommandResponse(
                        serial=request.serial,
                        status=linuxcnc_pb2.RCS_ERROR,
                        error_message=(
                            f"linuxcnc_serial {request.linuxcnc_serial} was not issued by "
                            "this server on its current connection to LinuxCNC; the "
                            "outcome of that command is unknown"
                        ),
                    )
                # A command whose messages are being sent now is the latest
                # one, although it has no record yet. The wait is on it: it
                # goes on until its record exists (rule 0).
                awaited_outstanding_dispatch = None
                if waits_on_requested_serial:
                    dispatch_record = DispatchRecord(
                        linuxcnc_serial=request.linuxcnc_serial,
                        echo_serial_before_dispatch=None,
                    )
                else:
                    dispatch_record = self._latest_dispatch_record
                    awaited_outstanding_dispatch = self._outstanding_dispatch
                resolved_connection_generation = self._connection_generation
            finally:
                self._lock.release()

            result = None
            while True:
                status_was_read = False
                if not self._acquire_lock_until(deadline, context):
                    break
                try:
                    if self._linuxcnc_gone_reason is not None:
                        # Found during the wait. The status says nothing
                        # about any command any more (an echo serial that
                        # belongs to another LinuxCNC can be past the
                        # awaited serial), so no answer is made from it.
                        return linuxcnc_pb2.CommandResponse(
                            serial=request.serial,
                            status=linuxcnc_pb2.RCS_ERROR,
                            error_message=(
                                f"{LINUXCNC_GONE_MESSAGE}; the outcome of the awaited "
                                "command is unknown"
                            ),
                        )
                    if self._connection_generation != resolved_connection_generation:
                        if waits_on_requested_serial:
                            # The caller named a serial from the old
                            # connection. LinuxCNC may have restarted and
                            # begun counting again, so comparing it with the
                            # new echo serial could report on the wrong
                            # command. Say so instead of guessing.
                            return linuxcnc_pb2.CommandResponse(
                                serial=request.serial,
                                status=linuxcnc_pb2.RCS_ERROR,
                                error_message=(
                                    "Reconnected to LinuxCNC during the wait; the outcome "
                                    f"of command {request.linuxcnc_serial} is unknown"
                                ),
                            )
                        # Reconnected while we were waiting: the record we
                        # took belongs to the old command channel. Wait on
                        # the latest command sent since, if any.
                        dispatch_record = self._latest_dispatch_record
                        awaited_outstanding_dispatch = self._outstanding_dispatch
                        resolved_connection_generation = self._connection_generation
                    command_still_being_sent = False
                    if awaited_outstanding_dispatch is not None:
                        if self._outstanding_dispatch == awaited_outstanding_dispatch:
                            command_still_being_sent = True
                        else:
                            # Its send is over. Its record is the one made
                            # when it finished (unchanged from before it if
                            # nothing was dispatched or its helper was lost).
                            if awaited_outstanding_dispatch in self._finished_dispatch_records:
                                dispatch_record = self._finished_dispatch_records[
                                    awaited_outstanding_dispatch
                                ]
                            else:
                                # No longer kept (a very late look): the
                                # latest record, as an untargeted wait uses.
                                dispatch_record = self._latest_dispatch_record
                            awaited_outstanding_dispatch = None
                    if not command_still_being_sent:
                        try:
                            self._poll_status()
                        except StatusUnreadable:
                            # LinuxCNC's task holds the status buffer and is
                            # not running. No answer is made from a status
                            # that cannot be read; the wait goes on with the
                            # same command, and ends at its timeout (RCS_EXEC)
                            # if the status stays unreadable that long.
                            pass
                        else:
                            echo_serial_number = self._stat.echo_serial_number
                            task_rcs_state = self._stat.state
                            status_was_read = True
                finally:
                    self._lock.release()

                if status_was_read:
                    result = self._completion_state(
                        dispatch_record, echo_serial_number, task_rcs_state
                    )
                    if result is not None:
                        break

                seconds_remaining = deadline - time.monotonic()
                if (
                    seconds_remaining <= 0
                    or not context.is_active()
                    or self._stop_requested.is_set()
                ):
                    break
                time.sleep(min(WAIT_COMPLETE_POLL_INTERVAL, seconds_remaining))

            if result == linuxcnc.RCS_DONE:
                status = linuxcnc_pb2.RCS_DONE
                error_message = ""
            elif result == linuxcnc.RCS_ERROR:
                status = linuxcnc_pb2.RCS_ERROR
                error_message = "Command failed"
            else:  # timed out (or client went away) - still executing
                status = linuxcnc_pb2.RCS_EXEC
                error_message = ""

            return linuxcnc_pb2.CommandResponse(
                serial=request.serial,
                status=status,
                error_message=error_message
            )
        except linuxcnc.error as e:
            logger.error(f"LinuxCNC error in WaitComplete: {e}")
            return linuxcnc_pb2.CommandResponse(
                serial=request.serial,
                status=linuxcnc_pb2.RCS_ERROR,
                error_message=str(e)
            )
        except Exception as e:
            # Nothing in the try block aborts, so this cannot catch an abort.
            return linuxcnc_pb2.CommandResponse(
                serial=request.serial,
                status=linuxcnc_pb2.RCS_ERROR,
                error_message=self._unexpected_failure_details("WaitComplete", e)
            )

    # =========================================================================
    # StreamStatus RPC
    # =========================================================================

    def StreamStatus(
        self,
        request: linuxcnc_pb2.StreamStatusRequest,
        context: grpc.ServicerContext
    ) -> Iterator[linuxcnc_pb2.LinuxCNCStatus]:
        """
        Stream status updates.

        Polls LinuxCNC at the requested interval and streams status updates.
        Attempts to reconnect if the connection is lost.

        request.interval_ms of 0 or less means the default (100 ms). An
        interval above MAX_STREAM_STATUS_INTERVAL_MS (60 s) is shortened to
        that maximum rather than refused. The wait between updates ends at
        once when the client cancels or disconnects and when the server
        shuts down.
        """
        interval_ms = (
            request.interval_ms if request.interval_ms > 0
            else DEFAULT_STREAM_STATUS_INTERVAL_MS
        )
        interval_ms = min(interval_ms, MAX_STREAM_STATUS_INTERVAL_MS)
        interval_sec = interval_ms / 1000.0
        if self._abort_if_disconnected(context):
            return

        # Set when the RPC ends for any reason (client cancelled or went
        # away, server stopping it) and by close(), so the wait between
        # updates never holds a worker thread for a client that has gone.
        stream_wake_event = threading.Event()
        if not context.add_callback(stream_wake_event.set):
            return  # the RPC is already over; the callback would never run
        with self._stream_wake_events_lock:
            self._stream_wake_events.add(stream_wake_event)
        logger.info(f"StreamStatus started - interval={interval_ms}ms")
        unexpected_failure_details = None
        linuxcnc_found_gone = False

        try:
            # Checked after registering: close() sets the flag first and the
            # registered events second, so one of the two is seen here.
            if self._stop_requested.is_set():
                return
            while context.is_active():
                if self._abort_if_disconnected(context):
                    return
                connection_polled = None
                status = None
                try:
                    with self._lock:
                        # In the lock hold of the poll (see GetStatus).
                        if self._linuxcnc_gone_reason is not None:
                            linuxcnc_found_gone = True
                            break
                        connection_polled = self._connection_snapshot()
                        status = self._poll_and_map_status()
                except StatusUnreadable:
                    # No update this time: a status that cannot be read is
                    # neither sent as it was last read nor as zeros. The
                    # stream stays open and sends again once the status
                    # can be read.
                    status = None
                except linuxcnc.error as e:
                    logger.error(f"LinuxCNC error in StreamStatus: {e}")
                    if not self._reconnect(connection_polled):
                        context.abort(grpc.StatusCode.UNAVAILABLE, f"LinuxCNC unavailable: {e}")
                        return
                except OSError:
                    raise  # reported by the outer handler, as before
                except Exception as e:
                    unexpected_failure_details = self._unexpected_failure_details(
                        "StreamStatus", e
                    )
                    break
                if status is not None and self._linuxcnc_gone_reason is not None:
                    # Not published if LinuxCNC was found gone after the read.
                    linuxcnc_found_gone = True
                    break
                if status is not None:
                    yield status
                if stream_wake_event.wait(interval_sec):
                    # Woken: the call ended, the server is stopping, or
                    # LinuxCNC was found gone (_declare_linuxcnc_gone wakes
                    # every stream).
                    if self._linuxcnc_gone_reason is not None:
                        linuxcnc_found_gone = True
                        break
                    return
        except grpc.RpcError:
            pass  # Client disconnected; normal shutdown
        except OSError as e:
            logger.error(f"StreamStatus error: {e}")
            context.abort(grpc.StatusCode.INTERNAL, f"Stream failed: {e}")
        finally:
            with self._stream_wake_events_lock:
                self._stream_wake_events.discard(stream_wake_event)
            logger.info("StreamStatus ended")

        if linuxcnc_found_gone:
            self._abort_linuxcnc_gone(context)
            return

        # Outside the try: abort raises, and nothing may catch that and
        # replace the status with another one.
        if unexpected_failure_details is not None:
            context.abort(grpc.StatusCode.INTERNAL, unexpected_failure_details)

    # =========================================================================
    # UploadFile RPC
    # =========================================================================

    def UploadFile(
        self,
        request: linuxcnc_pb2.UploadFileRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.UploadFileResponse:
        """Upload a G-code file to the nc_files directory."""
        logger.debug(f"UploadFile called: filename={request.filename!r}")
        try:
            if not request.content:
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT, "File content must not be empty"
                )
                return
            if len(request.content) > MAX_UPLOAD_SIZE:
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"File content too large ({len(request.content)} characters, max {MAX_UPLOAD_SIZE})"
                )
                return

            resolved = self._validate_nc_path(request.filename)
            existing_file_stat = self._stat_if_exists(resolved)
            overwritten = existing_file_stat is not None

            if overwritten and request.fail_if_exists:
                context.abort(
                    grpc.StatusCode.ALREADY_EXISTS,
                    f"File already exists: {request.filename}"
                )
                return
            if resolved == self._resolved_nc_files_dir() or (
                overwritten and stat_module.S_ISDIR(existing_file_stat.st_mode)
            ):
                # Refused before anything is written: the temporary file
                # goes next to the destination, and next to the NC files
                # directory itself is outside it.
                raise IsADirectoryError(errno.EISDIR, "Is a directory", str(resolved))
            if overwritten and not os.access(resolved, os.W_OK):
                # A rename only needs a writable directory. Writing in
                # place needed a writable file, and a program made
                # read-only must stay refused.
                raise PermissionError(errno.EACCES, "Permission denied", str(resolved))

            resolved.parent.mkdir(parents=True, exist_ok=True)
            # The content never appears under the destination name until it
            # is complete, and a failure only ever removes the temporary
            # file, so it cannot remove a file another request put there.
            # A replaced file keeps its permission bits.
            temporary_path = self._write_upload_temporary_file(
                resolved.parent,
                request.content,
                stat_module.S_IMODE(existing_file_stat.st_mode) if overwritten else None,
            )
            try:
                if request.fail_if_exists:
                    # A hard link fails if the destination exists, whatever
                    # is there (a dangling link included): of two uploads of
                    # one new name only one gets it.
                    try:
                        os.link(temporary_path, resolved)
                    except FileExistsError:
                        context.abort(
                            grpc.StatusCode.ALREADY_EXISTS,
                            f"File already exists: {request.filename}"
                        )
                        return
                    except OSError as link_error:
                        # No hard links here (some network and FAT mounts).
                        # There is no other way to create a complete file
                        # only if the name is free, so nothing is written.
                        raise OSError(
                            link_error.errno,
                            "fail_if_exists needs a file system with hard links "
                            f"({link_error.strerror}); upload without fail_if_exists",
                            str(resolved),
                        ) from link_error
                else:
                    # A rename replaces the destination in one step and does
                    # not follow a link put there after validation.
                    os.replace(temporary_path, resolved)
            finally:
                # After a rename the temporary name is already gone.
                self._remove_upload_temporary_file(temporary_path)
            logger.info(f"UploadFile: wrote {len(request.content)} characters to {resolved}")

            return linuxcnc_pb2.UploadFileResponse(
                path=str(resolved),
                overwritten=overwritten
            )
        except ValueError as e:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        except OSError as e:
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to write file: {e}")

    # =========================================================================
    # ListFiles RPC
    # =========================================================================

    def ListFiles(
        self,
        request: linuxcnc_pb2.ListFilesRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.ListFilesResponse:
        """List files in the nc_files directory."""
        logger.debug(f"ListFiles called: subdirectory={request.subdirectory!r}")
        try:
            allowed_dir = self._resolved_nc_files_dir()

            if request.subdirectory:
                target_dir = self._validate_nc_path(request.subdirectory)
            else:
                target_dir = allowed_dir

            if not target_dir.is_dir():
                context.abort(
                    grpc.StatusCode.NOT_FOUND,
                    f"Directory not found: {request.subdirectory}"
                )
                return

            files = []
            for entry in sorted(target_dir.iterdir()):
                # An upload in progress, or one a crash left unfinished.
                if self._is_upload_temporary_name(entry.name):
                    continue
                stat = entry.stat()
                files.append(linuxcnc_pb2.FileInfo(
                    name=entry.name,
                    path=str(entry.relative_to(allowed_dir)),
                    size_bytes=stat.st_size,
                    modified_timestamp=int(stat.st_mtime * 1e9),
                    is_directory=entry.is_dir()
                ))

            return linuxcnc_pb2.ListFilesResponse(
                files=files,
                directory=str(target_dir)
            )
        except ValueError as e:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        except OSError as e:
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to list files: {e}")

    # =========================================================================
    # DeleteFile RPC
    # =========================================================================

    def DeleteFile(
        self,
        request: linuxcnc_pb2.DeleteFileRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.DeleteFileResponse:
        """Delete a file from the nc_files directory."""
        logger.debug(f"DeleteFile called: filename={request.filename!r}")
        try:
            resolved = self._validate_nc_path(request.filename)

            if not resolved.exists():
                context.abort(
                    grpc.StatusCode.NOT_FOUND,
                    f"File not found: {request.filename}"
                )
                return
            if resolved.is_dir():
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "Cannot delete directories"
                )
                return

            resolved.unlink()
            logger.info(f"DeleteFile: removed {resolved}")

            return linuxcnc_pb2.DeleteFileResponse(path=str(resolved))
        except ValueError as e:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        except OSError as e:
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to delete file: {e}")

    # =========================================================================
    # ReadFile RPC
    # =========================================================================

    def ReadFile(
        self,
        request: linuxcnc_pb2.ReadFileRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.ReadFileResponse:
        """
        Read a file, or one chunk of it, from the nc_files directory.

        A response carries at most MAX_READ_CHUNK_BYTES. Larger files are read
        with repeated calls, advancing request.offset.
        """
        logger.debug(
            f"ReadFile called: filename={request.filename!r}, "
            f"offset={request.offset}, max_bytes={request.max_bytes}"
        )
        try:
            if request.offset < 0:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, "offset must not be negative")
                return
            if request.max_bytes < 0:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, "max_bytes must not be negative")
                return

            resolved = self._validate_nc_path(request.filename)

            if not resolved.exists():
                context.abort(
                    grpc.StatusCode.NOT_FOUND,
                    f"File not found: {request.filename}"
                )
                return
            if not resolved.is_file():
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "Only regular files can be read"
                )
                return

            chunk_size = request.max_bytes or MAX_READ_CHUNK_BYTES
            chunk_size = min(chunk_size, MAX_READ_CHUNK_BYTES)

            # The resolved path contains no symlinks. O_NOFOLLOW makes the
            # open fail if the file itself was swapped for one after the
            # check above, so the read cannot be redirected outside the
            # directory that way. O_NONBLOCK keeps the open from hanging if
            # it was swapped for a FIFO; the regular-file check below then
            # rejects it.
            file_descriptor = os.open(
                resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            )
            try:
                nc_file = os.fdopen(file_descriptor, "rb")
            except BaseException:
                # fdopen did not take the descriptor over, so close it here.
                os.close(file_descriptor)
                raise
            with nc_file:
                stat_before_read = os.fstat(nc_file.fileno())
                if not stat_module.S_ISREG(stat_before_read.st_mode):
                    context.abort(
                        grpc.StatusCode.INVALID_ARGUMENT,
                        "Only regular files can be read"
                    )
                    return
                nc_file.seek(request.offset)
                content = nc_file.read(chunk_size)
                # Size and mtime are taken from the open file, after the
                # read: they describe the file the content came from, and a
                # file truncated just before the read reports its new size,
                # so end_of_file is right for the bytes actually returned.
                file_stat = os.fstat(nc_file.fileno())
                # A file rewritten during the read would pair bytes from
                # one version with the size and mtime of another.
                if (
                    file_stat.st_size != stat_before_read.st_size
                    or file_stat.st_mtime_ns != stat_before_read.st_mtime_ns
                ):
                    context.abort(
                        grpc.StatusCode.ABORTED,
                        f"File changed while it was being read: {request.filename}; "
                        "start reading it again from offset 0"
                    )
                    return

            return linuxcnc_pb2.ReadFileResponse(
                path=str(resolved),
                content=content,
                offset=request.offset,
                total_size_bytes=file_stat.st_size,
                end_of_file=request.offset + len(content) >= file_stat.st_size,
                modified_timestamp=file_stat.st_mtime_ns,
            )
        except ValueError as e:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        except OSError as e:
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to read file: {e}")

    # =========================================================================
    # ResolveFile RPC
    # =========================================================================

    @staticmethod
    def _name_follows_symlink(allowed_dir: Path, filename: str) -> bool:
        """
        Whether resolving filename under allowed_dir goes through a symlink.

        Walks the name one component at a time, the way the kernel resolves
        it. Comparing the resolved path with the lexically normalised one is
        not enough: "link/../part.ngc" follows the link and can still end up
        at the path the lexical form names.
        """
        current_path = allowed_dir
        for path_component in Path(filename).parts:
            candidate_path = current_path / path_component
            if candidate_path.is_symlink():
                return True
            current_path = Path(os.path.realpath(candidate_path))
        return False

    def ResolveFile(
        self,
        request: linuxcnc_pb2.ResolveFileRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.ResolveFileResponse:
        """
        Resolve a name in the nc_files directory and compare it with the
        program LinuxCNC has loaded.

        Lets a client decide whether replacing or deleting the name would
        touch the loaded program, without resolving symlinks remotely.
        """
        logger.debug(f"ResolveFile called: filename={request.filename!r}")
        try:
            # The directory first: if it cannot be resolved, that is the
            # server's problem (INTERNAL), not a bad file name.
            allowed_dir = self._resolved_nc_files_dir()
            resolved = self._validate_nc_path(request.filename)
            follows_symlink = self._name_follows_symlink(allowed_dir, request.filename)

            if self._abort_if_disconnected(context):
                return
            try:
                with self._lock:
                    # In the lock hold of the poll (see GetStatus).
                    linuxcnc_found_gone = self._linuxcnc_gone_reason is not None
                    if not linuxcnc_found_gone:
                        self._poll_status()
                        loaded_program_as_reported = self._stat.file
                        interpreter_state = LinuxCNCMapper(
                            self._stat, version=self._version
                        )._map_interp_state(self._stat.interp_state)
            except StatusUnreadable:
                # Only the poll is inside this try block; the outer one
                # catches only ValueError and OSError, so the abort passes.
                self._abort_status_unreadable(context)
                return
            except linuxcnc.error as e:
                logger.error(f"LinuxCNC error in ResolveFile: {e}")
                context.abort(grpc.StatusCode.UNAVAILABLE, f"LinuxCNC unavailable: {e}")
                return
            except OSError:
                raise  # reported by the outer handler, as before
            except Exception as e:
                # Only the poll is inside this try block, so this cannot
                # catch an abort. The clauses of the outer one do not either.
                context.abort(
                    grpc.StatusCode.INTERNAL, self._unexpected_failure_details("ResolveFile", e)
                )
                return
            if linuxcnc_found_gone:
                # The outer try catches only ValueError and OSError, so the
                # abort passes through it.
                self._abort_linuxcnc_gone(context)
                return

            loaded_program = ""
            is_loaded_program = False
            loaded_program_path = None
            if loaded_program_as_reported:
                try:
                    loaded_program_path = Path(loaded_program_as_reported).resolve()
                except RuntimeError:
                    # Older Pythons report a symlink loop from resolve() this
                    # way. A path that cannot be resolved is not this file;
                    # it is returned as LinuxCNC reported it.
                    loaded_program = loaded_program_as_reported
            # One stat answers exists, is_directory and the identity check
            # below, so the three agree even if the file changes meanwhile.
            resolved_file_stat = self._stat_if_exists(resolved)
            if loaded_program_path is not None:
                loaded_program = str(loaded_program_path)
                is_loaded_program = loaded_program_path == resolved
                if not is_loaded_program and resolved_file_stat is not None:
                    # A hard link is the same file under another name. A
                    # loaded program that is gone by now is not this file.
                    loaded_program_stat = self._stat_if_exists(loaded_program_path)
                    is_loaded_program = (
                        loaded_program_stat is not None
                        and os.path.samestat(resolved_file_stat, loaded_program_stat)
                    )

            return linuxcnc_pb2.ResolveFileResponse(
                path=str(resolved),
                exists=resolved_file_stat is not None,
                is_directory=(
                    resolved_file_stat is not None
                    and stat_module.S_ISDIR(resolved_file_stat.st_mode)
                ),
                is_symlink=follows_symlink,
                is_loaded_program=is_loaded_program,
                loaded_program=loaded_program,
                interp_state=interpreter_state,
            )
        except ValueError as e:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        except OSError as e:
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to resolve file: {e}")

    # =========================================================================
    # GetMachineConfig RPC
    # =========================================================================

    def GetMachineConfig(
        self,
        request: linuxcnc_pb2.GetMachineConfigRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.MachineConfig:
        """
        Get the machine's configuration: kinematics, joint-to-axis mapping,
        limits, velocities and units.

        Limits, units, the axis mask and counts come from live status. The
        rest is read from the INI file LinuxCNC was started with, on every
        call. If that file can't be read, the status-based fields are still
        returned and ini_readable is False.
        """
        logger.debug("GetMachineConfig called")
        if self._abort_if_disconnected(context):
            return
        linuxcnc_found_gone = False
        status_unreadable = False
        try:
            with self._lock:
                # In the lock hold of the poll (see GetStatus).
                if self._linuxcnc_gone_reason is not None:
                    linuxcnc_found_gone = True
                    raise _LinuxCNCFoundGone()
                self._poll_status()
                # LinuxCNC 2.8's status has no ini_filename.
                ini_filename = getattr(self._stat, "ini_filename", "")
                try:
                    ini_file = linuxcnc.ini(ini_filename)
                    ini_lookup = ini_file.find
                except Exception as e:
                    # linuxcnc.error when the file can't be opened. The server
                    # may run as a user that cannot read the config directory.
                    logger.warning(f"Could not read INI file {ini_filename!r}: {e}")
                    ini_lookup = None
                allowed_dir = self._resolved_nc_files_dir()
                return build_machine_config(
                    self._stat,
                    ini_lookup,
                    nc_files_directory=str(allowed_dir),
                    kinematics_type=LinuxCNCMapper(
                        self._stat, version=self._version
                    )._map_kinematics_type(self._stat.kinematics_type),
                )
        except _LinuxCNCFoundGone:
            pass  # aborted below, outside the try
        except StatusUnreadable:
            status_unreadable = True  # aborted below, outside the try
        except linuxcnc.error as e:
            logger.error(f"LinuxCNC error in GetMachineConfig: {e}")
            context.abort(grpc.StatusCode.UNAVAILABLE, f"LinuxCNC unavailable: {e}")
        except OSError as e:
            context.abort(
                grpc.StatusCode.INTERNAL, f"Failed to resolve the NC files directory: {e}"
            )
        except Exception as e:
            # Nothing in the try block aborts, so this cannot catch an abort.
            context.abort(
                grpc.StatusCode.INTERNAL,
                self._unexpected_failure_details("GetMachineConfig", e),
            )
        if linuxcnc_found_gone:
            self._abort_linuxcnc_gone(context)
        elif status_unreadable:
            self._abort_status_unreadable(context)

    # =========================================================================
    # GetServerInfo RPC
    # =========================================================================

    def GetServerInfo(
        self,
        request: linuxcnc_pb2.GetServerInfoRequest,
        context: grpc.ServicerContext
    ) -> linuxcnc_pb2.ServerInfo:
        """
        Get the server's version, whether it is connected to LinuxCNC, and
        LinuxCNC's version.

        Always answers, also while the server is waiting for LinuxCNC. It
        takes no lock and does not call into LinuxCNC: SendCommand can hold
        the lock for seconds when LinuxCNC's task is not answering, and a
        client asking which server it is talking to must not wait behind that.
        """
        logger.debug("GetServerInfo called")
        # Read without the lock: two attribute reads, and an answer that is
        # out of date for a moment harms nobody. A LinuxCNC found gone
        # counts as not connected.
        linuxcnc_connected = self._connected and self._linuxcnc_gone_reason is None
        # The version is a constant of the linuxcnc module, cached when the
        # servicer was built, so it is known before LinuxCNC is connected.
        # Anything that is not a real version string is reported as empty.
        cached_version = self._version
        if isinstance(cached_version, str) and cached_version != UNKNOWN_LINUXCNC_VERSION:
            linuxcnc_version = cached_version
        else:
            linuxcnc_version = ""
        # One attribute read in the broker, no lock: the mode the reader
        # follows, or "auto" while auto mode has not decided yet.
        error_channel_mode = self._error_broker.effective_mode or self._error_broker.mode
        return linuxcnc_pb2.ServerInfo(
            # Read on every call from the package, the one place the release
            # script writes the version.
            server_version=linuxcnc_grpc.__version__,
            linuxcnc_connected=linuxcnc_connected,
            linuxcnc_version=linuxcnc_version,
            error_channel_mode=error_channel_mode,
        )

    # =========================================================================
    # StreamErrors RPC
    # =========================================================================

    def _map_error_type(self, linuxcnc_type: int) -> int:
        """Map linuxcnc error type constant to proto ErrorType enum."""
        mapping = {
            linuxcnc.OPERATOR_ERROR: linuxcnc_pb2.ErrorMessage.OPERATOR_ERROR,
            linuxcnc.OPERATOR_TEXT: linuxcnc_pb2.ErrorMessage.OPERATOR_TEXT,
            linuxcnc.OPERATOR_DISPLAY: linuxcnc_pb2.ErrorMessage.OPERATOR_DISPLAY,
            linuxcnc.NML_ERROR: linuxcnc_pb2.ErrorMessage.NML_ERROR,
            linuxcnc.NML_TEXT: linuxcnc_pb2.ErrorMessage.NML_TEXT,
            linuxcnc.NML_DISPLAY: linuxcnc_pb2.ErrorMessage.NML_DISPLAY,
        }
        return mapping.get(linuxcnc_type, linuxcnc_pb2.ErrorMessage.ERROR_TYPE_UNSPECIFIED)

    def StreamErrors(
        self,
        request: linuxcnc_pb2.StreamErrorsRequest,
        context: grpc.ServicerContext
    ) -> Iterator[linuxcnc_pb2.ErrorMessage]:
        """
        Stream messages from LinuxCNC's error channel.

        The error broker is the only reader of the channel; this call just
        subscribes to it, so any number of clients can stream at once and
        each receives every message. With request.replay_buffered, the
        stream starts with the messages already in the broker's buffer.

        Reading the channel takes messages away from the machine's GUI. In
        "on-demand" mode the server reads only while at least one
        subscriber is connected; "auto" (create_server's default) reads
        like on-demand or always as decided at connect; in "off" mode this
        call is refused.
        """
        if not self._error_broker.reads_error_channel:
            context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "The server is configured not to read LinuxCNC's error channel "
                "(--error-channel off)"
            )
            return
        if self._abort_if_disconnected(context):
            return

        logger.info(f"StreamErrors started - replay_buffered={request.replay_buffered}")

        linuxcnc_found_gone = False
        try:
            with self._error_broker.subscribe(
                replay_buffered=request.replay_buffered
            ) as subscription:
                # Send the response headers now, so a client can tell that
                # its subscription is in place before the first message.
                context.send_initial_metadata(())
                # Also ends when the broker is stopped (server shutdown):
                # wait_for_messages() then returns at once, and looping on
                # would spin until the client went away.
                # Once LinuxCNC is found gone the broker stops too (see
                # _declare_linuxcnc_gone), which wakes this wait.
                while context.is_active() and not self._error_broker.is_stopped:
                    for buffered_error in subscription.wait_for_messages(
                        timeout=STREAM_ERRORS_WAIT_INTERVAL
                    ):
                        if self._linuxcnc_gone_reason is not None:
                            # Messages read before the transition are not
                            # sent after it.
                            break
                        yield self._error_to_proto(buffered_error)
                linuxcnc_found_gone = self._linuxcnc_gone_reason is not None
        except grpc.RpcError:
            pass  # Client disconnected; normal shutdown
        except OSError as e:
            logger.error(f"StreamErrors error: {e}")
            context.abort(grpc.StatusCode.INTERNAL, f"Stream failed: {e}")
        finally:
            logger.info("StreamErrors ended")

        # Outside the try (and after the subscription is closed), so nothing
        # catches the abort.
        if linuxcnc_found_gone:
            self._abort_linuxcnc_gone(context)
