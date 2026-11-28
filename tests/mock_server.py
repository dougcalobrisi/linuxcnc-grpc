#!/usr/bin/env python3
"""
Mock gRPC server for cross-language client testing.

This server provides deterministic responses for all LinuxCNC and HAL
gRPC methods, allowing integration tests to run without a real LinuxCNC
installation.

Usage:
    python tests/mock_server.py [--port PORT] [--host HOST] [--disconnected] [--websocket-port PORT]

With --disconnected the mock answers as a real server that has not
connected to LinuxCNC yet: the RPCs that need LinuxCNC fail with
UNAVAILABLE, the same text and the same trailing metadata.

The server prints "READY:<port>" to stdout when ready to accept connections;
with --port 0 it binds a free port and prints that one. With --websocket-port
it also starts the WebSocket bridge in front of itself and then prints
"WEBSOCKET_READY:<port>" on a line of its own (port 0 picks a free port; the
line carries the one chosen).
"""

import argparse
import logging
import math
import signal
import sys
import threading
import time
import posixpath
from concurrent import futures
from pathlib import Path

import grpc

# Add src to path for imports
SRC_DIR = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))

from linuxcnc_pb import (
    linuxcnc_pb2,
    linuxcnc_pb2_grpc,
    hal_pb2,
    hal_pb2_grpc,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


# =============================================================================
# Mock Data - Same as conftest.py but standalone
# =============================================================================

# The HAL values below are fixed test data, repeated in
# tests/fixtures/hal_status.json and checked by the client tests in every
# language. A real server differs in these fields:
# - HalComponentInfo: ready, type and pid are never set and id is 0; only
#   name, pins and params are filled in.
# - HalPinInfo: signal is always empty, and has_writer is HAL's own answer
#   for the pin (not true for every pin).
# - HalSignalInfo: readers is always empty and reader_count is 0.
# - HalSystemStatus: is_sim, is_rt, is_userspace, kernel_version and
#   message_level are read from HAL.

MOCK_HAL_PINS = [
    {
        "name": "axis.x.pos-cmd",
        "type": hal_pb2.HAL_FLOAT,
        "direction": hal_pb2.HAL_OUT,
        "value": 123.456,
        "component": "axis",
        "signal": "x-pos-cmd",
    },
    {
        "name": "spindle.0.speed-out",
        "type": hal_pb2.HAL_FLOAT,
        "direction": hal_pb2.HAL_OUT,
        "value": 1000.0,
        "component": "spindle",
        "signal": "spindle-speed",
    },
    {
        "name": "iocontrol.0.emc-enable-in",
        "type": hal_pb2.HAL_BIT,
        "direction": hal_pb2.HAL_IN,
        "value": True,
        "component": "iocontrol",
        "signal": "",
    },
]

MOCK_HAL_SIGNALS = [
    {
        "name": "x-pos-cmd",
        "type": hal_pb2.HAL_FLOAT,
        "value": 123.456,
        "driver": "axis.x.pos-cmd",
        "readers": ["joint.0.motor-pos-cmd"],
    },
    {
        "name": "spindle-speed",
        "type": hal_pb2.HAL_FLOAT,
        "value": 1000.0,
        "driver": "spindle.0.speed-out",
        "readers": [],
    },
]

MOCK_HAL_PARAMS = [
    {
        "name": "pid.x.Pgain",
        "type": hal_pb2.HAL_FLOAT,
        "direction": hal_pb2.HAL_RW,
        "value": 10.5,
        "component": "pid",
    },
    {
        "name": "stepgen.0.maxvel",
        "type": hal_pb2.HAL_FLOAT,
        "direction": hal_pb2.HAL_RW,
        "value": 500.0,
        "component": "stepgen",
    },
    {
        "name": "motion.servo.overruns",
        "type": hal_pb2.HAL_S32,
        "direction": hal_pb2.HAL_RO,
        "value": 0,
        "component": "motion",
    },
]

MOCK_HAL_COMPONENTS = [
    {"name": "axis", "id": 1, "ready": True, "type": 1, "pid": 0},
    {"name": "spindle", "id": 2, "ready": True, "type": 1, "pid": 0},
    {"name": "iocontrol", "id": 3, "ready": True, "type": 2, "pid": 1234},
]


# =============================================================================
# Mock LinuxCNC Service
# =============================================================================

# The mock's stand-in for LinuxCNC's own command serial: deliberately far from
# the server-side serial so tests can tell the two apart.
MOCK_LINUXCNC_SERIAL_BASE = 1000


# What GetServerInfo reports. The server version is deliberately not a real
# release number, so nothing mistakes the mock for a released server.
MOCK_SERVER_VERSION = "0.0.0-mock"
# What the real server sends while it is not connected to LinuxCNC: the
# UNAVAILABLE text, and the trailing metadata that tells a client the
# reason without reading the text.
MOCK_LINUXCNC_UNAVAILABLE_MESSAGE = (
    "LinuxCNC is not running, or the server has not connected to it yet"
)
MOCK_REASON_METADATA_KEY = "linuxcnc-grpc-reason"
MOCK_REASON_NOT_CONNECTED = "not-connected"
MOCK_LINUXCNC_VERSION = "2.9.0-mock"
# The error channel mode GetServerInfo reports. The real server's default,
# "auto", reports "auto" until it has connected to LinuxCNC and then the mode
# it chose; the mock plays a machine without a GUI, for which that is
# "always".
MOCK_ERROR_CHANNEL_MODE_CONNECTED = "always"
MOCK_ERROR_CHANNEL_MODE_NOT_CONNECTED = "auto"
# The mock's LinuxCNC takes every command at once, so a stop is answered
# like any command (acknowledged) and stops_not_taken is always 0.

# The small program the mock's ReadFile and ResolveFile know about.
MOCK_NC_FILES_DIR = "/mock/nc_files"
MOCK_PROGRAM_NAME = "mock_program.ngc"
MOCK_PROGRAM_CONTENT = b"G21\nG0 X1 Y1\nM2\n"
MOCK_PROGRAM_MODIFIED_NS = 1700000000000000000

# The most one ReadFile response carries, the same cap as the real server.
MOCK_MAX_READ_CHUNK_BYTES = 1024 * 1024

# A file that takes three ReadFile responses: byte N is N modulo
# MOCK_LARGE_PROGRAM_PATTERN_PERIOD. The period is prime, so the pattern does
# not line up with chunk boundaries and a chunk served from the wrong offset
# shows up as wrong content.
MOCK_LARGE_PROGRAM_NAME = "mock_large_program.ngc"
MOCK_LARGE_PROGRAM_PATTERN_PERIOD = 251
MOCK_LARGE_PROGRAM_SIZE_BYTES = 2 * MOCK_MAX_READ_CHUNK_BYTES + 4321
MOCK_LARGE_PROGRAM_CONTENT = (
    bytes(range(MOCK_LARGE_PROGRAM_PATTERN_PERIOD))
    * (MOCK_LARGE_PROGRAM_SIZE_BYTES // MOCK_LARGE_PROGRAM_PATTERN_PERIOD + 1)
)[:MOCK_LARGE_PROGRAM_SIZE_BYTES]

# Same content as the large program, but every response past offset 0 reports
# a later modified_timestamp, as if the file were rewritten between two pages.
MOCK_CHANGING_PROGRAM_NAME = "mock_changing_program.ngc"
MOCK_CHANGING_PROGRAM_LATER_MODIFIED_NS = MOCK_PROGRAM_MODIFIED_NS + 1

# What ReadFile serves, by name.
MOCK_READABLE_FILES = {
    MOCK_PROGRAM_NAME: MOCK_PROGRAM_CONTENT,
    MOCK_LARGE_PROGRAM_NAME: MOCK_LARGE_PROGRAM_CONTENT,
    MOCK_CHANGING_PROGRAM_NAME: MOCK_LARGE_PROGRAM_CONTENT,
}

# The message the mock's StreamErrors replays when asked for buffered messages.
MOCK_BUFFERED_ERROR_TEXT = "mock buffered error"

# Streaming RPCs poll at the interval the client asks for, within the same
# bounds as the real server.
MOCK_DEFAULT_STREAM_INTERVAL_MS = 100
MOCK_MAX_STREAM_INTERVAL_MS = 60_000


def stream_interval_seconds(interval_ms):
    """Zero or less means the default; anything above the maximum is clamped to it."""
    if interval_ms <= 0:
        interval_ms = MOCK_DEFAULT_STREAM_INTERVAL_MS
    return min(interval_ms, MOCK_MAX_STREAM_INTERVAL_MS) / 1000.0


def watch_for_cancellation(context):
    """
    Return an event that is set when the RPC ends (cancel, disconnect, deadline).

    A stream waits on it between updates instead of sleeping, so a cancelled
    stream gives its worker thread back at once, as on the real server.
    """
    cancelled = threading.Event()
    if not context.add_callback(cancelled.set):
        cancelled.set()
    return cancelled


def _finite_error(field_name, value):
    """The real server's message for a number that is NaN or infinite, or None."""
    if not math.isfinite(value):
        return f"{field_name} must be a finite number, got {value}"
    return None


def _finite_and_not_negative_error(field_name, value):
    """The real server's message for a number that is not finite or is negative, or None."""
    if not math.isfinite(value):
        return f"{field_name} must be a finite number, got {value}"
    if value < 0:
        return f"{field_name} must not be negative, got {value}"
    return None


# What the mock machine has, as in the status it reports. Index checks use
# these the way the real server uses LinuxCNC's status.
MOCK_JOINT_COUNT = 3
MOCK_SPINDLE_COUNT = 1
# LinuxCNC's axis array always has nine slots (XYZABCUVW), whatever the machine has.
LINUXCNC_AXIS_SLOT_COUNT = 9
# The binding's fixed array sizes, which the real server checks a stop's
# index against instead of the machine's counts (it reads no status for a
# stop): 16 joints, 8 spindles.
LINUXCNC_JOINT_SLOT_COUNT = 16
LINUXCNC_SPINDLE_SLOT_COUNT = 8


def _joint_or_axis_index_error(index, is_joint, for_a_stop=False):
    """
    The real server's message for a joint or axis index it refuses, or None.

    A joint must be one the machine has, except for a jog stop, which is
    checked against LinuxCNC's sixteen joint slots. An axis only has to be
    one of LinuxCNC's nine slots: the real server sends a jog for an axis
    the machine does not have, and so does the mock.
    """
    if index == -1 and not is_joint:
        return "axis index -1 is not valid"
    joint_count = LINUXCNC_JOINT_SLOT_COUNT if for_a_stop else MOCK_JOINT_COUNT
    index_count = joint_count if is_joint else LINUXCNC_AXIS_SLOT_COUNT
    if index < 0 or index >= index_count:
        label = "joint" if is_joint else "axis"
        return f"{label} index {index} out of range (0..{index_count - 1})"
    return None


def _spindle_index_error(index, for_a_stop=False):
    """
    The real server's message for a spindle that does not exist, or None.
    A spindle off is checked against LinuxCNC's eight spindle slots.
    """
    spindle_count = LINUXCNC_SPINDLE_SLOT_COUNT if for_a_stop else MOCK_SPINDLE_COUNT
    if index < 0 or index >= spindle_count:
        return f"spindle index {index} out of range (0..{spindle_count - 1})"
    return None


def only_stops_things(request):
    """The real server's _only_stops_things: the commands that are stops."""
    command_type = request.WhichOneof("command")
    if command_type == "state":
        return request.state.state in (linuxcnc_pb2.STATE_ESTOP, linuxcnc_pb2.STATE_OFF)
    if command_type == "jog":
        return request.jog.type == linuxcnc_pb2.JOG_STOP
    if command_type == "spindle":
        return request.spindle.command == linuxcnc_pb2.SPINDLE_CMD_OFF
    if command_type == "program":
        program_command = request.program.WhichOneof("command")
        if program_command in ("abort", "pause"):
            return getattr(request.program, program_command)
    return False


def command_rejection_message(request):
    """
    Why the real server would refuse this command before sending anything
    to LinuxCNC, or None if it would send it.

    Covers the number, index and enum checks of the real handlers, in the
    order each handler makes them. As there, only the fields the requested
    operation uses are checked: a spindle stop is not refused over its speed,
    nor a jog stop over its velocity.
    """
    command_type = request.WhichOneof("command")
    if command_type == "jog":
        jog = request.jog
        if jog.type in (linuxcnc_pb2.JOG_CONTINUOUS, linuxcnc_pb2.JOG_INCREMENT):
            velocity_error = _finite_error("jog velocity", jog.velocity)
            if velocity_error:
                return velocity_error
        if jog.type == linuxcnc_pb2.JOG_INCREMENT:
            increment_error = _finite_error("jog increment", jog.increment)
            if increment_error:
                return increment_error
        index_error = _joint_or_axis_index_error(
            jog.index, jog.is_joint, for_a_stop=jog.type == linuxcnc_pb2.JOG_STOP
        )
        if index_error:
            return index_error
        if jog.type not in (
            linuxcnc_pb2.JOG_STOP, linuxcnc_pb2.JOG_CONTINUOUS, linuxcnc_pb2.JOG_INCREMENT
        ):
            return f"Unknown jog type: {jog.type}"
        return None
    if command_type in ("home", "unhome"):
        joint = getattr(request, command_type).joint
        # -1 means every joint.
        if joint == -1:
            return None
        return _joint_or_axis_index_error(joint, is_joint=True)
    if command_type == "spindle":
        spindle = request.spindle
        if spindle.command in (
            linuxcnc_pb2.SPINDLE_CMD_FORWARD, linuxcnc_pb2.SPINDLE_CMD_REVERSE
        ):
            speed_error = _finite_and_not_negative_error("spindle speed", spindle.speed)
            if speed_error:
                return speed_error
        index_error = _spindle_index_error(
            spindle.spindle, for_a_stop=spindle.command == linuxcnc_pb2.SPINDLE_CMD_OFF
        )
        if index_error:
            return index_error
        if spindle.command not in (
            linuxcnc_pb2.SPINDLE_CMD_FORWARD,
            linuxcnc_pb2.SPINDLE_CMD_REVERSE,
            linuxcnc_pb2.SPINDLE_CMD_OFF,
            linuxcnc_pb2.SPINDLE_CMD_INCREASE,
            linuxcnc_pb2.SPINDLE_CMD_DECREASE,
            linuxcnc_pb2.SPINDLE_CMD_CONSTANT,
        ):
            return f"Unknown spindle command: {spindle.command}"
        return None
    if command_type == "spindle_override":
        return (
            _finite_and_not_negative_error(
                "spindle override scale", request.spindle_override.scale
            )
            or _spindle_index_error(request.spindle_override.spindle)
        )
    if command_type == "brake":
        index_error = _spindle_index_error(request.brake.spindle)
        if index_error:
            return index_error
        if request.brake.state not in (linuxcnc_pb2.BRAKE_ENGAGE, linuxcnc_pb2.BRAKE_RELEASE):
            return f"Unknown brake state: {request.brake.state}"
        return None
    if command_type == "feedrate":
        return _finite_and_not_negative_error("feedrate scale", request.feedrate.scale)
    if command_type == "rapidrate":
        return _finite_and_not_negative_error("rapidrate scale", request.rapidrate.scale)
    if command_type == "maxvel":
        return _finite_and_not_negative_error("maximum velocity", request.maxvel.velocity)
    if command_type == "tool_offset":
        tool_offset = request.tool_offset
        for field_name, offset_value in (
            ("tool z_offset", tool_offset.z_offset),
            ("tool x_offset", tool_offset.x_offset),
            ("tool diameter", tool_offset.diameter),
            ("tool front_angle", tool_offset.front_angle),
            ("tool back_angle", tool_offset.back_angle),
        ):
            offset_error = _finite_error(field_name, offset_value)
            if offset_error:
                return offset_error
        return None
    if command_type == "analog_output":
        return _finite_error("analog output value", request.analog_output.value)
    if command_type == "set_limit":
        set_limit = request.set_limit
        limit_error = (
            _finite_error("min_limit", set_limit.min_limit)
            or _finite_error("max_limit", set_limit.max_limit)
        )
        if limit_error:
            return limit_error
        if set_limit.min_limit >= set_limit.max_limit:
            return (
                f"min_limit ({set_limit.min_limit}) must be less than "
                f"max_limit ({set_limit.max_limit})"
            )
        # No -1 here: "all joints" exists only for home and unhome.
        return _joint_or_axis_index_error(set_limit.joint, is_joint=True)
    if command_type == "override_config":
        return _spindle_index_error(request.override_config.spindle)
    return None


class MockLinuxCNCServicer(linuxcnc_pb2_grpc.LinuxCNCServiceServicer):
    """Mock LinuxCNC gRPC service returning deterministic responses."""

    def __init__(self, linuxcnc_connected: bool = True):
        self._linuxcnc_connected = linuxcnc_connected
        self._command_serial = 0
        # The linuxcnc_serial values SendCommand has returned. RPCs run on a
        # thread pool, so the counter and this set are changed under a lock.
        self._issued_linuxcnc_serials = set()
        self._serial_lock = threading.Lock()

    def _abort_if_disconnected(self, context):
        """Answer as the real server does before it has connected to LinuxCNC."""
        if self._linuxcnc_connected:
            return
        context.set_trailing_metadata(((MOCK_REASON_METADATA_KEY, MOCK_REASON_NOT_CONNECTED),))
        context.abort(grpc.StatusCode.UNAVAILABLE, MOCK_LINUXCNC_UNAVAILABLE_MESSAGE)

    def GetStatus(self, request, context):
        """Return mock LinuxCNC status."""
        self._abort_if_disconnected(context)
        return self._build_status()

    def SendCommand(self, request, context):
        """
        Accept a command and return success.

        A command the real server refuses before sending anything (see
        command_rejection_message) gets RCS_ERROR with the same message and,
        as there, no linuxcnc_serial and not_sent set. An accepted command is
        answered as the real server answers when LinuxCNC's task took it:
        acknowledged is true.
        """
        self._abort_if_disconnected(context)
        rejection_message = command_rejection_message(request)
        with self._serial_lock:
            self._command_serial += 1
            command_serial = self._command_serial
            linuxcnc_serial = MOCK_LINUXCNC_SERIAL_BASE + command_serial
            if rejection_message is None:
                self._issued_linuxcnc_serials.add(linuxcnc_serial)
        serial = request.serial if request.serial else command_serial
        logger.info(f"Received command serial={serial}: {request.WhichOneof('command')}")
        if rejection_message is not None:
            response = linuxcnc_pb2.CommandResponse(
                serial=serial,
                status=linuxcnc_pb2.RCS_ERROR,
                error_message=rejection_message,
                not_sent=True,
            )
            return response
        response = linuxcnc_pb2.CommandResponse(
            serial=serial,
            status=linuxcnc_pb2.RCS_DONE,
            error_message="",
            linuxcnc_serial=linuxcnc_serial,
            acknowledged=True,
        )
        return response

    def WaitComplete(self, request, context):
        """
        Return immediate completion.

        As on the real server, a request that sets linuxcnc_serial (0
        included) to a value SendCommand did not return gets RCS_ERROR.
        """
        self._abort_if_disconnected(context)
        if request.HasField("linuxcnc_serial"):
            with self._serial_lock:
                serial_was_issued = request.linuxcnc_serial in self._issued_linuxcnc_serials
            if not serial_was_issued:
                return linuxcnc_pb2.CommandResponse(
                    serial=request.serial,
                    status=linuxcnc_pb2.RCS_ERROR,
                    error_message=(
                        f"linuxcnc_serial {request.linuxcnc_serial} was not issued by "
                        "this server on its current connection to LinuxCNC; the "
                        "outcome of that command is unknown"
                    ),
                )
        return linuxcnc_pb2.CommandResponse(
            serial=request.serial,
            status=linuxcnc_pb2.RCS_DONE,
            error_message="",
        )

    def StreamStatus(self, request, context):
        """Stream status updates at the requested interval until the client goes away."""
        self._abort_if_disconnected(context)
        interval = stream_interval_seconds(request.interval_ms)
        cancelled = watch_for_cancellation(context)
        while not cancelled.is_set() and context.is_active():
            yield self._build_status()
            cancelled.wait(interval)

    def StreamErrors(self, request, context):
        """Replay one fixed buffered message if asked, then stay connected."""
        self._abort_if_disconnected(context)
        # As the real server: the response headers go out at once, so a client
        # can tell that its subscription is in place.
        context.send_initial_metadata(())
        if request.replay_buffered:
            yield linuxcnc_pb2.ErrorMessage(
                type=linuxcnc_pb2.ErrorMessage.OPERATOR_ERROR,
                message=MOCK_BUFFERED_ERROR_TEXT,
                timestamp=MOCK_PROGRAM_MODIFIED_NS,
                sequence=1,
            )
        # The mock generates no new errors; just keep the connection alive
        while context.is_active():
            time.sleep(0.1)

    @staticmethod
    def _abort_unless_name_is_valid(filename, context):
        """
        Refuse the names the real server refuses, with its messages: empty,
        containing a null byte, or leading outside the NC files directory.
        """
        if not filename or not filename.strip():
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Filename must not be empty")
        if "\x00" in filename:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT, "Filename must not contain null bytes"
            )
        normalised_path = posixpath.normpath(posixpath.join(MOCK_NC_FILES_DIR, filename))
        is_inside_directory = (
            normalised_path == MOCK_NC_FILES_DIR
            or normalised_path.startswith(MOCK_NC_FILES_DIR + "/")
        )
        if not is_inside_directory:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"Path must be within allowed directory: {MOCK_NC_FILES_DIR}",
            )

    def ReadFile(self, request, context):
        """
        Serve the fixed files in MOCK_READABLE_FILES; other names are not found.

        Validation and the chunk cap follow the real server: negative offset
        or max_bytes is INVALID_ARGUMENT, so is a name the real server
        refuses, and one response carries at most MOCK_MAX_READ_CHUNK_BYTES
        (max_bytes of 0 or above the cap means the cap).
        """
        if request.offset < 0:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "offset must not be negative")
        if request.max_bytes < 0:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "max_bytes must not be negative")
        self._abort_unless_name_is_valid(request.filename, context)
        file_content = MOCK_READABLE_FILES.get(request.filename)
        if file_content is None:
            context.abort(grpc.StatusCode.NOT_FOUND, f"File not found: {request.filename}")
        chunk_size = request.max_bytes or MOCK_MAX_READ_CHUNK_BYTES
        chunk_size = min(chunk_size, MOCK_MAX_READ_CHUNK_BYTES)
        content = file_content[request.offset:request.offset + chunk_size]
        modified_timestamp = MOCK_PROGRAM_MODIFIED_NS
        if request.filename == MOCK_CHANGING_PROGRAM_NAME and request.offset > 0:
            modified_timestamp = MOCK_CHANGING_PROGRAM_LATER_MODIFIED_NS
        return linuxcnc_pb2.ReadFileResponse(
            path=f"{MOCK_NC_FILES_DIR}/{request.filename}",
            content=content,
            offset=request.offset,
            total_size_bytes=len(file_content),
            end_of_file=request.offset + len(content) >= len(file_content),
            modified_timestamp=modified_timestamp,
        )

    def ResolveFile(self, request, context):
        """
        Resolve a name; the small fixed program is reported as the loaded one.

        A name the real server refuses is INVALID_ARGUMENT here too.
        """
        self._abort_unless_name_is_valid(request.filename, context)
        # After the name, as on the real server.
        self._abort_if_disconnected(context)
        is_mock_program = request.filename == MOCK_PROGRAM_NAME
        return linuxcnc_pb2.ResolveFileResponse(
            path=f"{MOCK_NC_FILES_DIR}/{request.filename}",
            exists=request.filename in MOCK_READABLE_FILES,
            is_directory=False,
            is_symlink=False,
            is_loaded_program=is_mock_program,
            loaded_program=f"{MOCK_NC_FILES_DIR}/{MOCK_PROGRAM_NAME}",
            interp_state=linuxcnc_pb2.INTERP_IDLE,
        )

    def GetServerInfo(self, request, context):
        """Return the mock's fixed version and whether it plays connected."""
        return linuxcnc_pb2.ServerInfo(
            server_version=MOCK_SERVER_VERSION,
            linuxcnc_connected=self._linuxcnc_connected,
            linuxcnc_version=MOCK_LINUXCNC_VERSION,
            error_channel_mode=(
                MOCK_ERROR_CHANNEL_MODE_CONNECTED if self._linuxcnc_connected
                else MOCK_ERROR_CHANNEL_MODE_NOT_CONNECTED
            ),
            stops_not_taken=0,
        )

    def GetMachineConfig(self, request, context):
        """Return a fixed three-axis trivkins mill in mm."""
        self._abort_if_disconnected(context)
        axis_letters = "XYZ"
        return linuxcnc_pb2.MachineConfig(
            ini_filename="/mock/configs/mock.ini",
            ini_readable=True,
            machine_name="MockMachine",
            kinematics="trivkins coordinates=XYZ",
            kinematics_module="trivkins",
            kinematics_type=linuxcnc_pb2.KINEMATICS_IDENTITY,
            coordinates=axis_letters,
            axis_mask=7,
            joint_count=3,
            spindle_count=1,
            joint_axis_mapping_known=True,
            linear_units=1.0,
            angular_units=1.0,
            linear_units_name="mm",
            angular_units_name="degree",
            max_linear_velocity=100.0,
            nc_files_directory=MOCK_NC_FILES_DIR,
            joints=[
                linuxcnc_pb2.JointConfig(
                    joint_number=joint_number,
                    joint_type=linuxcnc_pb2.JOINT_LINEAR,
                    axis_letter=axis_letter,
                    min_limit=-100.0,
                    max_limit=100.0,
                    max_velocity=100.0,
                    max_acceleration=1000.0,
                    home_sequence=0,
                    units=1.0,
                )
                for joint_number, axis_letter in enumerate(axis_letters)
            ],
            axes=[
                linuxcnc_pb2.AxisConfig(
                    axis_number=axis_number,
                    letter=axis_letter,
                    min_limit=-100.0,
                    max_limit=100.0,
                    max_velocity=100.0,
                    max_acceleration=1000.0,
                    joints=[axis_number],
                )
                for axis_number, axis_letter in enumerate(axis_letters)
            ],
        )

    def _build_status(self):
        """Build a complete mock status response."""
        # Use milliseconds for timestamp (nanoseconds exceeds JavaScript's MAX_SAFE_INTEGER)
        status = linuxcnc_pb2.LinuxCNCStatus(
            timestamp=int(time.time() * 1000),
            version=MOCK_LINUXCNC_VERSION,
            debug=0,
        )

        # Task status
        status.task.CopyFrom(linuxcnc_pb2.TaskStatus(
            echo_serial_number=1234,
            state=linuxcnc_pb2.RCS_DONE,
            task_mode=linuxcnc_pb2.MODE_MANUAL,
            task_state=linuxcnc_pb2.STATE_ON,
            exec_state=linuxcnc_pb2.EXEC_DONE,
            interp_state=linuxcnc_pb2.INTERP_IDLE,
            call_level=0,
            read_line=0,
            motion_line=0,
            current_line=0,
            file="",
            command="",
            program_units=1,
            interpreter_errcode=0,
            optional_stop=False,
            block_delete=False,
            task_paused=0,
            input_timeout=False,
            rotation_xy=0.0,
            ini_filename="/home/user/linuxcnc/configs/sim/axis.ini",
            delay_left=0.0,
            queued_mdi_commands=0,
        ))

        # Trajectory status
        status.trajectory.CopyFrom(linuxcnc_pb2.TrajectoryStatus(
            linear_units=1.0,
            angular_units=1.0,
            cycle_time=0.001,
            joints=3,
            spindles=1,
            axis_mask=7,
            motion_mode=linuxcnc_pb2.TRAJ_MODE_FREE,
            enabled=True,
            inpos=True,
            queue=0,
            active_queue=0,
            queue_full=False,
            motion_id=0,
            paused=False,
            feedrate=1.0,
            rapidrate=1.0,
            velocity=100.0,
            acceleration=500.0,
            max_velocity=200.0,
            max_acceleration=1000.0,
            probe_tripped=False,
            probing=False,
            probe_val=0,
            kinematics_type=linuxcnc_pb2.KINEMATICS_IDENTITY,
            motion_type=linuxcnc_pb2.MOTION_TYPE_NONE,
            distance_to_go=0.0,
            current_vel=0.0,
            feed_override_enabled=True,
            adaptive_feed_enabled=False,
            feed_hold_enabled=True,
            num_extrajoints=0,
        ))

        # Position status
        status.position.CopyFrom(linuxcnc_pb2.PositionStatus(
            position=linuxcnc_pb2.Position(x=0, y=0, z=0),
            actual_position=linuxcnc_pb2.Position(x=1.0, y=2.0, z=3.0),
            probed_position=linuxcnc_pb2.Position(),
            dtg=linuxcnc_pb2.Position(),
            g5x_offset=linuxcnc_pb2.Position(),
            g92_offset=linuxcnc_pb2.Position(),
            tool_offset=linuxcnc_pb2.Position(),
            g5x_index=1,
        ))

        # Joints
        for i in range(3):
            status.joints.append(linuxcnc_pb2.JointStatus(
                joint_number=i,
                joint_type=linuxcnc_pb2.JOINT_LINEAR,
                units=1.0,
                backlash=0.0,
                min_position_limit=-100.0 if i < 2 else -50.0,
                max_position_limit=100.0 if i < 2 else 50.0,
                max_ferror=0.05,
                min_ferror=0.01,
                ferror_current=0.0,
                ferror_highmark=0.0,
                output=0.0,
                input=float(i + 1),
                velocity=0.0,
                inpos=True,
                homing=False,
                homed=True,
                fault=False,
                enabled=True,
                min_soft_limit=False,
                max_soft_limit=False,
                min_hard_limit=False,
                max_hard_limit=False,
                override_limits=False,
            ))

        # Axes
        for i in range(3):
            status.axes.append(linuxcnc_pb2.AxisStatus(
                axis_number=i,
                velocity=0.0,
                min_position_limit=-100.0 if i < 2 else -50.0,
                max_position_limit=100.0 if i < 2 else 50.0,
            ))

        # Spindle
        status.spindles.append(linuxcnc_pb2.SpindleStatus(
            spindle_number=0,
            brake=False,
            direction=0,
            enabled=False,
            override_enabled=True,
            speed=0.0,
            override=1.0,
            homed=False,
            orient_state=0,
            orient_fault=0,
        ))

        # Tool
        status.tool.CopyFrom(linuxcnc_pb2.ToolStatus(
            pocket_prepped=0,
            tool_in_spindle=1,
            tool_from_pocket=0,
            tool_table=[linuxcnc_pb2.ToolEntry(
                id=1,
                z_offset=1.5,
                diameter=6.0,
                table_index=0,
            )],
        ))

        # IO
        status.io.CopyFrom(linuxcnc_pb2.IOStatus(
            estop=False,
            mist=linuxcnc_pb2.COOLANT_OFF,
            flood=linuxcnc_pb2.COOLANT_OFF,
            analog_inputs=[0.0] * 16,
            analog_outputs=[0.0] * 16,
            digital_inputs=[False] * 16,
            digital_outputs=[False] * 16,
        ))

        # G-codes
        status.gcode.CopyFrom(linuxcnc_pb2.GCodeStatus(
            active_gcodes=[100, 170, 400, 540, 800, 940, 980],
            active_mcodes=[0, 5, 9],
            sequence_number=0,
            feed_rate=100.0,
            spindle_speed=1000.0,
            g64_p_tolerance=0.0,
            g64_q_tolerance=0.0,
        ))

        # Limits
        status.limits.CopyFrom(linuxcnc_pb2.LimitStatus(
            limit_flags=[0, 0, 0],
            homed=[True, True, True],
            misc_error=[0, 0, 0],
        ))

        return status


