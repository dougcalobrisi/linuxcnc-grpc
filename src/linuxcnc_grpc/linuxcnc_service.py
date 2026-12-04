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
from collections import deque
from pathlib import Path
from typing import Callable, Iterator, NamedTuple

import grpc
import linuxcnc
# The package itself, for __version__ (read when GetServerInfo is called).
# __init__.py sets it before it imports anything and loads this module only
# on demand, so this import cannot form a cycle.
import linuxcnc_grpc
from linuxcnc_pb import linuxcnc_pb2, linuxcnc_pb2_grpc
from .linuxcnc_mapper import LinuxCNCMapper, real_entry_count
from .machine_config import build_machine_config, ini_keys_for
from .error_broker import (
    ERROR_CHANNEL_ALWAYS,
    ERROR_CHANNEL_AUTO,
    ERROR_CHANNEL_ON_DEMAND,
    BufferedError,
    ErrorBroker,
    StampedErrorRead,
    auto_mode_for_display,
)
from .command_helper import (
    ADMIT_THROUGH_CURRENT_HELPER,
    ADMIT_THROUGH_FRESH_HELPER,
    LINUXCNC_NOT_SUPPORTED_MESSAGE,
    REFUSE,
    CommandNotHandedOver,
    HelperCommandChannel,
    LinuxCNCNotSupported,
)
from . import linuxcnc_instance
from . import nml_file
from .command_scheduler import (
    STOP_CUT_COMMAND_MESSAGE,
    STOP_LOST_MESSAGE,
    STOP_NOT_TAKEN_MESSAGE,
    STOP_OVERTOOK_COMMAND_MESSAGE,
    STOP_RANK_MACHINE_STATE,
    STOP_RANK_OTHER,
    CommandScheduler,
)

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
# GetMachineConfig's FAILED_PRECONDITION while the server has not read
# LinuxCNC's INI file because the machine has been in cycle since the server
# connected (see machine_is_in_cycle and _refresh_ini_settings_if_due).
INI_NOT_READ_IN_CYCLE_MESSAGE = (
    "The server has not read LinuxCNC's INI file yet: it does not start that "
    "read while the machine is in cycle (a program, an MDI command, a jog or "
    "homing under way), and the machine has been in cycle every time it "
    "looked since it connected. Call again once the machine is idle"
)
REASON_INI_NOT_READ_IN_CYCLE = "ini-not-read-in-cycle"

# Below this trajectory velocity the machine counts as standing still. The
# same value the motion examples use for their busy rule.
STOPPED_VELOCITY = 1e-6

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


# Stops first (see command_scheduler). How long a command that arrives while
# a stop has not been taken by LinuxCNC's task waits for it, counted from the
# command's own arrival; a healthy task takes a stop in 25-200 ms (measured).
# Once the oldest stop still not taken is that old, further commands are
# refused at once.
STOP_HOLD_WAIT = 1.0  # seconds
# How often a command held behind a written stop reads the status to see
# whether the task has taken it (see _wait_out_the_hold).
STOP_TAKEN_POLL_INTERVAL = 0.05  # seconds
# Longest a held command waits for the state lock to make that read.
HOLD_READ_LOCK_TIMEOUT = 1.0  # seconds

# SendCommand's error_message for a command refused because more commands
# are waiting or being sent than the server allows (see
# max_concurrent_commands): each holds a worker thread, and they must not be
# able to take every one.
TOO_MANY_COMMANDS_MESSAGE = "Too many commands are waiting; the command was not sent"

# WaitComplete's error_message when the latest command it follows was lost
# with the command helper process. It never reports on an older command
# then.
WAIT_COMMAND_LOST_MESSAGE = (
    "The latest command sent through this server was lost with the command "
    "helper process; its outcome is not known"
)
# ... when a reconnect kept the stop hold but not the records of what was
# sent before it (see _latest_command_to_wait_on).
# ... when the latest command went to a LinuxCNC whose status this server
# cannot judge it by (see _status_can_judge).
WAIT_OUTCOME_NOT_JUDGED_MESSAGE = (
    "The latest command's outcome is not known: the status this server reads "
    "cannot show it (it may belong to another LinuxCNC)"
)
WAIT_CONNECTION_CHANGED_MESSAGE = (
    "The connection to LinuxCNC changed; the latest command's outcome is not known"
)