# =============================================================================
# Mock HAL Service
# =============================================================================

# HAL SendCommand cannot return query results; these commands have their own RPC.
MOCK_DEDICATED_RPC_FOR_HAL_COMMAND = {
    "get_value": "GetValue",
    "query_pins": "QueryPins",
    "query_signals": "QuerySignals",
    "query_params": "QueryParams",
    "query_components": "QueryComponents",
}


# The most distinct names one WatchValues call takes, as on the real server.
MOCK_MAX_WATCHED_NAMES = 1000


class MockHalServicer(hal_pb2_grpc.HalServiceServicer):
    """Mock HAL gRPC service returning deterministic responses."""

    def GetSystemStatus(self, request, context):
        """Return mock HAL system status."""
        return self._build_system_status()

    def SendCommand(self, request, context):
        """
        Accept commands and return success.

        As on the real server, get_value and the query_* commands fail with
        the name of the RPC that returns their result.
        """
        command_type = request.WhichOneof("command")
        logger.info(f"HAL command: {command_type}")
        dedicated_rpc = MOCK_DEDICATED_RPC_FOR_HAL_COMMAND.get(command_type)
        if dedicated_rpc is not None:
            return hal_pb2.HalCommandResponse(
                serial=request.serial,
                success=False,
                error=(
                    f"Command '{command_type}' returns no result through "
                    f"SendCommand. Call the {dedicated_rpc} RPC instead."
                ),
            )
        return hal_pb2.HalCommandResponse(
            serial=request.serial,
            success=True,
            error="",
        )

    def GetValue(self, request, context):
        """Return mock value for pin/signal/param."""
        return hal_pb2.GetValueResponse(
            serial=0,
            success=True,
            error="",
            value=hal_pb2.HalValue(float_value=123.456),
            type=hal_pb2.HAL_FLOAT,
        )

    def QueryPins(self, request, context):
        """Return mock pins matching pattern."""
        pins = self._filter_by_pattern(MOCK_HAL_PINS, request.pattern)
        return hal_pb2.QueryPinsResponse(
            serial=0,
            success=True,
            error="",
            pins=[self._build_pin_info(p) for p in pins],
        )

    def QuerySignals(self, request, context):
        """Return mock signals matching pattern."""
        signals = self._filter_by_pattern(MOCK_HAL_SIGNALS, request.pattern)
        return hal_pb2.QuerySignalsResponse(
            serial=0,
            success=True,
            error="",
            signals=[self._build_signal_info(s) for s in signals],
        )

    def QueryParams(self, request, context):
        """Return mock params matching pattern."""
        params = self._filter_by_pattern(MOCK_HAL_PARAMS, request.pattern)
        return hal_pb2.QueryParamsResponse(
            serial=0,
            success=True,
            error="",
            params=[self._build_param_info(p) for p in params],
        )

    def QueryComponents(self, request, context):
        """Return mock components."""
        return hal_pb2.QueryComponentsResponse(
            serial=0,
            success=True,
            error="",
            components=[self._build_component_info(c) for c in MOCK_HAL_COMPONENTS],
        )

    def StreamStatus(self, request, context):
        """Stream HAL status updates until the client goes away."""
        interval = stream_interval_seconds(request.interval_ms)
        cancelled = watch_for_cancellation(context)
        while not cancelled.is_set() and context.is_active():
            yield self._build_system_status()
            cancelled.wait(interval)

    def WatchValues(self, request, context):
        """
        Watch for value changes (mock: the values never change).

        As on the real server: names are de-duplicated; no names, more than
        MOCK_MAX_WATCHED_NAMES of them, or a name that cannot be read is
        INVALID_ARGUMENT; and a batch is sent only when a value changed.
        Nothing changes here, so an accepted stream sends nothing and stays
        open until the client goes away.
        """
        interval = stream_interval_seconds(request.interval_ms)
        names = list(dict.fromkeys(request.names))
        if not names:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT, "At least one name must be specified"
            )
        if len(names) > MOCK_MAX_WATCHED_NAMES:
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"Too many names to watch: {len(names)} "
                f"(the limit is {MOCK_MAX_WATCHED_NAMES})",
            )
        readable_names = {
            item["name"] for item in MOCK_HAL_PINS + MOCK_HAL_SIGNALS + MOCK_HAL_PARAMS
        }
        for name in names:
            if name not in readable_names:
                # The real server appends HAL's own error text after the name.
                context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"Cannot watch '{name}': no pin, signal or parameter has that name",
                )
        cancelled = watch_for_cancellation(context)
        while not cancelled.is_set() and context.is_active():
            cancelled.wait(interval)
        # A generator function, so that this is a stream handler.
        yield from ()

    def _filter_by_pattern(self, items, pattern):
        """Filter items by glob pattern."""
        import fnmatch
        if not pattern or pattern == "*":
            return items
        return [i for i in items if fnmatch.fnmatch(i["name"], pattern)]

    def _build_system_status(self):
        """Build complete HAL system status."""
        return hal_pb2.HalSystemStatus(
            timestamp=int(time.time() * 1000),
            pins=[self._build_pin_info(p) for p in MOCK_HAL_PINS],
            signals=[self._build_signal_info(s) for s in MOCK_HAL_SIGNALS],
            params=[self._build_param_info(p) for p in MOCK_HAL_PARAMS],
            components=[self._build_component_info(c) for c in MOCK_HAL_COMPONENTS],
            message_level=hal_pb2.MSG_INFO,
            is_sim=True,
            is_rt=False,
            is_userspace=True,
            kernel_version="mock",
        )

    def _build_pin_info(self, pin):
        """Build HalPinInfo from dict."""
        value = self._make_hal_value(pin["type"], pin["value"])
        return hal_pb2.HalPinInfo(
            name=pin["name"],
            short_name=pin["name"].split(".")[-1],
            component=pin["component"],
            type=pin["type"],
            direction=pin["direction"],
            value=value,
            signal=pin.get("signal", ""),
            has_writer=True,
        )

    def _build_signal_info(self, sig):
        """Build HalSignalInfo from dict."""
        value = self._make_hal_value(sig["type"], sig["value"])
        return hal_pb2.HalSignalInfo(
            name=sig["name"],
            type=sig["type"],
            value=value,
            driver=sig["driver"],
            readers=sig.get("readers", []),
            reader_count=len(sig.get("readers", [])),
        )

    def _build_param_info(self, param):
        """Build HalParamInfo from dict."""
        value = self._make_hal_value(param["type"], param["value"])
        return hal_pb2.HalParamInfo(
            name=param["name"],
            short_name=param["name"].split(".")[-1],
            component=param["component"],
            type=param["type"],
            direction=param["direction"],
            value=value,
        )

    def _build_component_info(self, comp):
        """Build HalComponentInfo from dict."""
        return hal_pb2.HalComponentInfo(
            name=comp["name"],
            id=comp["id"],
            ready=comp["ready"],
            type=comp["type"],
            pid=comp["pid"],
        )

    def _make_hal_value(self, hal_type, value):
        """Create HalValue of appropriate type."""
        if hal_type == hal_pb2.HAL_BIT:
            return hal_pb2.HalValue(bit_value=bool(value))
        elif hal_type == hal_pb2.HAL_FLOAT:
            return hal_pb2.HalValue(float_value=float(value))
        elif hal_type == hal_pb2.HAL_S32:
            return hal_pb2.HalValue(s32_value=int(value))
        elif hal_type == hal_pb2.HAL_U32:
            return hal_pb2.HalValue(u32_value=int(value))
        elif hal_type == hal_pb2.HAL_S64:
            return hal_pb2.HalValue(s64_value=int(value))
        elif hal_type == hal_pb2.HAL_U64:
            return hal_pb2.HalValue(u64_value=int(value))
        else:
            return hal_pb2.HalValue(float_value=float(value))


# =============================================================================
# Server Main
# =============================================================================

# How often main() looks whether a shutdown signal has arrived.
SHUTDOWN_POLL_INTERVAL = 0.05  # seconds


# Worker threads of the mock gRPC server, as many as the real server has.
MOCK_GRPC_WORKERS = 10

# Largest request the mock gRPC server takes, as the real server: the upload
# cap of 10 MiB plus 1 MiB. Without it gRPC's default of 4 MiB would refuse
# requests that the WebSocket bridge in front of the mock forwards.
MOCK_MAX_RECEIVE_MESSAGE_BYTES = 10 * 1024 * 1024 + 1024 * 1024

# Streams and WaitComplete calls the mock's WebSocket bridge forwards at once.
# As in the real server, it leaves workers free for short calls.
MOCK_WEBSOCKET_LONG_RUNNING_CALLS = MOCK_GRPC_WORKERS - 4

# Other calls, SendCommand excluded, the mock's WebSocket bridge has in flight
# at once. The same number as in the real server.
MOCK_WEBSOCKET_SHORT_CALLS = MOCK_GRPC_WORKERS - 4


def create_server(
    host: str = "0.0.0.0",
    port: int = 50051,
    max_workers: int = MOCK_GRPC_WORKERS,
    linuxcnc_connected: bool = True,
):
    """
    Create and configure the mock gRPC server.

    Returns the server and the address it is bound to, with the port that was
    really bound (`port` 0 picks a free one).
    """
    # SO_REUSEPORT off: gRPC turns it on by default, and two mocks started on
    # one port (two test runs at once) would then share it silently, each
    # client reaching whichever mock the kernel picks.
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=max_workers),
        options=[
            ("grpc.so_reuseport", 0),
            ("grpc.max_receive_message_length", MOCK_MAX_RECEIVE_MESSAGE_BYTES),
        ],
    )

    # Register services
    linuxcnc_pb2_grpc.add_LinuxCNCServiceServicer_to_server(
        MockLinuxCNCServicer(linuxcnc_connected=linuxcnc_connected), server
    )
    hal_pb2_grpc.add_HalServiceServicer_to_server(
        MockHalServicer(), server
    )

    # Bind to port
    address = f"{host}:{port}"
    bound_port = server.add_insecure_port(address)
    if bound_port == 0:
        raise RuntimeError(f"Mock server could not bind {address}")

    return server, f"{host}:{bound_port}"