# How often a command that is not a stop prepares and waits for the turn
# before it is refused (see _send_command_that_is_not_a_stop).
MAX_TURN_ATTEMPTS = 3
PREPARATION_KEPT_FAILING_MESSAGE = (
    "The command was not sent: the connection to LinuxCNC or its command helper "
    f"changed {MAX_TURN_ATTEMPTS} times while the command waited for its turn"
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
# EMCMOT_MAX_SPINDLES = 8). A stop's index is checked against these and
# never against a status read (see _index_bound).
BINDING_INDEX_BOUNDS = {"joint": 16, "axis": 9, "spindle": 8}
# Commands (not stops) whose handlers check an index against the machine's
# own counts, or refuse while the status cannot be read. Their status read
# is made before they wait for the turn (_read_bounds_before_the_turn), so
# no command reads the status while it holds the turn.
COMMANDS_READING_THE_STATUS_FIRST = frozenset((
    "jog", "home", "unhome", "spindle", "spindle_override", "brake",
    "set_limit", "override_config",
))


def machine_is_in_cycle(stat) -> bool:
    """
    Whether the machine is in cycle by this polled status. In cycle means:
    on (task state STATE_ON) and busy, which is the interpreter not idle (a
    program running or paused, an MDI command), or motion not in position,
    or the trajectory velocity not below STOPPED_VELOCITY (a jog keeps inpos
    true), or one of the real joints homing (during homing's switch-settle
    delay the rest can read idle). E-stop, E-stop reset and off are not in
    cycle, whatever the rest says (after an E-stop the velocity keeps its
    last value). A task state that is none of the four, or not an int, and
    a busy value that cannot be read count as in cycle.

    The server does not start an INI read while the newest status it has
    shows the machine in cycle (see _admitted_ini_read). That is best
    effort: a cycle that starts between that status and the read is not
    excluded.
    """
    task_state = getattr(stat, "task_state", None)
    if isinstance(task_state, bool) or not isinstance(task_state, int):
        return True
    if task_state in (linuxcnc.STATE_ESTOP, linuxcnc.STATE_ESTOP_RESET, linuxcnc.STATE_OFF):
        return False
    if task_state != linuxcnc.STATE_ON:
        return True
    try:
        if (
            stat.interp_state != linuxcnc.INTERP_IDLE
            or not stat.inpos
            or not abs(float(stat.current_vel)) < STOPPED_VELOCITY
        ):
            return True
        joint_entries = stat.joint
        joint_count = real_entry_count(getattr(stat, "joints", None), len(joint_entries))
        return any(joint_entries[joint_number].get("homing") for joint_number in range(joint_count))
    except Exception:
        return True


def _ini_filename_of(stat) -> str:
    """The INI file name the status gives, or "" if it gives none."""
    # LinuxCNC 2.8's status has no ini_filename.
    ini_filename = getattr(stat, "ini_filename", "")
    return ini_filename if isinstance(ini_filename, str) else ""


class IniSettings(NamedTuple):
    """
    What the server read from LinuxCNC's INI file for one connection, in one
    pass (_read_ini_values). LinuxCNC reads its INI file once at start, so
    the values hold for as long as that LinuxCNC runs.
    """

    ini_filename: str
    # (section, key) -> what linuxcnc.ini(...).find returned (None: absent).
    values: dict
    # Why the file could not be read; None when it was read.
    reason_unreadable: str | None
    # Every (section, key) this pass asked for.
    keys_read: frozenset = frozenset()

    @property
    def readable(self) -> bool:
        return self.reason_unreadable is None

    def covers(self, keys) -> bool:
        """Whether this pass asked for every one of keys."""
        return self.keys_read.issuperset(keys)

    def lookup(self, section: str, key: str):
        """The value read for (section, key), or None (absent, or not read)."""
        return self.values.get((section, key))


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


def _with_connection_id(polled, connection_id: str):
    """
    An error channel read, (kind, text), as a StampedErrorRead carrying the
    connection id it was read through, for the error broker. Anything else
    (None for nothing read, or a value of an unexpected shape, which the
    broker logs and drops) is passed on unchanged.
    """
    if type(polled) is tuple and len(polled) == 2:
        return StampedErrorRead(polled[0], polled[1], connection_id)
    return polled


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


def stop_rank(request: linuxcnc_pb2.LinuxCNCCommand) -> int:
    """E-stop and machine off go ahead of the other waiting stops."""
    if request.WhichOneof("command") == "state":
        return STOP_RANK_MACHINE_STATE
    return STOP_RANK_OTHER


class _ServerOwnedSend:
    """
    Stands in for a gRPC context where the server sends a stop on its own
    thread: a stop is sent whatever became of its client.
    """

    @staticmethod
    def is_active() -> bool:
        return True


SERVER_OWNED_SEND = _ServerOwnedSend()


class _Preparation(NamedTuple):
    """What a command that is not a stop prepared before the turn (see _prepare_before_the_turn)."""

    bounds: "dict[str, int] | None"
    program_path: str | None
    connection_generation: int


class _DispatchInProgress:
    """
    A command whose messages are being sent (see __init__). An untargeted
    WaitComplete that finds it holds on to it, and once finished reads
    what the latest command was when its send was over.
    """

    def __init__(self):
        self.finished = False
        self.dispatch_record: "DispatchRecord | None" = None
        self.outcome_unknown_text: str | None = None


class DispatchRecord(NamedTuple):
    """
    What WaitComplete needs to know about one dispatched command.

    Attributes:
        linuxcnc_serial: LinuxCNC's own serial for the command, read from
            ``linuxcnc.command().serial`` after dispatch.
    """

    linuxcnc_serial: int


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

    Once connected, no background thread reconnects. The one reconnect is
    _reconnect, which GetStatus and StreamStatus call when a status read
    raises linuxcnc.error other than the read timeout (rare); it gives up
    once LinuxCNC has been declared gone. If the servicer finds that the
    LinuxCNC it is attached to is gone (see _declare_linuxcnc_gone), it reports that through on_unrecoverable too,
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
        max_concurrent_commands: int | None = None,
        auth_required: bool = False,
        tls: bool = False,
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
                INI file's [DISPLAY]DISPLAY, see _auto_error_mode_for).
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
            max_concurrent_commands: How many SendCommand calls that do not
                only stop things may be in progress at once (waiting for
                their turn, held behind a stop, or being sent); one more is
                refused with not_sent. Each holds a gRPC worker thread, so
                create_server sets it below its worker count, so that
                these commands alone cannot take every thread (streams are
                not counted). None (the default here) sets no limit.
            auth_required, tls: What GetServerInfo reports about the
                server's token and TLS; create_server enforces both.

        Raises:
            Exception: If require_linuxcnc is True and LinuxCNC is not
                running (whatever the linuxcnc module raised).
        """
        # The locks. The state lock guards the status channel, the error
        # channel and the connection state. It is held across status reads,
        # which can wait for LinuxCNC's status buffer (the read timeout,
        # twice, and a replacement channel's reads), so nothing on a stop's
        # way to LinuxCNC takes it, and no holder of the turn reads the
        # status (see _newest_echo). The dispatch lock guards
        # what WaitComplete follows (the dispatch records, the issued
        # serials, the command being sent, the unknown-outcome marker); it is
        # never held across a read or a send. The command lock is the turn to
        # write to LinuxCNC, given out by a scheduler (command_scheduler):
        # stops first, other commands in ticket order. It is held for one
        # whole command (every message of it) and, for a moment, by a connect
        # publishing its channels, so commands go to LinuxCNC one at a time
        # and the command channel is never replaced under a command.
        # Order: command lock (the turn), state lock, dispatch lock, the
        # scheduler's mutex. A connect, which needs the turn and the state
        # lock together, takes the state lock first and then only tries for
        # the turn (see _publish_connection), so it never waits for the turn
        # holding the state lock.
        # Refused before anything is started (see nml_file for the range).
        status_read_timeout = nml_file.checked_status_read_timeout(status_read_timeout)
        self._lock = threading.RLock()
        self._dispatch_lock = threading.RLock()
        self._command_lock = CommandScheduler(hold_wait_seconds=STOP_HOLD_WAIT)
        # The response serial counter has a lock of its own, so a stop takes
        # its serial without the state lock.
        self._response_serial_lock = threading.Lock()
        # Connects one at a time: they build their channels outside the
        # turn and the state lock (see _connect).
        self._connect_serializer = threading.Lock()
        # Connects that have their channels and wait for the turn to publish
        # them (for tests and logs).
        self._connects_waiting_to_publish = 0
        # Makes setting the gone reason a set-once step whoever sets it
        # (see _declare_linuxcnc_gone).
        self._gone_lock = threading.Lock()
        # The echo serial of the newest good status read. A command is
        # judged by it before its send, never by a read of its own (see
        # _newest_echo).
        self._newest_good_read: int | None = None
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
        # The scheduler's own mutex comes after both (see command_scheduler).
        # For the command holding the turn (only the holder runs a handler):
        # the stop counter it read on arrival (None for a stop) and how many
        # of its messages have begun, for the checks in _command.
        self._turn_stops_accepted_at_arrival: int | None = None
        self._messages_begun_in_this_command = 0
        # The bounds a command that is not a stop read before it waited for
        # the turn (see _read_bounds_before_the_turn); only the holder of
        # the turn uses them.
        self._turn_preparation: _Preparation | None = None
        # Commands that do not only stop things, from SendCommand's start
        # to its end, and the most allowed (None: no limit).
        self._max_concurrent_commands = max_concurrent_commands
        self._auth_required = auth_required
        self._tls = tls
        self._commands_in_progress = 0
        self._commands_in_progress_lock = threading.Lock()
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
        # _send_holding_the_turn, under the command lock). Once LinuxCNC is gone only
        # such a command may still send messages (see _command).
        self._sending_only_a_stop = False
        self._error_channel = None
        self._waiting_thread: threading.Thread | None = None
        self._stop_requested = threading.Event()
        # One event per StreamStatus call in progress, set to end the call's
        # wait between updates. close() sets them all.
        self._stream_wake_events: set[threading.Event] = set()
        self._stream_wake_events_lock = threading.Lock()

        # Dispatch bookkeeping for WaitComplete (guarded by
        # self._dispatch_lock): what LinuxCNC knows the most recent command
        # this server dispatched as. Reset whenever we reconnect.
        self._latest_dispatch_record: DispatchRecord | None = None
        # A command whose messages are being sent right now (guarded by
        # self._dispatch_lock), or None. Set just before the handler runs
        # and finished when the command's bookkeeping is done, on every
        # path. An untargeted WaitComplete that finds one holds on to it and
        # waits, as in 1.0, where it could not start before the send had
        # finished; then it applies the rules to what that command left.
        self._outstanding_dispatch: _DispatchInProgress | None = None
        # The outcome of the latest command is unknown (guarded by
        # self._dispatch_lock): it was lost with its helper (a stop too).
        # Holds WaitComplete's error text. Cleared only by a later
        # command dispatched and recorded, and by a reconnect to a new
        # LinuxCNC; a later stop that was refused or not written leaves it.
        self._latest_outcome_unknown: str | None = None
        # LinuxCNC serials handed out by SendCommand on the current
        # connection (guarded by self._dispatch_lock, emptied by every
        # _connect()).
        # WaitComplete only accepts a requested linuxcnc_serial found here.
        self._issued_linuxcnc_serials: deque[int] = deque(maxlen=ISSUED_SERIALS_REMEMBERED)
        # Incremented by every _connect(), so a WaitComplete in progress can
        # tell that the command channel it resolved its target on is gone.
        self._connection_generation = 0
        # ServerInfo.server_instance: random, made once per servicer (one
        # per server process), so a client can tell a restarted server.
        self._process_instance = secrets.token_hex(8)
        # ServerInfo.connection_id: _connection_id_for() of the current
        # generation, "" before the first connect. Rebuilt with the
        # generation, under the state lock, and read without a lock by
        # GetServerInfo (one attribute read).
        self._connection_identity = ""
        # What was read from LinuxCNC's INI file for the current connection,
        # or None while it has not been read: a connect made while the
        # machine was in cycle leaves it None until a status read shows the
        # machine not in cycle (_refresh_ini_settings_if_due). Assigned
        # under the state lock; _read_ini_values is the only reader of the
        # file.
        self._ini_settings: IniSettings | None = None
        # One INI read at a time outside a connect (the deferred read).
        # Taken before the state lock, never while holding it.
        self._ini_read_serializer = threading.Lock()
        # INI reads made so far (each _read_ini_values call through
        # _admitted_ini_read), counted inside the serializer and under the
        # state lock, in the same lock hold that installs (or drops) the
        # read's result, so "a read completed" and what it left are seen
        # together. A connect samples it with _ini_settings in one hold of
        # the state lock, before and after its wait, to know that a read ran
        # meanwhile.
        self._ini_reads_made = 0
        self._incomplete_ini_settings_logged = False
        # Set once (by _declare_linuxcnc_gone, never cleared) when the LinuxCNC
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
        except LinuxCNCNotSupported as not_supported:
            if require_linuxcnc:
                raise
            # Nothing the server does later can change the module.
            logger.error(f"Not connecting: {not_supported}")
            self._report_unrecoverable(str(not_supported), already_logged=True)
            return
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
        # Stops first: a stop accepted since this command arrived goes
        # before any of its messages that are still to come. Before the
        # first the command is not sent at all; between two (coolant,
        # set_limit, override_config, program_options) the rest is not.
        # Program open is one binding call that sends two messages and
        # cannot be cut.
        stops_accepted_at_arrival = self._turn_stops_accepted_at_arrival
        if (
            stops_accepted_at_arrival is not None
            and self._command_lock.stop_accepted_since(stops_accepted_at_arrival)
        ):
            if self._messages_begun_in_this_command == 0:
                raise CommandNotHandedOver(STOP_OVERTOOK_COMMAND_MESSAGE)
            raise CommandNotHandedOver(STOP_CUT_COMMAND_MESSAGE)
        self._messages_begun_in_this_command += 1
        return self._command_channel

    @_command.setter
    def _command(self, command_channel) -> None:
        self._command_channel = command_channel

    def _connect(self, expected_snapshot: tuple[bool, int] | None = None) -> bool:
        """
        Establish connection to LinuxCNC.

        Returns False, without connecting, if close() has been called, if
        LinuxCNC has been found gone, or (with expected_snapshot) if the
        connection is no longer the one in that snapshot. Raises if LinuxCNC
        cannot be reached.

        The new channels are made and read outside the turn and the state
        lock (one connect at a time, _connect_serializer), and the command
        helper is started (with its status check) the same way; only the
        publishing holds both, and for nothing but assignments (see
        _publish_connection). So a stop waits for a connect for no status
        read; at most for those assignments.
        """
        with self._connect_serializer:
            if self._stop_requested.is_set() or self._linuxcnc_gone_reason is not None:
                return False
            # The helper is started first. It makes its own connection
            # check, so if LinuxCNC is not there this fails before anything
            # is tried in this process.
            new_helper_channel = None
            if self._uses_command_helper:
                new_helper_channel = HelperCommandChannel(
                    linuxcnc_error_type=linuxcnc.error, nml_file_path=self._nml_file_path
                )
                new_helper_channel.admission_gate = self._admit_helper_message
                new_helper_channel.give_up_writing = self._a_stop_overtook_this_command
                new_helper_channel.on_helper_killed_in_a_call = (
                    self._log_buffers_held_by_a_dead_helper
                )
                new_helper_channel.start()
            connection_published = False
            try:
                # Build and prove the new channels in locals before touching
                # anything shared. If any of this raises, the servicer keeps
                # its previous channels, its latest dispatch record and its
                # connection generation, so a WaitComplete in progress is not
                # left comparing an old serial against a half-replaced
                # connection. Each channel is pinned as soon as it exists,
                # whether this connect succeeds or not (see _never_destroy).
                self._nml_file_path = nml_file.ensure_present(self._nml_file_path)
                new_stat = linuxcnc.stat()
                _never_destroy(new_stat)
                new_command_channel = (
                    new_helper_channel if new_helper_channel is not None
                    else linuxcnc.command()
                )
                _never_destroy(new_command_channel)
                if _as_plain_int(getattr(new_command_channel, "serial", None)) is None:
                    # Checked before this process polls anything: the server
                    # needs LinuxCNC's command serial (see LinuxCNCNotSupported).
                    raise LinuxCNCNotSupported(LINUXCNC_NOT_SUPPORTED_MESSAGE)
                new_error_channel = linuxcnc.error_channel()
                _never_destroy(new_error_channel)
                # The newest good read before the new channel's first poll:
                # the new read began after it, so on the same LinuxCNC its
                # echo serial cannot be behind this one. (Compared later, at
                # publishing, it could be: the old channel may have read on
                # meanwhile.)
                read_before_the_new_channel = self._newest_good_read
                # Twice, for the reason REACHABILITY_PROBE_CODE does: a
                # process whose first poll came before LinuxCNC's tool table
                # memory existed fails every later poll, and only the second
                # poll shows that.
                new_stat.poll()
                new_stat.poll()
                # The INI file is read here, outside the turn and the state
                # lock, through the one admission path, unless the new status
                # shows the machine in cycle (machine_is_in_cycle): LinuxCNC's
                # INI reader holds the interpreter lock, so a slow file holds
                # up every stop while it reads. Then the read waits for a
                # status that shows the machine not in cycle
                # (_refresh_ini_settings_if_due). Both results are only
                # applied when publishing.
                ini_settings = self._read_ini_for_a_connect(
                    new_stat, expected_snapshot, read_before_the_new_channel
                )
                auto_error_mode = (
                    self._auto_error_mode_for(ini_settings)
                    if self._error_broker.mode == ERROR_CHANNEL_AUTO else None
                )
                previous_command_channel = self._command_channel
                connection_published = self._publish_connection(
                    new_stat, new_command_channel, new_error_channel, expected_snapshot,
                    read_before_the_new_channel, auto_error_mode, ini_settings,
                )
            finally:
                if not connection_published and new_helper_channel is not None:
                    new_helper_channel.close()
            if not connection_published:
                return False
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
            # finds out here. Not before it answers anything: the connection
            # was published above (_swap_in_connection called
            # _set_connected(True)), so RPCs may already be using it, and
            # this check runs milliseconds later. A survivor of a LinuxCNC
            # that is going away is caught here, or by the check every
            # command that is not a stop makes with the turn held, or by the
            # instance watch.
            self._check_linuxcnc_instance()
            return True

    def _publish_connection(
        self,
        new_stat,
        new_command_channel,
        new_error_channel,
        expected_snapshot: tuple[bool, int] | None,
        read_before_the_new_channel: int | None,
        auto_error_mode,
        ini_settings: "IniSettings | None",
    ) -> bool:
        """
        Make the new channels the servicer's, with the state lock and the
        turn held. Returns False without publishing if close() was called,
        LinuxCNC was found gone, or the connection changed since
        expected_snapshot.

        The state lock is taken first and the turn only tried for, without
        waiting. No holder of the turn takes the state lock today, but
        waiting for the turn while holding the state lock would deadlock with
        one that did, and the turn is the outer lock (see __init__).
        If the turn is not free, the state lock is given back and the
        attempt made again once it may be.
        """
        while True:
            with self._lock:
                # The flag is checked in the lock hold that publishes, so
                # nothing connects once close() has passed the lock.
                if self._stop_requested.is_set():
                    return False
                # Nor once the LinuxCNC this process attached to is gone:
                # the module's state in this process cannot be trusted with
                # a new LinuxCNC (see _declare_linuxcnc_gone).
                if self._linuxcnc_gone_reason is not None:
                    return False
                if expected_snapshot is not None and expected_snapshot != (
                    self._connected, self._connection_generation
                ):
                    return False
                if self._command_lock.acquire(blocking=False):
                    try:
                        self._swap_in_connection(
                            new_stat, new_command_channel, new_error_channel,
                            read_before_the_new_channel, auto_error_mode, ini_settings,
                        )
                    finally:
                        self._command_lock.release()
                    return True
            self._connects_waiting_to_publish += 1
            try:
                self._command_lock.wait_until_turn_may_be_free(LOCK_ACQUIRE_SLICE)
            finally:
                self._connects_waiting_to_publish -= 1

    def _swap_in_connection(
        self,
        new_stat,
        new_command_channel,
        new_error_channel,
        previous_read: int | None,
        auto_error_mode,
        ini_settings: "IniSettings | None",
    ) -> None:
        """
        The publishing step of _connect: assignments, the hold's decision,
        the INI settings and the auto error mode read and decided outside
        the lock, and the health listener (_set_connected). Caller holds the
        turn and the state lock.
        """
        self._stat = new_stat
        self._command_channel = new_command_channel
        self._error_channel = new_error_channel
        new_echo = _as_plain_int(getattr(new_stat, "echo_serial_number", None))
        # LinuxCNC's echo serial only moves forward. If the new connection's
        # is behind the newest one seen before its first read, this is a
        # LinuxCNC that started again, and the stops written to the old one
        # are moot. Otherwise it is the same LinuxCNC (seen through a fresh
        # channel), and a stop written to it and not taken may still be in
        # its queue: it keeps holding, and the new read is evidence like any
        # other.
        new_linuxcnc = self._status_is_from_a_restarted_linuxcnc(new_stat, previous_read)
        with self._dispatch_lock:
            # A new command channel starts its own serial bookkeeping, so the
            # record made through the previous one no longer means anything.
            self._latest_dispatch_record = None
            self._issued_linuxcnc_serials.clear()
            if new_linuxcnc:
                self._latest_outcome_unknown = None
        self._command_lock.connection_replaced(new_linuxcnc)
        self._newest_good_read = new_echo
        if not new_linuxcnc and new_echo is not None:
            self._command_lock.observe_echo(new_echo)
        self._connection_generation += 1
        self._connection_identity = self._connection_id_for(self._connection_generation)
        # The new channels were just read; none is waiting to be replaced.
        self._status_replacement.reset()
        self._error_channel_replacement.reset()
        # In the same lock hold. The reader checks the mode once more under
        # this lock right before it polls (_poll_error_channel), so no poll
        # made after this point follows the previous connection's decision.
        if auto_error_mode is not None:
            self._error_broker.decide_auto_mode(auto_error_mode)
        # None (not read: the machine was in cycle) also drops what an
        # earlier connection read.
        self._ini_settings = ini_settings
        self._set_connected(True)

    @staticmethod
    def _status_is_from_a_restarted_linuxcnc(new_stat, previous_read: int | None) -> bool:
        """
        Whether a connect's new status comes from a LinuxCNC that started
        again: its echo serial is behind previous_read, the newest good read
        before the new channel's first poll (LinuxCNC's echo serial only
        moves forward). The one test a connect uses to tell a new LinuxCNC
        (_swap_in_connection, _read_ini_for_a_connect). Reads no status.
        """
        new_echo = _as_plain_int(getattr(new_stat, "echo_serial_number", None))
        return (
            previous_read is not None
            and new_echo is not None
            and _signed_serial_difference(new_echo, previous_read) < 0
        )

    def _auto_error_mode_for(self, ini_settings: "IniSettings | None") -> str:
        """
        Decide what "auto" mode reads like on this connection, and log it.

        A display that reads LinuxCNC's error channel itself (one of
        DISPLAYS_THAT_READ_ERRORS) gets on-demand, so the server does not
        race it for its messages. Anything else gets always: without a
        reader the task waits 5 seconds for each message once the 25-message
        queue is full, and takes no command meanwhile. An INI file that names
        no display or cannot be read counts as anything else, because then
        nothing says a reader exists. Never raises: a connect must not fail
        over this. Takes no lock and reads no file: the INI values were read
        before (_read_ini_values).

        With ini_settings None (not read, because the machine was in cycle)
        the mode is always for now, and decided again once the file has
        been read (_refresh_ini_settings_if_due): a machine without a reader
        of the error queue stalls from its 26th message, and stops sent then
        land seconds late, which is worse than a display missing a popup.
        """
        if ini_settings is None:
            logger.warning(
                f"Error channel auto: reading LinuxCNC's error messages as "
                f"{ERROR_CHANNEL_ALWAYS} for now. The machine is in cycle, so the server has "
                f"not read [DISPLAY]DISPLAY from LinuxCNC's INI file; it decides once the "
                f"machine is no longer in cycle. A display that reads LinuxCNC's error "
                f"messages itself can miss some of them until then (pass --error-channel "
                f"on-demand to avoid this)"
            )
            return ERROR_CHANNEL_ALWAYS
        display_value, reason_unknown = self._read_display_setting(ini_settings)
        effective_mode = auto_mode_for_display(display_value)
        self._log_auto_error_mode(display_value, reason_unknown, effective_mode)
        return effective_mode

    @staticmethod
    def _log_auto_error_mode(display_value, reason_unknown, effective_mode) -> None:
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
    def _read_display_setting(ini_settings: IniSettings) -> "tuple[str | None, str | None]":
        """
        [DISPLAY]DISPLAY from the INI values read, as ``(value, None)``, or
        ``(None, why it is not known)``. A missing entry is ``("", None)``:
        the file says nothing about a display.
        """
        if not ini_settings.readable:
            return None, ini_settings.reason_unreadable
        display_value = ini_settings.lookup("DISPLAY", "DISPLAY")
        if display_value is None:
            return "", None
        if not isinstance(display_value, str):
            return None, (
                f"INI file {ini_settings.ini_filename!r} gave {type(display_value).__name__}"
            )
        return display_value, None

    def _ini_values_to_read(self, polled_stat) -> "tuple[str, frozenset]":
        """
        The INI file the status names and the (section, key) pairs to read
        from it: those GetMachineConfig reports (ini_keys_for) and, in auto
        error-channel mode, [DISPLAY]DISPLAY. Reads no file.
        """
        keys_to_read = set(ini_keys_for(polled_stat))
        if self._error_broker.mode == ERROR_CHANNEL_AUTO:
            keys_to_read.add(("DISPLAY", "DISPLAY"))
        return _ini_filename_of(polled_stat), frozenset(keys_to_read)

    @staticmethod
    def _read_ini_values(ini_filename: str, keys_to_read: frozenset) -> IniSettings:
        """
        Read everything the server uses from the INI file in one pass
        (_ini_values_to_read). The only place the server calls linuxcnc.ini;
        called only through _admitted_ini_read.

        LinuxCNC's binding does this file I/O holding the interpreter lock
        (and rescans the file for every key), so while it runs no thread of
        the server runs, stops included, for as long as the file system
        takes. Never raises: a file that cannot be read gives an IniSettings
        that says why.
        """
        if not ini_filename:
            return IniSettings(
                ini_filename, {}, "LinuxCNC's status names no INI file", keys_to_read
            )
        logger.info(f"Reading LinuxCNC's INI file {ini_filename} ({len(keys_to_read)} values)")
        try:
            ini_file = linuxcnc.ini(ini_filename)
            values = {
                (section, key): ini_file.find(section, key)
                for section, key in sorted(keys_to_read)
            }
        except Exception as e:
            # linuxcnc.error when the file cannot be opened, for example by a
            # server that runs as a user who cannot read the config directory.
            logger.warning(f"Could not read INI file {ini_filename!r}: {e}")
            return IniSettings(
                ini_filename, {}, f"cannot read INI file {ini_filename!r}: {e}", keys_to_read
            )
        return IniSettings(ini_filename, values, None, keys_to_read)

    def _admitted_ini_read(
        self,
        read_plan: "Callable[[], tuple[str, frozenset] | None]",
        wait_for_a_read_in_progress: bool,
        apply_result: "Callable[[IniSettings], None] | None" = None,
    ) -> "IniSettings | None":
        """
        The one admission path for an INI read: a connect or reconnect
        (_read_ini_for_a_connect), the instance watch and GetMachineConfig
        (both through _refresh_ini_settings_if_due) all read through here.

        At most one read at a time per servicer (_ini_read_serializer):
        another caller returns None at once, or with
        wait_for_a_read_in_progress waits for the read in progress first.
        Once admitted, read_plan() is called under the state lock and says
        what to read, (ini_filename, keys), or None if no read is wanted any
        more (the machine in cycle, closed, gone, a connect whose snapshot
        is out of date, nothing missing): a caller that waited checks again
        here, after the read before it. The read is made with no lock held.
        apply_result, if given, is called with the result while the read is
        still the only one, and must validate it itself under the state
        lock, and count the read (_count_ini_read) in the lock hold that
        installs or drops it, so a connect never sees the count of a read
        without what that read left. Without apply_result the read is
        counted here, under the state lock. Returns what was read, or None.
        """
        if not self._ini_read_serializer.acquire(blocking=wait_for_a_read_in_progress):
            return None
        try:
            with self._lock:
                plan = read_plan()
            if plan is None:
                return None
            ini_settings = self._read_ini_values(*plan)
            if apply_result is not None:
                apply_result(ini_settings)
            else:
                with self._lock:
                    self._count_ini_read()
            return ini_settings
        finally:
            self._ini_read_serializer.release()

    def _count_ini_read(self) -> None:
        """Count one INI read made (_ini_reads_made). Caller holds self._lock."""
        self._ini_reads_made += 1

    def _read_ini_for_a_connect(
        self, new_stat, expected_snapshot, read_before_the_new_channel: int | None = None
    ) -> "IniSettings | None":
        """
        The INI read of a connect, made before it publishes, or None when
        the machine is in cycle (or the connect is no longer wanted). Waits
        for a deferred read in progress, then checks again under the state
        lock. Never raises: a connect must not fail over the INI file.

        If a deferred read ran while this connect waited, new_stat is no
        longer the newest status the server has: the published one
        (self._stat, polled by the watch or GetMachineConfig for that read,
        or by any RPC since) may be newer. So then the read is also deferred
        when that status shows the machine in cycle; and if the read it
        waited behind installed settings for the same INI file that cover
        every key new_stat needs, those are used instead of reading the file
        a second time. That read ran while new_stat's LinuxCNC was running
        (it ended after new_stat was polled), so it read the file that
        LinuxCNC runs with, unless new_stat comes from a LinuxCNC that
        started again (_status_is_from_a_restarted_linuxcnc with
        read_before_the_new_channel): that read may have opened the file
        before the restart (an INI file edited at the same path), so its
        settings are not reused then and the file is read again.

        The read count and the installed settings are sampled together, in
        one hold of the state lock, and a deferred read counts itself in
        the hold that installs its result: a read that completed during the
        wait always shows as a changed count, with what it left.
        """
        machine_was_in_cycle = False
        settings_reused = None
        with self._lock:
            ini_reads_before_the_wait = self._ini_reads_made
            ini_settings_before_the_wait = self._ini_settings
        restarted_linuxcnc = self._status_is_from_a_restarted_linuxcnc(
            new_stat, read_before_the_new_channel
        )

        def read_plan():
            nonlocal machine_was_in_cycle, settings_reused
            if self._stop_requested.is_set() or self._linuxcnc_gone_reason is not None:
                return None
            if expected_snapshot is not None and expected_snapshot != (
                self._connected, self._connection_generation
            ):
                return None
            if machine_is_in_cycle(new_stat):
                machine_was_in_cycle = True
                return None
            planned_read = self._ini_values_to_read(new_stat)
            if self._ini_reads_made == ini_reads_before_the_wait:
                return planned_read
            # A read ran while this connect waited for it.
            cached_settings = self._ini_settings
            planned_filename, planned_keys = planned_read
            if (
                not restarted_linuxcnc
                and cached_settings is not None
                and cached_settings is not ini_settings_before_the_wait
                and cached_settings.readable
                and cached_settings.ini_filename == planned_filename
                and cached_settings.covers(planned_keys)
            ):
                settings_reused = cached_settings
                return None
            if (
                self._connected
                and self._stat is not None
                and machine_is_in_cycle(self._stat)
            ):
                machine_was_in_cycle = True
                return None
            return planned_read

        try:
            ini_settings = self._admitted_ini_read(read_plan, wait_for_a_read_in_progress=True)
        except Exception as e:
            # A status the key list cannot be made from, say.
            logger.warning(f"The INI file was not read at the connect: {type(e).__name__}: {e}")
            return None
        if settings_reused is not None:
            logger.info(
                f"Using the INI values read from {settings_reused.ini_filename!r} while this "
                "connect waited, instead of reading the file again"
            )
            return settings_reused
        if machine_was_in_cycle:
            self._log_ini_read_deferred()
        return ini_settings

    @staticmethod
    def _log_ini_read_deferred() -> None:
        logger.info(
            "The machine is in cycle, so LinuxCNC's INI file is not read now; the server "
            "reads it after a status read shows the machine no longer in cycle. "
            "GetMachineConfig answers FAILED_PRECONDITION until then"
        )

    def _current_ini_settings(self) -> "IniSettings | None":
        """
        The INI settings read for this connection, if they belong to the INI
        file the current status names; else None. Caller holds self._lock.
        """
        ini_settings = self._ini_settings
        if ini_settings is None or ini_settings.ini_filename != _ini_filename_of(self._stat):
            return None
        return ini_settings

    def _refresh_ini_settings_if_due(self, wait_for_a_read_in_progress: bool = False) -> None:
        """
        Read the INI file now (through _admitted_ini_read) if this connection
        has nothing read for the INI file its status names, and the newest
        status read shows the machine not in cycle. Called with no lock
        held, right after a status read: by the instance watch (every
        LINUXCNC_INSTANCE_CHECK_INTERVAL, which is when it looks, not a
        deadline) and by GetMachineConfig. In auto error-channel mode the
        mode is then decided from [DISPLAY]DISPLAY, as a connect does.

        The result is applied under the state lock and the gone lock only if
        the connection generation and the INI file name the status gives are
        still those it was read for, close() has not been called and LinuxCNC
        has not been found gone; otherwise it is dropped, auto decision
        included (so a same-generation file name change never installs the
        old file's decision). Never raises.
        """
        read_for = {}

        def read_plan():
            if (
                self._stop_requested.is_set()
                or self._linuxcnc_gone_reason is not None
                or not self._connected
                or self._status_replacement.pending
                or self._current_ini_settings() is not None
                or machine_is_in_cycle(self._stat)
            ):
                return None
            read_for["generation"] = self._connection_generation
            read_for["previously_read"] = self._ini_settings
            return self._ini_values_to_read(self._stat)

        def apply_result(ini_settings: IniSettings) -> None:
            auto_error_mode = None
            display_value = reason_unknown = None
            if self._error_broker.mode == ERROR_CHANNEL_AUTO:
                display_value, reason_unknown = self._read_display_setting(ini_settings)
                auto_error_mode = auto_mode_for_display(display_value)
            # The gone lock too: a holder of the turn sets the gone reason
            # under it alone, and nothing may be applied once it is set.
            with self._lock, self._gone_lock:
                # First, in the hold that installs or drops the result: a
                # connect that samples the count sees what this read left
                # with it (see _read_ini_for_a_connect).
                self._count_ini_read()
                if (
                    self._stop_requested.is_set()
                    or self._linuxcnc_gone_reason is not None
                    or self._connection_generation != read_for["generation"]
                    or _ini_filename_of(self._stat) != ini_settings.ini_filename
                ):
                    logger.info(
                        f"Dropped the INI values read from {ini_settings.ini_filename!r}: the "
                        "connection, the INI file the status names, or the server's state "
                        "changed during the read"
                    )
                    return
                self._ini_settings = ini_settings
                if auto_error_mode is not None:
                    # Under the state lock, as at a connect: the reader
                    # checks the mode again under it before every poll.
                    self._error_broker.decide_auto_mode(auto_error_mode)
            previously_read = read_for["previously_read"]
            if previously_read is not None:
                logger.info(
                    f"LinuxCNC's status now names the INI file {ini_settings.ini_filename!r} "
                    f"instead of {previously_read.ini_filename!r}; read it"
                )
            if auto_error_mode is not None:
                self._log_auto_error_mode(display_value, reason_unknown, auto_error_mode)

        try:
            self._admitted_ini_read(read_plan, wait_for_a_read_in_progress, apply_result)
        except Exception as e:
            logger.error(f"Reading LinuxCNC's INI file failed: {type(e).__name__}: {e}")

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

    @staticmethod
    def _sent_through_an_unverified_helper(command_channel) -> bool:
        """
        Whether the last message LinuxCNC took for the command just written
        came from a helper whose attachment no check has confirmed (a helper
        started for a stop without the status check, or one started after
        the last check of the shared memory segments), as recorded from the
        helper that answered (not the one the channel holds now). Caller
        holds the turn; no lock is taken.
        """
        return (
            isinstance(command_channel, HelperCommandChannel)
            and command_channel.last_message_taken_through_unverified_helper
        )

    def _connection_id_for(self, generation: int) -> str:
        """
        The connection_id of a connection generation: this process's
        instance plus the generation, "" for generation 0 (never connected).
        The value is opaque to clients; only equality means anything.
        """
        if generation <= 0:
            return ""
        return f"{self._process_instance}-{generation}"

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
        RCS_DONE. Raises what _connect() raises.

        The snapshot is compared once before anything is built and again in
        the step that publishes (with the state lock and the turn held), so
        no other connect can come between the comparison and the publishing.
        A command in progress is waited for before publishing, which takes
        seconds when LinuxCNC's task is not answering; the wait ends when
        close() is called.
        """
        with self._lock:
            if self._stop_requested.is_set():
                return False
            if snapshot != (self._connected, self._connection_generation):
                return False
        return self._connect(expected_snapshot=snapshot) is not False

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

        Takes no lock: the two flags are single attributes that change once
        each (connected from False to True, gone from None to a reason), and
        the channels are published before connected is set. A status read
        holding the state lock must not delay a stop here.
        """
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

    def _abort_status_unreadable(self, context: grpc.ServicerContext) -> None:
        """
        Abort with UNAVAILABLE: the status cannot be read right now. If
        LinuxCNC was found gone meanwhile (a status channel replacement
        found its shared memory removed), that is the answer instead.
        """
        if self._linuxcnc_gone_reason is not None:
            self._abort_linuxcnc_gone(context)
            return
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
            self._report_echo_to_the_stop_hold()
            return
        # At once: if the hold is over already (the semaphore reads free), a
        # new channel reads now and the stall costs only the read that timed
        # out. Raises StatusUnreadable otherwise.
        self._replace_status_channel()

    def _report_echo_to_the_stop_hold(self) -> None:
        """
        After a good read (two polls, or a replacement read twice): stops
        written up to this echo serial have been taken by the task, and the
        read is kept as the newest (see _newest_echo). Only a
        read that succeeded is evidence for the stop hold; an unreadable
        status raises before this, so the hold simply stays. Caller holds
        self._lock.
        """
        if self._linuxcnc_gone_reason is None:
            echo_serial_number = _as_plain_int(getattr(self._stat, "echo_serial_number", None))
            if echo_serial_number is None:
                return
            self._newest_good_read = echo_serial_number
            self._command_lock.observe_echo(echo_serial_number)

    def _log_buffers_held_by_a_dead_helper(self, helper_process_id: int) -> None:
        """
        A command helper whose exit has been collected may have died inside
        its call to LinuxCNC (command_helper: on_helper_killed_in_a_call).
        That call writes the command buffer and reads the status buffer while
        it waits for the echo. If either semaphore reads taken with the dead
        helper as the process of its last operation, it may have died holding
        it (LinuxCNC takes its semaphores without SEM_UNDO): one error line
        says so. Only a log line: a pid can be reused, and the value can
        change between the two reads, so this is no proof, and a false
        "gone" would stop the server of a healthy machine. A status buffer
        that really stays taken is found by the status reads' own check
        (_check_semaphore_holder), which confirms it twice. Never raises.
        """
        held_buffers = []
        for buffer_name, buffer_description in (
            (linuxcnc_instance.COMMAND_BUFFER_NAME, "command"),
            (linuxcnc_instance.STATUS_BUFFER_NAME, "status"),
        ):
            buffer_key = self._buffer_keys.get(buffer_name)
            if buffer_key is None:
                continue
            if linuxcnc_instance.semaphore_value(buffer_key) != 0:
                continue
            if linuxcnc_instance.semaphore_holder(buffer_key) != helper_process_id:
                continue
            held_buffers.append(buffer_description)
        if held_buffers:
            logger.error(
                f"LinuxCNC's {' and '.join(held_buffers)} channel may be blocked: the command "
                f"helper (pid {helper_process_id}) died inside its call to LinuxCNC and was the "
                "last process to take that buffer's semaphore, which reads taken. Restarting "
                "LinuxCNC clears it"
            )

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
            # A LinuxCNC that is starting again can be why: its old segments
            # are removed then, and the shared memory check says so before
            # GetStatus or StreamStatus tries to reconnect to the new one.
            if not self._check_linuxcnc_instance():
                raise StatusUnreadable(STATUS_UNREADABLE_MESSAGE) from None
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
        # The new object is published under the same connection_id, so it
        # must read the same LinuxCNC. One that started again has removed
        # the segments this connection's channels are attached to (the old
        # objects are pinned and stay attached): the shared memory check,
        # two /proc reads, declares it gone instead. Not on Linux, nothing
        # is checked here.
        if not self._check_linuxcnc_instance():
            raise StatusUnreadable(STATUS_UNREADABLE_MESSAGE)
        self._stat = new_stat
        self._consecutive_status_poll_failures = 0
        replacement.end(time.monotonic())
        self._report_echo_to_the_stop_hold()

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

    def _declare_linuxcnc_gone(self, reason: str, holding_the_turn: bool = False) -> None:
        """
        Record that the LinuxCNC this process is attached to is gone.

        What leads here: the status channel failing for good, a status that
        cannot belong to the LinuxCNC that took a command (see
        _send_holding_the_turn), or the shared memory segments this process has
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

        holding_the_turn: the caller holds the turn. Only the reason is set
        there (so every check from then on sees it, a stop's included);
        everything that follows (the listener, waking the streams, ending
        the error delivery) is done by the reporting thread under the state
        lock, so the holder of the turn waits for none of it. Nothing can
        connect meanwhile: a connect does not publish once the reason is set.
        """
        if holding_the_turn:
            if self._set_gone_reason(reason):
                self._start_gone_reporter(reason, declare_under_the_lock=True)
            return
        with self._lock:
            if not self._set_gone_reason(reason):
                return
            self._finish_declaring_gone(reason)
        self._start_gone_reporter(reason, declare_under_the_lock=False)

    def _set_gone_reason(self, reason: str) -> bool:
        """Set the gone reason once; False if it was set already."""
        with self._gone_lock:
            if self._linuxcnc_gone_reason is not None:
                return False
            self._linuxcnc_gone_reason = reason
            return True

    def _finish_declaring_gone(self, reason: str) -> None:
        """What follows the gone reason being set. Caller holds self._lock."""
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
        # Waiting commands look again now and are refused.
        self._command_lock.wake_waiters()

    def _start_gone_reporter(self, reason: str, declare_under_the_lock: bool) -> None:
        """
        The listener may stop the server, closing the helper channel can
        wait for its lock, and _declare_linuxcnc_gone can be called with
        either lock held, so both are done in a thread of its own (and, for
        a holder of the turn that found the state lock taken, the rest of
        the declaration first).
        """
        reporting_thread = threading.Thread(
            target=self._end_the_helper_and_report_gone,
            args=(
                f"the LinuxCNC this server was attached to is gone: {reason}",
                reason if declare_under_the_lock else None,
            ),
            name="linuxcnc-gone-reporter",
            daemon=True,
        )
        try:
            reporting_thread.start()
        except RuntimeError as thread_error:
            # No thread can be started (the interpreter is shutting down);
            # the RPCs still refuse, which is what matters most.
            logger.error(f"Could not report that LinuxCNC is gone: {thread_error}")

    def _a_stop_overtook_this_command(self) -> str | None:
        """
        If a stop has been accepted since the command holding the turn (one
        that is not a stop) arrived, the refusal text: its request, still
        waiting for room in the helper's pipe, gives up, and the stop goes
        next. Lock-free.
        """
        stops_accepted_at_arrival = self._turn_stops_accepted_at_arrival
        if (
            not self._sending_only_a_stop
            and stops_accepted_at_arrival is not None
            and self._command_lock.stop_accepted_since(stops_accepted_at_arrival)
        ):
            if self._messages_begun_in_this_command <= 1:
                return STOP_OVERTOOK_COMMAND_MESSAGE
            return STOP_CUT_COMMAND_MESSAGE
        return None

    def _admit_helper_message(self) -> tuple[str, str | None]:
        """
        The helper channel's admission gate: asked under the channel's lock
        right before each message is handed to a helper, and the only place
        that decides whether it goes out and through which helper.

        A command that is not a stop and that a stop has overtaken since it
        arrived: refused, nothing handed over (the _command property makes
        the same check earlier; this one narrows the gap after that check
        to the write itself, as the request line is built before it is asked). Not gone: through the current helper. Gone and the command only
        stops things: through a helper started after the transition (one
        that predates it may be attached to the LinuxCNC that is gone).
        Gone otherwise: refused, nothing handed over. The gone flag is set
        once, in one assignment under the state lock, and never cleared, so
        reading it here sees the transition as soon as it is declared,
        whether or not the reporting thread has run.
        """
        if not self._sending_only_a_stop:
            # The last look before the message goes out: a stop accepted
            # since this command arrived goes first, whatever this command
            # was doing when it was accepted.
            stops_accepted_at_arrival = self._turn_stops_accepted_at_arrival
            if (
                stops_accepted_at_arrival is not None
                and self._command_lock.stop_accepted_since(stops_accepted_at_arrival)
            ):
                if self._messages_begun_in_this_command <= 1:
                    return REFUSE, STOP_OVERTOOK_COMMAND_MESSAGE
                return REFUSE, STOP_CUT_COMMAND_MESSAGE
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

    def _end_the_helper_and_report_gone(
        self, error_text: str, reason_to_finish_declaring: str | None = None
    ) -> None:
        """
        The thread _declare_linuxcnc_gone starts: finishes the declaration
        under the state lock if its caller could not, closes the command
        helper channel (see _stops_can_be_sent_when_gone), then reports
        through on_unrecoverable. Holds no servicer lock otherwise.
        """
        if reason_to_finish_declaring is not None:
            with self._lock:
                self._finish_declaring_gone(reason_to_finish_declaring)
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

    def _check_linuxcnc_instance(self, holding_the_turn: bool = False) -> bool:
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
        # Taken before the segments are read: a check that passes confirms
        # only a helper that had started before it (see confirm_attachment).
        command_channel = self._command_channel
        helper_being_checked = (
            command_channel.helper_for_an_attachment_check()
            if isinstance(command_channel, HelperCommandChannel) else None
        )
        gone_segments = linuxcnc_instance.gone_linuxcnc_segments(self._linuxcnc_segment_keys)
        if not gone_segments:
            HelperCommandChannel.confirm_attachment(helper_being_checked)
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
            HelperCommandChannel.confirm_attachment(helper_being_checked)
            return True
        self._declare_linuxcnc_gone(
            "shared memory this process has attached was removed ("
            + "; ".join(certain) + ")",
            holding_the_turn=holding_the_turn,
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
                continue
            # After the lock hold: an INI file read deferred by a connect
            # made while the machine was in cycle happens here, the first
            # time this poll finds the machine not in cycle.
            self._refresh_ini_settings_if_due()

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
            except LinuxCNCNotSupported as not_supported:
                logger.error(f"Not connecting: {not_supported}")
                self._report_unrecoverable(str(not_supported), already_logged=True)
                return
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

        Called by an RPC whose poll of LinuxCNC raised. Attempts are
        INITIAL_RECONNECT_INTERVAL apart, doubling, up to
        MAX_RECONNECT_INTERVAL; there is no wait after the last one. The
        waits are on the stop flag, so close() ends them at once.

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
            is_last_attempt = interval * 2 > MAX_RECONNECT_INTERVAL
            retry_text = "not retrying" if is_last_attempt else f"retrying in {interval}s"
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
                    logger.warning(f"Reconnect failed, {retry_text}: {e}")
            else:
                logger.warning(f"LinuxCNC is not reachable, {retry_text}")
            if is_last_attempt:
                break
            # The stop flag, not time.sleep: close() sets it, so a shutdown
            # does not wait out the backoff (up to 8 s) of an RPC in here.
            if self._stop_requested.wait(interval):
                return False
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
            # Read under the lock that a connect holds while it swaps the
            # channel and the generation, so the id is that of the channel
            # the message comes from.
            connection_id = self._connection_identity
            if self._error_channel_replacement.pending:
                return _with_connection_id(self._replace_error_channel(), connection_id)
            try:
                polled = self._error_channel.poll()
            except linuxcnc.error as poll_error:
                if str(poll_error) != ERROR_CHANNEL_INVALID_ERROR:
                    raise
                self._error_channel_replacement.begin(time.monotonic(), str(poll_error))
                return _with_connection_id(self._replace_error_channel(), connection_id)
            if _is_timed_out_error_read(polled):
                self._error_channel_replacement.begin(
                    time.monotonic(), f"the read returned {polled!r}"
                )
                return _with_connection_id(self._replace_error_channel(), connection_id)
            return _with_connection_id(polled, connection_id)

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
        # As for a new status channel (_replace_status_channel): the same
        # connection_id only for the same LinuxCNC. Checked before the first
        # poll, which takes a message from the queue.
        if not self._check_linuxcnc_instance():
            return None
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
            connection_id=buffered_error.connection_id,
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
        status = mapper.map_to_proto(errors=self._recent_errors())
        # The caller holds the state lock, which a connect holds while it
        # swaps the status channel and the generation: this is the id of
        # the connection whose channel was just read.
        status.connection_id = self._connection_identity
        return status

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

        A stop waiting for its turn is still written afterwards, by its own
        RPC thread, through a helper started for it (without the status
        check) if the channel is closed by then. A command that is not a
        stop is refused, and none starts a helper after close().
        """
        # A connect checks this flag and publishes its channels in one lock
        # hold, so from here on no new connect starts.
        self._stop_requested.set()
        # Waiting commands are refused now. A stop waiting for its turn is
        # still written by its own RPC thread, through a helper started for
        # it if the channel has been closed by then.
        self._command_lock.wake_waiters()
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
        """
        Get next command serial number, within 1..MAX_RESPONSE_SERIAL. Its
        own lock, not the state lock: a stop takes its serial here.
        """
        with self._response_serial_lock:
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
        (LinuxCNC 2.9 and newer, which the server requires; a connect checks
        it, see LinuxCNCNotSupported); the helper channel has the same
        member. None only before the first connect.
        """
        return _as_plain_int(getattr(self._command_channel, "serial", None))

    def _newest_echo(self) -> int | None:
        """
        The newest good read's echo serial, or None if there was none. A
        command is checked against it before its send (_status_can_judge);
        no read is made for that, so neither a stop nor a holder of the turn
        waits for one. On one LinuxCNC any echo serial read before a send is
        behind the serial that send gets, so an older read only makes the
        check weaker, never wrong.
        """
        return self._newest_good_read

    def _record_dispatch(self, accept_for_targeted_waits: bool = True) -> int:
        """
        Remember the command just dispatched as the one WaitComplete waits on.

        Call only after LinuxCNC took a message of it, in the same hold of
        the turn, so the serial read here belongs to this command. Takes the
        dispatch lock (callers may hold it already). With
        accept_for_targeted_waits False (the status cannot judge it) the
        serial is not added to _issued_linuxcnc_serials, so a targeted
        WaitComplete refuses it, and its outcome is recorded as unknown, so
        an untargeted one answers RCS_ERROR about it.
        Returns LinuxCNC's serial for the command.
        """
        linuxcnc_serial = self._read_linuxcnc_command_serial()
        with self._dispatch_lock:
            # A command recorded now is the latest; an earlier unknown
            # outcome no longer concerns an untargeted wait. One the status
            # cannot judge has an unknown outcome itself: its serial compared
            # with that status's echo would say nothing true.
            self._latest_outcome_unknown = (
                None if accept_for_targeted_waits else WAIT_OUTCOME_NOT_JUDGED_MESSAGE
            )
            self._latest_dispatch_record = DispatchRecord(linuxcnc_serial=linuxcnc_serial)
            if accept_for_targeted_waits:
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
            # a reconnect cleared the records, with no stop outstanding; see
            # _latest_command_to_wait_on), so there is no command to wait
            # for: report done straight away, whatever the task is doing.
            # This is the server's own rule; linuxcnc's wait_complete() has
            # no such case.
            return linuxcnc.RCS_DONE

        task_is_idle = task_rcs_state in (linuxcnc.RCS_DONE, linuxcnc.RCS_ERROR)
        serials_ahead = _signed_serial_difference(
            echo_serial_number, dispatch_record.linuxcnc_serial
        )
        if serials_ahead > 0:
            # A later command has been echoed. The task state now belongs to
            # that later command, so nothing more can be learned about ours
            # here; ours may even still be running (a move, with an override
            # sent after it). Same rule as linuxcnc's own wait_complete().
            return linuxcnc.RCS_DONE
        if serials_ahead == 0 and task_is_idle:
            return task_rcs_state
        return None  # not picked up yet, or still executing ours

    def _validate_joint_index(
        self, index: int, is_joint: bool = False, for_a_stop: bool | None = None
    ) -> None:
        """
        Validate that a joint or axis index names one that exists.

        No negative index passes: home and unhome handle their own -1 ("all
        joints") before calling this. for_a_stop: see _index_bound.
        """
        bound_name = "joint" if is_joint else "axis"
        max_index = self._index_bound(bound_name, for_a_stop)
        if index == -1 and not is_joint:
            raise ValueError("axis index -1 is not valid")
        if index < 0 or index >= max_index:
            label = "joint" if is_joint else "axis"
            raise ValueError(f"{label} index {index} out of range (0..{max_index - 1})")

    def _index_bound(self, bound_name: str, for_a_stop: bool | None = None) -> int:
        """
        The bound an index is checked against: for a stop the binding's
        fixed array size, otherwise the machine's own count.

        A stop is never checked against a status read: the read can wait for
        the status buffer, and a stop must not. So a jog stop or spindle off
        whose index is within BINDING_INDEX_BOUNDS but names a joint, axis or
        spindle the machine does not have goes to LinuxCNC. Measured on the
        2.9 simulator (3 joints, XYZ, 1 spindle), machine on: a jog stop for
        joint 10 or for axis W is taken in about 28 ms and changes nothing; a
        spindle off for spindle 5 is taken too, and LinuxCNC posts the
        operator error "Attempt to stop non-existent spindle <5>". (In E-stop
        every jog stop and spindle off posts an operator message, for a joint
        or spindle the machine has too.) Negative indices are refused by the
        callers in every case.

        Any other command reads the status before it waits for the turn
        (_read_bounds_before_the_turn), so no holder of the turn reads it;
        this uses those bounds. Called outside the turn (a handler called
        directly), it reads the status itself and raises if it cannot.

        for_a_stop None means "the command holding the turn": a handler's
        check. A stop is also checked before it is accepted, outside the
        turn (_check_stop_before_accepting), which passes True.
        """
        if for_a_stop is None:
            for_a_stop = self._sending_only_a_stop
        if for_a_stop:
            return BINDING_INDEX_BOUNDS[bound_name]
        preparation = self._turn_preparation
        if (
            preparation is not None
            and preparation.bounds is not None
            and self._command_lock.held_by_this_thread()
        ):
            return preparation.bounds[bound_name]
        with self._lock:
            self._poll_status()
            return self._bounds_from_current_status()[bound_name]

    def _bounds_from_current_status(self) -> dict[str, int]:
        """
        The joint, axis and spindle counts the machine has, from self._stat
        as just read. Caller holds self._lock.

        stat.joint always has 16 entries and stat.spindle 8; only the first
        stat.joints and stat.spindles of them are real (see real_entry_count
        in the status mapper for the same rule).
        """
        joint_bound = len(self._stat.joint)
        configured_joint_count = _as_plain_int(getattr(self._stat, 'joints', None))
        if configured_joint_count is not None and 0 < configured_joint_count < joint_bound:
            joint_bound = configured_joint_count
        spindle_bound = len(self._stat.spindle)
        configured_spindle_count = _as_plain_int(getattr(self._stat, 'spindles', None))
        if configured_spindle_count is not None and 0 < configured_spindle_count < spindle_bound:
            spindle_bound = configured_spindle_count
        return {"joint": joint_bound, "axis": len(self._stat.axis), "spindle": spindle_bound}

    def _read_bounds_before_the_turn(
        self, request: linuxcnc_pb2.LinuxCNCCommand
    ) -> dict[str, int] | None:
        """
        The status read a command that is not a stop needs, made before it
        waits for the turn, so that no holder of the turn reads the status
        (a stop waiting for the turn would wait for that read).

        For the commands in COMMANDS_READING_THE_STATUS_FIRST: the bounds
        their handler checks an index against. Raises what the read raised
        (StatusUnreadable included); the command is then refused with
        not_sent, as when its handler's check failed. Home and unhome of all
        joints have no index: they are refused only while the status is
        unreadable, and go out when the read fails in any other way. None
        for every other command.
        """
        command_type = request.WhichOneof("command")
        if command_type not in COMMANDS_READING_THE_STATUS_FIRST:
            return None
        homes_all_joints = (
            command_type in ("home", "unhome")
            and getattr(request, command_type).joint == -1
        )
        with self._lock:
            try:
                self._poll_status()
            except StatusUnreadable:
                raise
            except Exception as read_error:
                if not homes_all_joints:
                    raise
                logger.debug(f"Status read before homing all joints failed: {read_error}")
                return None
            return self._bounds_from_current_status()

    def _refuse_while_status_unreadable(self) -> None:
        """
        Raise StatusUnreadable if LinuxCNC's status cannot be read right now
        (see _poll_status), for a command that has no index to check against
        the status but should not go out unseen: home and unhome of all
        joints. They are not stops, and a client cannot see the machine
        meanwhile. Every other failure of the read is ignored here, so they
        go out as before when the status is broken in another way.

        Under the turn this was done already, before the command waited for
        it (_read_bounds_before_the_turn), and nothing is read again.
        """
        if self._command_lock.held_by_this_thread():
            return
        with self._lock:
            try:
                self._poll_status()
            except StatusUnreadable:
                raise
            except Exception as poll_error:
                logger.debug(f"Status read before homing all joints failed: {poll_error}")

    def _validate_spindle_index(self, index: int, for_a_stop: bool | None = None) -> None:
        """Validate that a spindle index names a spindle the machine has."""
        max_index = self._index_bound("spindle", for_a_stop)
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
        linuxcnc_serial (unset if nothing was dispatched, or a stop was
        answered before its call returned).
        It identifies the command handed to LinuxCNC; it does not prove the
        task received it. LinuxCNC's send normally returns once the task has
        echoed the serial, but it gives up after about 5 seconds without an
        error if the task does not answer. WaitComplete (which can be given
        that value to wait on this command's serial) or the status confirms
        receipt and completion.

        A command LinuxCNC did not take is refused. When the write to
        LinuxCNC's command channel fails, the bindings return normally and
        leave command.serial at the previous command's value. If LinuxCNC
        took none of the command's messages (counted through the helper,
        see _linuxcnc_took_a_message) the answer is RCS_ERROR with no
        linuxcnc_serial, and nothing is recorded as dispatched.

        The check sees only "no message was taken at all". A handler
        that sends several messages (coolant, set_limit, override_config,
        program_options, and program open, which LinuxCNC sends as a close
        followed by the open) is answered RCS_DONE if at least one message
        was taken, and linuxcnc_serial is then the serial of the last
        message LinuxCNC took, which need not be the last one sent.

        acknowledged says whether a good status read made after the send
        returned showed the command's serial echoed (see _task_has_echoed;
        for a stop, the watcher's reads); not_sent is true when it is
        certain that nothing was written to LinuxCNC (see
        _nothing_was_written). Neither changes what the status means.

        Once the LinuxCNC the server is attached to has been found gone,
        every command is answered UNAVAILABLE, except, with the command
        helper, one that only stops things. That is sent through a helper
        started for it (see _stops_can_be_sent_when_gone): it reaches the
        LinuxCNC that is running now, or fails with not_sent if none is.
        Its linuxcnc_serial is not accepted by a targeted WaitComplete and
        acknowledged stays unset, because the status is not that LinuxCNC's.

        Stops first (see command_scheduler and _send_stop): a command that
        only stops things takes the next turn, and a command it overtook
        is refused with not_sent. A stop is written by this RPC's thread and
        answered when its LinuxCNC call has returned, like any command;
        while one written has not been seen taken, the other commands are
        held and then refused.
        """
        # The first thing done, before anything that can wait: a stop
        # accepted after this read overtakes this command, one accepted
        # before it does not.
        stops_accepted_at_arrival = self._command_lock.stops_accepted
        arrival_time = time.monotonic()
        if _only_stops_things(request):
            try:
                return self._send_stop(request, context)
            finally:
                # _send_stop gives the turn back on every way out; this is
                # the last look, should an exception have cut that short.
                self._command_lock.release_if_owned()
        if not self._enter_command_limit():
            serial = request.serial or self._next_serial()
            logger.warning(
                f"Command not sent: {request.WhichOneof('command')} "
                f"({TOO_MANY_COMMANDS_MESSAGE})"
            )
            return self._not_sent_response(serial, TOO_MANY_COMMANDS_MESSAGE)
        try:
            return self._send_command_that_is_not_a_stop(
                request, context, stops_accepted_at_arrival, arrival_time
            )
        finally:
            self._leave_command_limit()

    def _enter_command_limit(self) -> bool:
        """Count one more command that is not a stop; False if over the limit."""
        with self._commands_in_progress_lock:
            if (
                self._max_concurrent_commands is not None
                and self._commands_in_progress >= self._max_concurrent_commands
            ):
                return False
            self._commands_in_progress += 1
            return True

    def _leave_command_limit(self) -> None:
        with self._commands_in_progress_lock:
            self._commands_in_progress -= 1

    def _send_command_that_is_not_a_stop(
        self,
        request: linuxcnc_pb2.LinuxCNCCommand,
        context: grpc.ServicerContext,
        stops_accepted_at_arrival: int,
        arrival_time: float,
    ) -> linuxcnc_pb2.CommandResponse:
        """
        SendCommand for everything _only_stops_things does not accept.

        Everything that can take time is done before the command waits for
        the turn (_prepare_before_the_turn): starting a command helper, the
        status read for an index check, resolving a program's path. If the
        turn, once taken, finds what was prepared out of date (a reconnect
        changed the connection, or the helper died meanwhile), the command
        gives the turn back, prepares again and waits for a new turn, so a
        stop that arrived meanwhile goes first (and then refuses it). After
        MAX_TURN_ATTEMPTS it is refused, not sent.
        """
        if self._abort_if_disconnected(context):
            return
        serial = request.serial or self._next_serial()
        command_type = request.WhichOneof("command")
        logger.debug(f"SendCommand: {command_type} (serial={serial})")

        handler = self._command_handlers.get(command_type)
        if handler is None:
            logger.error(f"No handler for command type: {command_type}")
            return self._not_sent_response(serial, f"Unknown command type: {command_type}")
        try:
            looked_again_after_a_hold_refusal = False
            for _ in range(MAX_TURN_ATTEMPTS):
                refusal, preparation = self._prepare_before_the_turn(
                    request, context, stops_accepted_at_arrival, arrival_time
                )
                if refusal is None:
                    refusal = self._command_lock.wait_for_command_turn(
                        stops_accepted_at_arrival,
                        arrival_time,
                        lambda: self._reason_not_to_send(request, context),
                        LOCK_ACQUIRE_SLICE,
                    )
                    if (
                        refusal in (STOP_NOT_TAKEN_MESSAGE, STOP_LOST_MESSAGE)
                        and not looked_again_after_a_hold_refusal
                    ):
                        # The hold was published while this command waited
                        # for its turn, with nobody reading the status since:
                        # prepare again, which reads it before it refuses.
                        looked_again_after_a_hold_refusal = True
                        continue
                if refusal is not None:
                    logger.warning(f"Command not sent: {command_type} ({refusal})")
                    return self._not_sent_response(serial, refusal)
                # The turn is ours from here. _send_holding_the_turn gives it
                # back; the finally covers every statement before it does.
                try:
                    if not self._preparation_still_holds(preparation):
                        # What was prepared is not good any more: give the
                        # turn back (below) and prepare again, off the turn.
                        continue
                    self._turn_stops_accepted_at_arrival = stops_accepted_at_arrival
                    self._turn_preparation = preparation
                    response, serial_to_acknowledge, dispatch_generation = (
                        self._send_holding_the_turn(
                            request, context, serial, command_type, handler
                        )
                    )
                finally:
                    # Only while the turn is still ours: once it has passed
                    # (the normal way out), these fields are the next
                    # holder's, and clearing them would take its stop check
                    # and its preparation away.
                    if self._command_lock.held_by_this_thread():
                        self._turn_stops_accepted_at_arrival = None
                        self._turn_preparation = None
                        self._command_lock.release_if_owned()
                if serial_to_acknowledge is not None:
                    # Read after the turn was given back, so a stop behind
                    # this command does not wait for the read. The command
                    # is dispatched and recorded; this last look at the
                    # status cannot change that.
                    acknowledged = self._task_has_echoed(
                        serial_to_acknowledge, dispatch_generation
                    )
                    if acknowledged is not None:
                        response.acknowledged = acknowledged
                    if acknowledged is False:
                        logger.warning(
                            f"LinuxCNC's task has not taken the command: {command_type} "
                            f"(serial {serial_to_acknowledge}). It stays in LinuxCNC's queue "
                            "and runs when the task answers again, as long as that "
                            "LinuxCNC is still running"
                        )
                return response
            logger.warning(f"Command not sent: {command_type} ({PREPARATION_KEPT_FAILING_MESSAGE})")
            return self._not_sent_response(serial, PREPARATION_KEPT_FAILING_MESSAGE)
        except Exception as e:
            # Nothing is known here about what reached LinuxCNC, so not_sent
            # stays unset.
            logger.error(f"Command failed: {e}")
            return linuxcnc_pb2.CommandResponse(
                serial=serial,
                status=linuxcnc_pb2.RCS_ERROR,
                error_message=str(e)
            )

    def _prepare_before_the_turn(
        self,
        request: linuxcnc_pb2.LinuxCNCCommand,
        context: grpc.ServicerContext,
        stops_accepted_at_arrival: int,
        arrival_time: float,
    ) -> "tuple[str | None, _Preparation | None]":
        """
        What a command that is not a stop does before it waits for the turn:
        (the refusal text or None, the preparation). Holds no turn, so a
        stop never waits for any of it.

        The hold is waited out first (_wait_out_the_hold). Then a dead
        command helper is replaced (with its status check), the commands of
        COMMANDS_READING_THE_STATUS_FIRST read the bounds their handler
        checks an index against, and program open resolves its file name.
        The connection generation is taken first, so the turn can tell
        whether a reconnect came in between.
        """
        refusal = self._wait_out_the_hold(
            request, context, stops_accepted_at_arrival, arrival_time
        )
        if refusal is not None:
            return refusal, None
        connection_generation = self._connection_generation
        command_channel = self._command_channel
        if isinstance(command_channel, HelperCommandChannel):
            try:
                command_channel.restart_if_lost(raise_on_failure=True)
            except CommandNotHandedOver as start_error:
                # No helper, so nothing can be sent.
                return str(start_error), None
        command_type = request.WhichOneof("command")
        try:
            bounds = self._read_bounds_before_the_turn(request)
            program_path = None
            if command_type == "program" and request.program.WhichOneof("command") == "open":
                program_path = str(self._validate_nc_path(request.program.open))
        except Exception as preparation_error:
            # As when the handler's own check fails: nothing was sent.
            return str(preparation_error), None
        return None, _Preparation(bounds, program_path, connection_generation)

    def _wait_out_the_hold(
        self,
        request: linuxcnc_pb2.LinuxCNCCommand,
        context: grpc.ServicerContext,
        stops_accepted_at_arrival: int,
        arrival_time: float,
    ) -> str | None:
        """
        While a written stop has not been seen taken, wait for it, at most
        STOP_HOLD_WAIT from this command's arrival (see command_scheduler),
        reading the status every STOP_TAKEN_POLL_INTERVAL: a good read whose
        echo has reached the stop ends the hold. No turn is held, so a stop
        never waits for these reads. A command refused for the hold reads
        once first (the task may have taken the stop long ago with nobody
        reading since). Returns the refusal text, or None once nothing holds
        the command back. A read that fails is no evidence: the hold stays.
        """
        made_a_read = False
        while True:
            refusal = self._command_lock.hold_refusal(stops_accepted_at_arrival, arrival_time)
            if refusal in (STOP_NOT_TAKEN_MESSAGE, STOP_LOST_MESSAGE) and not made_a_read:
                # Refused for the hold, possibly at once: one read first, or
                # a hold that the task has long since ended would never be
                # seen to end while no client reads the status.
                self._read_status_for_the_hold()
                made_a_read = True
                continue
            if refusal is None:
                refusal = self._reason_not_to_send(request, context)
            if refusal is not None or not self._command_lock.hold_is_active:
                return refusal
            self._read_status_for_the_hold()
            made_a_read = True
            if not self._command_lock.hold_is_active:
                continue
            self._command_lock.wait_for_change(STOP_TAKEN_POLL_INTERVAL)

    def _read_status_for_the_hold(self) -> None:
        """
        One status read; a good one reports the echo to the hold
        (_poll_status). The state lock is waited for at most
        HOLD_READ_LOCK_TIMEOUT: a read that cannot be made is no evidence,
        and the hold stays.
        """
        if not self._lock.acquire(timeout=HOLD_READ_LOCK_TIMEOUT):
            return
        try:
            self._poll_status()
        except Exception as poll_error:
            logger.debug(f"Status read while a stop is held failed: {poll_error}")
        finally:
            self._lock.release()

    def _preparation_still_holds(self, preparation: "_Preparation") -> bool:
        """
        With the turn held: whether what was prepared is still good (the
        same connection, and a running helper). Takes no lock and makes no
        call into LinuxCNC.
        """
        if preparation.connection_generation != self._connection_generation:
            return False
        command_channel = self._command_channel
        if isinstance(command_channel, HelperCommandChannel):
            return command_channel.has_running_helper()
        return True

    @staticmethod
    def _not_sent_response(serial: int, error_message: str) -> linuxcnc_pb2.CommandResponse:
        """RCS_ERROR for a command of which certainly nothing went to LinuxCNC."""
        return linuxcnc_pb2.CommandResponse(
            serial=serial,
            status=linuxcnc_pb2.RCS_ERROR,
            error_message=error_message,
            not_sent=True,
        )

    # -------------------------------------------------------------------------
    # Stops
    # -------------------------------------------------------------------------

    def _send_stop(
        self,
        request: linuxcnc_pb2.LinuxCNCCommand,
        context: grpc.ServicerContext,
    ) -> linuxcnc_pb2.CommandResponse:
        """
        SendCommand for a command that only stops things: written by this
        RPC's thread, like any command, but it takes the next turn, ahead of
        every command still waiting (see command_scheduler.take_stop_turn).

        Nothing on its way to LinuxCNC waits for the state lock or reads the
        status: the connection check reads two flags, the response serial
        has a lock of its own, the index is checked against the binding's
        fixed bounds, and a helper started for it skips the status check.
        Once it waits for its turn it is written whatever its client does:
        a stop late is safe, a stop dropped is not. Answered when its
        LinuxCNC call has returned, as any command is.
        """
        if self._abort_if_disconnected(
            context, allow_when_linuxcnc_is_gone=self._stops_can_be_sent_when_gone()
        ):
            return
        serial = request.serial or self._next_serial()
        command_type = request.WhichOneof("command")
        logger.debug(f"SendCommand: {command_type} (serial={serial}), a stop")
        try:
            # Before the stop is accepted: an accepted stop refuses the
            # commands waiting at that moment, and one that cannot be sent
            # must not do that.
            self._check_stop_before_accepting(request)
        except Exception as check_error:
            logger.error(f"Command not sent: {command_type} ({check_error})")
            return self._not_sent_response(serial, str(check_error))
        handler = self._command_handlers[command_type]
        try:
            self._command_lock.take_stop_turn(stop_rank(request))
            # The turn is ours from here; _send_holding_the_turn gives it back.
            response, serial_to_acknowledge, dispatch_generation = self._send_holding_the_turn(
                request, SERVER_OWNED_SEND, serial, command_type, handler, for_a_stop=True
            )
        finally:
            self._command_lock.release_if_owned()
        if serial_to_acknowledge is not None:
            # After the turn has passed, as for any command.
            # Only if the state lock is free: a stop's RPC must not hold its
            # command thread waiting for a read (the hold is recorded already).
            acknowledged = self._task_has_echoed(
                serial_to_acknowledge, dispatch_generation, wait_for_the_lock=False
            )
            if acknowledged is not None:
                response.acknowledged = acknowledged
            if acknowledged is False:
                logger.warning(
                    f"LinuxCNC's task has not taken the stop {command_type} (serial "
                    f"{serial_to_acknowledge}); other commands are held until it has"
                )
        return response

    def _check_stop_before_accepting(self, request: linuxcnc_pb2.LinuxCNCCommand) -> None:
        """
        The checks a stop's handler makes before it sends, made beforehand.

        Only jog stop and spindle off have something to check (the index,
        against the binding's fixed bounds, see _index_bound); E-stop,
        machine off, abort and pause have nothing. Raises ValueError like
        the handler would. The handler checks again when the stop's turn
        comes.
        """
        command_type = request.WhichOneof("command")
        if command_type == "jog":
            self._validate_joint_index(
                request.jog.index, request.jog.is_joint, for_a_stop=True
            )
        elif command_type == "spindle":
            self._validate_spindle_index(request.spindle.spindle, for_a_stop=True)

    # -------------------------------------------------------------------------
    # Sending, with the turn held
    # -------------------------------------------------------------------------

    def _send_holding_the_turn(
        self,
        request: linuxcnc_pb2.LinuxCNCCommand,
        context,
        serial: int,
        command_type: str,
        handler: Callable[[linuxcnc_pb2.LinuxCNCCommand], None],
        for_a_stop: bool = False,
    ) -> tuple[linuxcnc_pb2.CommandResponse, int | None, int]:
        """
        Send one command and build the response; the caller holds the turn,
        and it is given back here on every way out.

        Returns the response, the serial whose echo the caller checks after
        the turn has passed (None for none), and the connection generation
        it was sent on. The turn is held for the whole command, and nothing
        here reads the status or takes the state lock. A command that is not
        a stop starts no helper here either: that was done before the turn
        (_prepare_before_the_turn). What a stop behind it can still wait for
        is the binding call of a message already written: until LinuxCNC's
        task echoes it, or 5 s (twice for program open, which LinuxCNC
        sends as two messages).

        for_a_stop: the command only stops things. Its helper, if one has to
        be started, skips the status check; it makes no shared memory check
        and declares nothing (it only reads the gone flag); and what became
        of it is recorded in the stop hold before the turn passes
        (_record_stop_in_the_hold), also if this ends in an exception.
        """
        command_channel = self._command_channel
        dispatch_generation = self._connection_generation
        self._sending_only_a_stop = for_a_stop
        self._messages_begun_in_this_command = 0
        if for_a_stop:
            self._turn_stops_accepted_at_arrival = None
            self._turn_preparation = None
        stop_recorded = False
        response = None
        try:
            try:
                if isinstance(command_channel, HelperCommandChannel):
                    # Starts nothing for a command that is not a stop; for a
                    # stop, one without the status check if none runs.
                    command_channel.begin_command(for_a_stop=for_a_stop)
            except Exception as preparation_error:
                # No handler has run, so nothing was sent.
                logger.error(f"Command not sent: {command_type} ({preparation_error})")
                return self._not_sent_response(serial, str(preparation_error)), None, dispatch_generation
            echo_serial_before_dispatch = self._newest_echo()
            linuxcnc_serial_before_dispatch = self._read_linuxcnc_command_serial()
            if not for_a_stop:
                # Every command that is not a stop looks at the shared memory
                # segments first (two small /proc reads): a command must not
                # be written into the queue of a LinuxCNC that has gone away.
                self._check_linuxcnc_instance(holding_the_turn=True)
            # Asked again here, with the turn held and as the last step
            # before the handler: the answer may have changed while the
            # command waited for its turn.
            reason_not_to_send = self._reason_not_to_send(request, context)
            if reason_not_to_send is None and self._turn_stops_accepted_at_arrival is not None:
                if self._command_lock.stop_accepted_since(self._turn_stops_accepted_at_arrival):
                    reason_not_to_send = STOP_OVERTOOK_COMMAND_MESSAGE
            if reason_not_to_send is not None:
                logger.warning(f"Command not sent: {command_type} ({reason_not_to_send})")
                return self._not_sent_response(serial, reason_not_to_send), None, dispatch_generation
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
                    # an earlier one went out, or a stop cut the command
                    # short, LinuxCNC has still been given something new to
                    # do, and that is what WaitComplete must wait on from
                    # now on.
                    status_can_judge = self._status_can_judge(
                        command_type,
                        echo_serial_before_dispatch,
                        linuxcnc_serial_after_failure,
                        may_declare_gone=not for_a_stop,
                    )
                    self._record_dispatch(accept_for_targeted_waits=status_can_judge)
                    if for_a_stop:
                        self._command_lock.stop_written(
                            linuxcnc_serial_after_failure if status_can_judge else None,
                            taken=False,
                        )
                        stop_recorded = True
                # Otherwise the previous record stays. A command lost with its
                # helper leaves its outcome unknown: an untargeted WaitComplete
                # that follows it answers RCS_ERROR saying so, not RCS_DONE
                # about the command before it.
                if (
                    isinstance(command_channel, HelperCommandChannel)
                    and command_channel.helper_was_lost
                ):
                    with self._dispatch_lock:
                        self._latest_outcome_unknown = WAIT_COMMAND_LOST_MESSAGE
                if for_a_stop and not response.not_sent and not stop_recorded:
                    # It may be in LinuxCNC's queue: it holds as lost.
                    self._command_lock.stop_lost()
                    stop_recorded = True
                self._finish_outstanding_dispatch()
                return response, None, dispatch_generation
            linuxcnc_serial_after_dispatch = self._read_linuxcnc_command_serial()
            if not self._linuxcnc_took_a_message(
                command_channel,
                linuxcnc_serial_before_dispatch,
                linuxcnc_serial_after_dispatch,
            ):
                # LinuxCNC's send returns without raising when its write
                # fails, and command.serial is then still the previous
                # command's. Publishing or recording it would make a wait
                # report on that other command.
                logger.error(
                    f"Command not accepted by LinuxCNC: {command_type} "
                    f"(no message taken; command serial {linuxcnc_serial_after_dispatch})"
                )
                # Not written: a stop holds nothing.
                stop_recorded = True
                self._finish_outstanding_dispatch()
                return (
                    self._not_sent_response(serial, COMMAND_NOT_ACCEPTED_MESSAGE),
                    None,
                    dispatch_generation,
                )
            status_can_judge = self._status_can_judge(
                command_type,
                echo_serial_before_dispatch,
                linuxcnc_serial_after_dispatch,
                may_declare_gone=not for_a_stop,
            )
            linuxcnc_serial = self._record_dispatch(accept_for_targeted_waits=status_can_judge)
            if for_a_stop:
                # Before the turn passes. Taken or not is seen by the read
                # after it (_task_has_echoed), which reports the echo here.
                self._command_lock.stop_written(
                    linuxcnc_serial if status_can_judge else None, taken=False
                )
                stop_recorded = True
            self._finish_outstanding_dispatch()
            response = linuxcnc_pb2.CommandResponse(
                serial=serial,
                status=linuxcnc_pb2.RCS_DONE,
                error_message="",
                linuxcnc_serial=linuxcnc_serial,
                # The connection whose command channel took the command (the
                # channel and the generation were read together with the
                # turn held, and a connect needs the turn to change them).
                # Empty when the status cannot judge the serial (another
                # LinuxCNC's status, or a stop sent after LinuxCNC was found
                # gone, which reached whatever LinuxCNC runs now), and for a
                # stop written by a helper started for it without the status
                # check, or by a checked helper no shared memory check has
                # confirmed yet (one restart_if_lost started after LinuxCNC
                # was restarted, before anything noticed): such a helper
                # opened whatever LinuxCNC runs now. A command that is not a
                # stop makes that check itself before its handler.
                connection_id=(
                    self._connection_id_for(dispatch_generation)
                    if status_can_judge and not self._sent_through_an_unverified_helper(
                        command_channel
                    )
                    else ""
                ),
            )
            serial_to_acknowledge = linuxcnc_serial if status_can_judge else None
            return response, serial_to_acknowledge, dispatch_generation
        finally:
            self._turn_stops_accepted_at_arrival = None
            self._turn_preparation = None
            try:
                if for_a_stop and not stop_recorded and self._messages_begun_in_this_command:
                    # Something escaped after the stop's message may have
                    # gone out: what became of it is not known, so it holds.
                    self._command_lock.stop_lost()
            except Exception:
                logger.exception("Recording a stop in the hold failed")
            detached_stop_helper = None
            try:
                try:
                    # Normally done already; this covers an exception that
                    # escaped the bookkeeping, so the marker never stays.
                    self._finish_outstanding_dispatch()
                    if for_a_stop and isinstance(command_channel, HelperCommandChannel):
                        # Taken off the channel while the turn is still this
                        # stop's, so nothing after it is given that helper.
                        detached_stop_helper = command_channel.detach_helper_started_for_a_stop()
                except Exception:
                    logger.exception("Clearing the outstanding command failed")
                finally:
                    self._command_lock.release_if_owned()
            finally:
                # Also when the release raised: the channel no longer refers
                # to a detached helper, so nothing else would ever end it.
                # Outside the turn, so a command queued behind this one (a
                # stop, say) does not wait for it. After a stop, a helper
                # started for it without the status check is ended; after
                # any other command, a helper lost with it is replaced.
                if isinstance(command_channel, HelperCommandChannel):
                    try:
                        if for_a_stop:
                            HelperCommandChannel.reap_detached_helper(detached_stop_helper)
                        else:
                            command_channel.restart_if_lost()
                    except Exception:
                        logger.exception("Looking after the command helper failed")

    def _status_can_judge(
        self,
        command_type: str,
        echo_serial_before_dispatch: int | None,
        linuxcnc_serial: int,
        may_declare_gone: bool = True,
    ) -> bool:
        """
        Whether this server's status can say anything about a command LinuxCNC
        just took with linuxcnc_serial. Caller holds the turn (and no lock:
        finding LinuxCNC gone here must not wait for the state lock).

        LinuxCNC hands out command serials from one counter for all its
        clients, and its task echoes them in the order they were written.
        So on one LinuxCNC any echo serial read before a send is behind the
        serial that send gets. If the echo serial read before (the newest
        good read, see _newest_echo) was already at or past the new serial
        (a signed 32-bit difference, so a counter that wrapped compares
        right), the status this server reads is not that of the LinuxCNC
        that took the command. Measured: a server that kept the status of a
        LinuxCNC that had been restarted read echo 9 while a new helper got
        serials 1, 2 and 3 from the new LinuxCNC. Then LinuxCNC is declared
        gone, and False keeps the serial from a targeted WaitComplete and
        acknowledged unset. Also False once LinuxCNC is gone (a stop sent
        then). True when there is nothing to compare. With may_declare_gone
        False (a stop's path) nothing is declared: the answer is only False,
        and finding LinuxCNC gone is left to the instance watch thread and
        to the commands that are not stops.
        """
        if self._linuxcnc_gone_reason is not None:
            return False
        if echo_serial_before_dispatch is None:
            return True
        if _signed_serial_difference(echo_serial_before_dispatch, linuxcnc_serial) < 0:
            return True
        logger.error(
            f"LinuxCNC took {command_type} with serial {linuxcnc_serial}, but the status "
            f"this server reads had already echoed serial {echo_serial_before_dispatch} "
            "before the send. On one LinuxCNC that cannot happen: the status belongs to "
            "another LinuxCNC than the one that took the command"
        )
        if not may_declare_gone:
            return False
        self._declare_linuxcnc_gone(
            f"the status had echoed serial {echo_serial_before_dispatch} before a send "
            f"that LinuxCNC gave serial {linuxcnc_serial}",
            holding_the_turn=True,
        )
        return False

    def _begin_outstanding_dispatch(self) -> None:
        """Mark the command about to be sent as outstanding (see __init__)."""
        with self._dispatch_lock:
            self._outstanding_dispatch = _DispatchInProgress()

    def _finish_outstanding_dispatch(self) -> None:
        """
        Finish the outstanding command, after its dispatch record (if any)
        has been made: a WaitComplete holding it then reads the latest
        record and unknown outcome as they were at this moment. Does nothing
        if there is no outstanding command.
        """
        with self._dispatch_lock:
            outstanding = self._outstanding_dispatch
            if outstanding is None:
                return
            outstanding.dispatch_record = self._latest_dispatch_record
            outstanding.outcome_unknown_text = self._latest_outcome_unknown
            outstanding.finished = True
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
        the helper, or LinuxCNC took none of the command's messages
        (_linuxcnc_took_a_message). False means "not known", not "something
        was written". Caller holds the turn.
        """
        if not self._handler_reached_command_channel:
            return True
        if self._messages_begun_in_this_command == 0:
            # Refused at the channel before its first message (LinuxCNC gone,
            # or a stop overtook it): no binding call was made.
            return True
        if isinstance(command_channel, HelperCommandChannel):
            if command_channel.helper_was_lost:
                # The helper went away holding a request; what it had done
                # with it by then is not known.
                return False
            if command_channel.requests_handed_over == 0:
                return True
        return not self._linuxcnc_took_a_message(
            command_channel, linuxcnc_serial_before, linuxcnc_serial_after
        )

    @staticmethod
    def _linuxcnc_took_a_message(
        command_channel,
        linuxcnc_serial_before: int | None,
        linuxcnc_serial_after: int | None,
    ) -> bool:
        """
        Whether LinuxCNC took at least one message of the current command.

        Through the helper the messages are counted (messages_taken),
        because the serial before and after need not differ: a helper
        started during the command, after a restart of LinuxCNC, can be
        given the very serial the channel had before (LinuxCNC counts from
        the start again). In this process there is one command object,
        whose serial moves exactly when LinuxCNC takes a write, so before
        and after are compared. Caller holds the turn.
        """
        if isinstance(command_channel, HelperCommandChannel):
            return command_channel.messages_taken > 0
        return linuxcnc_serial_after != linuxcnc_serial_before

    def _task_has_echoed(
        self, linuxcnc_serial: int, dispatch_generation: int, wait_for_the_lock: bool = True
    ) -> bool | None:
        """
        Whether LinuxCNC's task has taken the command with this serial.

        One status poll, made after the send returned and the turn passed.
        LinuxCNC's send returns either when the task has echoed the serial
        or after giving up on it, so an echo serial still behind means the
        task is not answering. Returns None if the status cannot be read
        (a failure here must not turn a dispatched command into an error),
        and if the connection is no longer the one the command was sent on
        (dispatch_generation): another connection's echo says nothing about
        it. With wait_for_the_lock False (a stop's RPC, which must not keep
        its command thread waiting on a status read: other stops need the
        threads) the state lock is only tried for, and None is returned if
        it is taken.
        """
        if not self._lock.acquire(blocking=wait_for_the_lock):
            return None
        try:
            # In the same lock hold as the read.
            if (
                self._linuxcnc_gone_reason is not None
                or self._connection_generation != dispatch_generation
            ):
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
        finally:
            self._lock.release()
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
            preparation = self._turn_preparation
            if (
                preparation is not None
                and preparation.program_path is not None
                and self._command_lock.held_by_this_thread()
            ):
                # Resolved before the turn (_prepare_before_the_turn).
                resolved = preparation.program_path
            else:
                resolved = str(self._validate_nc_path(p.open))
            self._command.program_open(resolved)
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
        dispatched has finished, or the timeout expires. The state lock is
        held only for each individual poll and released while sleeping, so
        other RPCs (an estop in particular) are never blocked behind a wait.

        request.serial is ignored, as it always has been: the wait is on the
        latest command dispatched when the call arrives, and the serial is
        only echoed back in the response. A command whose messages are being
        sent when the call arrives counts as that latest command: the wait
        goes on until its send is over and then applies the rules below to
        what it left (RCS_EXEC at the timeout if the send outlasts it); a
        stop is such a command like any other. If there is no command
        (nothing sent since connecting) and no stop is held, it returns
        RCS_DONE at once, without reading the status. A command sent during the
        wait is not followed: once LinuxCNC has moved past the awaited one,
        the answer is RCS_DONE.

        If the latest command's outcome is unknown (lost with its helper,
        sent to a LinuxCNC whose status this server cannot judge it by, or
        a reconnect while stops were held, after which the new connection
        does not know the latest command), the answer is RCS_ERROR saying so, not a report
        on the command before it. That lasts until a later command has been
        dispatched and recorded; a later stop that was refused or not
        written leaves it.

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
        # Every wait for the state lock below gives up at the deadline or
        # when the client has gone, so a wait cannot overrun its timeout, or
        # outlive its client, behind another RPC that holds the lock. Either
        # way the answer is the one for a timeout (RCS_EXEC).

        # Same check as _abort_if_disconnected: two flags, no lock.
        if self._linuxcnc_gone_reason is not None:
            self._abort_linuxcnc_gone(context)
            return
        if not self._connected:
            self._abort_not_connected(context)
            return
        logger.debug(f"WaitComplete called - serial={request.serial}, timeout={timeout}")

        try:
            waits_on_requested_serial = request.HasField("linuxcnc_serial")
            with self._dispatch_lock:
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
                if waits_on_requested_serial:
                    awaited = (
                        "record", DispatchRecord(linuxcnc_serial=request.linuxcnc_serial)
                    )
                else:
                    awaited = self._latest_command_to_wait_on()
                resolved_connection_generation = self._connection_generation

            result = None
            while True:
                if self._linuxcnc_gone_reason is not None:
                    # Found during the wait. The status says nothing about
                    # any command any more (an echo serial that belongs to
                    # another LinuxCNC can be past the awaited serial), so no
                    # answer is made from it.
                    return self._linuxcnc_gone_during_wait_response(request)
                with self._dispatch_lock:
                    if self._connection_generation != resolved_connection_generation:
                        if waits_on_requested_serial:
                            # The caller named a serial from the old
                            # connection. LinuxCNC may have restarted and
                            # begun counting again, so comparing it with the
                            # new echo serial could report on the wrong
                            # command. Say so instead of guessing.
                            return self._reconnected_during_wait_response(request)
                        # Reconnected while we were waiting: what we took
                        # belongs to the old command channel. Wait on the
                        # latest command sent since, if any.
                        awaited = self._latest_command_to_wait_on()
                        resolved_connection_generation = self._connection_generation
                    awaited = self._resolve_wait_target(awaited)
                if awaited[0] == "unknown":
                    return self._outcome_unknown_response(request, awaited[1])
                if awaited == ("record", None):
                    # Rule 1: no record, nothing being sent and no stop held
                    # (_latest_command_to_wait_on gives an unknown outcome
                    # for a missing record while the hold is active, and a
                    # stop that was written leaves a record). There
                    # is no command of ours to wait for, so the answer is
                    # RCS_DONE without reading the status: a read that
                    # fails, or a status that cannot be read, says nothing
                    # about a command that does not exist. The gone flag is
                    # checked again first, as before any answer made in the
                    # loop: set after the check at the top of this pass (a
                    # holder of the turn sets it without any lock this wait
                    # takes), it means the outcome is not known, not done.
                    if self._linuxcnc_gone_reason is not None:
                        return self._linuxcnc_gone_during_wait_response(request)
                    result = linuxcnc.RCS_DONE
                    break

                status_was_read = False
                if awaited[0] == "record":
                    if not self._acquire_lock_until(deadline, context):
                        break
                    try:
                        if self._linuxcnc_gone_reason is not None:
                            return self._linuxcnc_gone_during_wait_response(request)
                        if self._connection_generation == resolved_connection_generation:
                            try:
                                self._poll_status()
                            except StatusUnreadable:
                                if self._linuxcnc_gone_reason is not None:
                                    # A replacement channel found LinuxCNC
                                    # gone: the outcome is not known, and that
                                    # is the answer, not RCS_EXEC.
                                    return self._linuxcnc_gone_during_wait_response(request)
                                # LinuxCNC's task holds the status buffer and
                                # is not running. No answer is made from a
                                # status that cannot be read; the wait goes on
                                # with the same command, and ends at its
                                # timeout (RCS_EXEC) if the status stays
                                # unreadable that long.
                                pass
                            else:
                                if self._linuxcnc_gone_reason is not None:
                                    # Set during the read (a holder of the
                                    # turn sets it without the state lock):
                                    # this status says nothing any more.
                                    return self._linuxcnc_gone_during_wait_response(request)
                                echo_serial_number = self._stat.echo_serial_number
                                task_rcs_state = self._stat.state
                                status_was_read = True
                    finally:
                        self._lock.release()

                if status_was_read:
                    result = self._completion_state(
                        awaited[1], echo_serial_number, task_rcs_state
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

    def _latest_command_to_wait_on(self) -> tuple:
        """
        What an untargeted WaitComplete waits on, taken in one hold of the
        dispatch lock (the caller holds it): the command being sent (a stop
        or any other); else the latest command's unknown outcome; else its
        record. The command being sent finishes under this lock, so this
        sees either it or what it left.
        """
        if self._outstanding_dispatch is not None:
            return ("dispatch", self._outstanding_dispatch)
        if self._latest_outcome_unknown is not None:
            return ("unknown", self._latest_outcome_unknown)
        if self._latest_dispatch_record is None and self._command_lock.hold_is_active:
            # Only a reconnect clears the record while stops are held (each
            # stop written makes one, and one lost leaves an unknown
            # outcome): the same LinuxCNC, seen through new channels,
            # whose latest command is not known to this connection. "Nothing
            # sent, so done" would not be true.
            return ("unknown", WAIT_CONNECTION_CHANGED_MESSAGE)
        return ("record", self._latest_dispatch_record)

    @staticmethod
    def _resolve_wait_target(awaited: tuple) -> tuple:
        """
        Turn what a wait holds into a record (or an unknown outcome) once
        the commands it waits for have finished. Caller holds the dispatch
        lock. Unchanged while they have not.
        """
        kind, target = awaited
        if kind == "dispatch":
            if not target.finished:
                return awaited
            dispatch_record = target.dispatch_record
            unknown_text = target.outcome_unknown_text
        else:
            return awaited
        if unknown_text is not None:
            return ("unknown", unknown_text)
        return ("record", dispatch_record)

    @staticmethod
    def _linuxcnc_gone_during_wait_response(
        request: linuxcnc_pb2.WaitCompleteRequest,
    ) -> linuxcnc_pb2.CommandResponse:
        return linuxcnc_pb2.CommandResponse(
            serial=request.serial,
            status=linuxcnc_pb2.RCS_ERROR,
            error_message=f"{LINUXCNC_GONE_MESSAGE}; the outcome of the awaited command is unknown",
        )

    @staticmethod
    def _reconnected_during_wait_response(
        request: linuxcnc_pb2.WaitCompleteRequest,
    ) -> linuxcnc_pb2.CommandResponse:
        return linuxcnc_pb2.CommandResponse(
            serial=request.serial,
            status=linuxcnc_pb2.RCS_ERROR,
            error_message=(
                "Reconnected to LinuxCNC during the wait; the outcome "
                f"of command {request.linuxcnc_serial} is unknown"
            ),
        )

    @staticmethod
    def _outcome_unknown_response(
        request: linuxcnc_pb2.WaitCompleteRequest, error_message: str
    ) -> linuxcnc_pb2.CommandResponse:
        """WaitComplete's RCS_ERROR when the latest command's outcome is not known."""
        return linuxcnc_pb2.CommandResponse(
            serial=request.serial, status=linuxcnc_pb2.RCS_ERROR, error_message=error_message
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
                if request.offset >= stat_before_read.st_size:
                    # Nothing to read there. No seek either: a seek past
                    # the largest offset the file system allows raises
                    # EINVAL, which would be answered INTERNAL. The fstat
                    # below and its comparison still run, so a file that
                    # grew meanwhile is ABORTED as before.
                    content = b""
                else:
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
        rest comes from the INI file LinuxCNC was started with, read once
        per connection, not while the newest status shows the machine in
        cycle (see _admitted_ini_read); once that is done this call opens no
        file, and before it, this call can be what makes the read. If the
        file can't be read, or the read did not cover a key this status
        needs, the status-based fields are still returned and ini_readable
        is False. While nothing has been read because the machine has been
        in cycle since the connect, the call is refused with
        FAILED_PRECONDITION (REASON_INI_NOT_READ_IN_CYCLE).
        """
        logger.debug("GetMachineConfig called")
        if self._abort_if_disconnected(context):
            return
        linuxcnc_found_gone = False
        status_unreadable = False
        ini_not_read_in_cycle = False
        try:
            # Normally one pass: the INI values were read at the connect. If
            # they were not (the machine was in cycle then), the first pass
            # polls, and the read is made between the passes if that poll
            # shows the machine not in cycle; the second pass answers from it
            # or refuses. If the first poll showed the machine in cycle and
            # the second shows it idle, that idle poll gets the read too, and
            # a third pass answers from it or refuses: one read admitted by
            # an idle poll per call, at most three polls.
            refresh_tried_on_an_idle_poll = False
            # The NC files directory is resolved once, before any pass and
            # with no lock held: Path.resolve() and os.stat() are file system
            # calls, which can block on a slow or hung mount, and nothing may
            # wait on I/O holding the state lock. A failure of any kind
            # (ELOOP, say) is raised where the answer is built, as before, so
            # a call found gone, unreadable or refused in cycle is still
            # answered that way rather than INTERNAL.
            try:
                allowed_dir = self._resolved_nc_files_dir()
                nc_files_dir_error = None
            except Exception as resolve_error:
                allowed_dir = None
                nc_files_dir_error = resolve_error
            for answer_pass in range(3):
                with self._lock:
                    # In the lock hold of the poll (see GetStatus).
                    if self._linuxcnc_gone_reason is not None:
                        linuxcnc_found_gone = True
                        raise _LinuxCNCFoundGone()
                    self._poll_status()
                    ini_settings = self._current_ini_settings()
                    if ini_settings is not None:
                        if nc_files_dir_error is not None:
                            raise nc_files_dir_error
                        return build_machine_config(
                            self._stat,
                            self._ini_lookup_for_this_status(ini_settings),
                            nc_files_directory=str(allowed_dir),
                            kinematics_type=LinuxCNCMapper(
                                self._stat, version=self._version
                            )._map_kinematics_type(self._stat.kinematics_type),
                        )
                    polled_machine_in_cycle = machine_is_in_cycle(self._stat)
                if answer_pass == 2 or refresh_tried_on_an_idle_poll:
                    break
                if answer_pass == 1 and polled_machine_in_cycle:
                    break  # still in cycle: refused
                if not polled_machine_in_cycle:
                    refresh_tried_on_an_idle_poll = True
                # No lock held: the INI read stops the whole process while
                # it runs, and is made only if the newest status shows the
                # machine not in cycle.
                self._refresh_ini_settings_if_due(wait_for_a_read_in_progress=True)
            ini_not_read_in_cycle = True  # aborted below, outside the try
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
        elif ini_not_read_in_cycle:
            self._abort_ini_not_read_in_cycle(context)

    def _ini_lookup_for_this_status(self, ini_settings: IniSettings):
        """
        The lookup build_machine_config gets, or None (ini_readable false):
        when the file could not be read, and when the pass did not ask for
        every key this status needs (the joints or axes changed under the
        same INI file name), rather than report those values as 0 with
        ini_readable true. Logged once per servicer. Caller holds
        self._lock.
        """
        if not ini_settings.readable:
            return None
        if not ini_settings.covers(ini_keys_for(self._stat)):
            if not self._incomplete_ini_settings_logged:
                self._incomplete_ini_settings_logged = True
                logger.warning(
                    "LinuxCNC's status now has joints or axes the INI values read for this "
                    "connection do not cover; GetMachineConfig reports ini_readable false "
                    "until the server connects again"
                )
            return None
        return ini_settings.lookup

    @staticmethod
    def _abort_ini_not_read_in_cycle(context: grpc.ServicerContext) -> None:
        """Abort with FAILED_PRECONDITION: the INI file is not read in cycle."""
        context.set_trailing_metadata(((REASON_METADATA_KEY, REASON_INI_NOT_READ_IN_CYCLE),))
        context.abort(grpc.StatusCode.FAILED_PRECONDITION, INI_NOT_READ_IN_CYCLE_MESSAGE)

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
            # A plain attribute the scheduler recomputes under its own mutex
            # on every change; one read, no lock.
            stops_not_taken=self._command_lock.stops_not_taken,
            server_instance=self._process_instance,
            # One attribute read, no lock; empty while not connected and once
            # LinuxCNC is gone, like linuxcnc_connected.
            connection_id=self._connection_identity if linuxcnc_connected else "",
            auth_required=self._auth_required,
            tls=self._tls,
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