def main():
    parser = argparse.ArgumentParser(description="LinuxCNC Mock gRPC Server")
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind to")
    parser.add_argument("--port", type=int, default=50051, help="Port to listen on")
    parser.add_argument(
        "--disconnected",
        action="store_true",
        help="Answer as a server that has not connected to LinuxCNC yet",
    )
    parser.add_argument(
        "--websocket-port",
        type=int,
        default=None,
        help="Also start the WebSocket bridge on this port (0 picks a free port)",
    )
    args = parser.parse_args()

    server, address = create_server(
        args.host, args.port, linuxcnc_connected=not args.disconnected
    )

    # The handler only records the request (see serve() in the real server);
    # the main thread below does the stopping.
    shutdown_signals_received = []

    def handle_signal(signum, frame):
        shutdown_signals_received.append(signum)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # Start server
    server.start()

    # Print ready signal for test runners
    grpc_port = int(address.rsplit(":", 1)[1])
    print(f"READY:{grpc_port}", flush=True)
    logger.info(f"Mock server listening on {address}")

    websocket_bridge = None
    try:
        if args.websocket_port is not None:
            # Imported here: only this option needs the `websockets` package.
            from linuxcnc_grpc.websocket_bridge import WebSocketBridge, websocket_grpc_target

            websocket_bridge = WebSocketBridge(
                grpc_target=websocket_grpc_target(args.host, grpc_port),
                host=args.host,
                port=args.websocket_port,
                max_long_running_calls=MOCK_WEBSOCKET_LONG_RUNNING_CALLS,
                max_short_calls=MOCK_WEBSOCKET_SHORT_CALLS,
            )
            websocket_bridge.start()
            print(f"WEBSOCKET_READY:{websocket_bridge.bound_port}", flush=True)

        while not shutdown_signals_received:
            time.sleep(SHUTDOWN_POLL_INTERVAL)
        logger.info("Shutting down...")
    finally:
        # The bridge first: it cancels its streams and waits for the unary
        # calls it had handed on, so the server finds none left to wait for.
        try:
            if websocket_bridge is not None:
                websocket_bridge.close()
        finally:
            server.stop(grace=5).wait()


if __name__ == "__main__":
    main()
