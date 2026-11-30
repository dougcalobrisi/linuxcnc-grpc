"""
End-to-end tests against a real LinuxCNC simulator instance.

These tests require:
- A running LinuxCNC simulator (e.g. sim/axis/axis.ini)
- The real gRPC server connected to it on localhost:50051 (E2E_GRPC_TARGET)
- For TestE2EWebSocketBridge, the server's WebSocket bridge
  (`--websocket-port 8080`) at ws://localhost:8080 (E2E_WEBSOCKET_URL) and
  the `websockets` package. Set both variables or neither: the WebSocket
  tests check that the two reach the same server before they change anything.
- For TestE2EUnresponsiveTask, TestE2EStatusBufferHeldByStoppedTask and
  the frozen-task test of TestE2EStopsFirst, E2E_LINUXCNC_TASK_PID and
  E2E_LINUXCNC_TASK_START_TIME: the pid and start time of the simulator's
  `milltask`, set only by whoever started that simulator (the tests freeze
  that process), and a loopback E2E_GRPC_TARGET. Without them those tests
  skip

Run with: pytest tests/test_e2e.py -v -m e2e
"""

import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

import grpc
import pytest

SRC_DIR = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))

from linuxcnc_pb import (
    hal_pb2,
    hal_pb2_grpc,
    linuxcnc_pb2,
    linuxcnc_pb2_grpc,
)

# Above the suite's 120 s (pyproject.toml): an e2e test waits for a real
# LinuxCNC. The tests that hunt for a stop of the task or run frozen rounds
# carry a larger mark of their own. A timeout fails the test, and CI's JUnit
# check still runs.
pytestmark = pytest.mark.timeout(300)

E2E_PORT = 50051
E2E_TARGET = os.environ.get("E2E_GRPC_TARGET", f"localhost:{E2E_PORT}")

# The server's WebSocket bridge, started with --websocket-port.
E2E_WEBSOCKET_URL = os.environ.get("E2E_WEBSOCKET_URL", "ws://localhost:8080")

# Which of the two addresses were given. With only one of them, the other
# default points at whatever runs on localhost, which may be another server
# and another machine; the WebSocket tests refuse that.
E2E_ADDRESS_VARIABLES = ("E2E_GRPC_TARGET", "E2E_WEBSOCKET_URL")

# The task process of the simulator the server at E2E_TARGET talks to, given
# by whoever started that simulator (e2e.yml does). The test that freezes
# LinuxCNC's task signals only this process, and only when E2E_TARGET is on
# this host.
E2E_LINUXCNC_TASK_PID_VARIABLE = "E2E_LINUXCNC_TASK_PID"
# Its start time, field 22 of /proc/<pid>/stat, so that a process that took
# the id over is not mistaken for it.
E2E_LINUXCNC_TASK_START_TIME_VARIABLE = "E2E_LINUXCNC_TASK_START_TIME"

# Timeout for waiting on state changes (seconds)
STATE_TIMEOUT = 10.0
STATE_POLL_INTERVAL = 0.25


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def wait_for_condition(stub, predicate, timeout=STATE_TIMEOUT, description="condition"):
    """Poll GetStatus until predicate(status) is True or timeout."""
    start = time.monotonic()
    last_status = None
    while time.monotonic() - start < timeout:
        resp = stub.GetStatus(
            linuxcnc_pb2.GetStatusRequest(), timeout=min(timeout, 5.0)
        )
        last_status = resp
        if predicate(resp):
            return resp
        time.sleep(STATE_POLL_INTERVAL)
    pytest.fail(
        f"Timed out after {timeout}s waiting for {description}. "
        f"Last task_state={last_status.task.task_state if last_status else 'N/A'}, "
        f"task_mode={last_status.task.task_mode if last_status else 'N/A'}"
    )


def wait_complete(stub, timeout=5.0):
    """Call WaitComplete RPC and assert RCS_DONE."""
    resp = stub.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(timeout=timeout))
    assert resp.status == linuxcnc_pb2.RCS_DONE, (
        f"WaitComplete returned {resp.status} (expected RCS_DONE): {resp.error_message}"
    )
    return resp


def home_all(stub):
    """Home all joints and wait for joint 0 to report homed."""
    cmd = linuxcnc_pb2.LinuxCNCCommand(
        home=linuxcnc_pb2.HomeCommand(joint=-1)
    )
    resp = stub.SendCommand(cmd)
    assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message
    wait_for_condition(
        stub,
        lambda s: len(s.joints) > 0 and s.joints[0].homed,
        timeout=15.0,
        description="joint 0 homed (home_all)",
    )


def upload_test_file(stub, filename, content):
    """Upload a file and return the response."""
    return stub.UploadFile(
        linuxcnc_pb2.UploadFileRequest(filename=filename, content=content)
    )


def delete_test_file(stub, filename):
    """Delete a file, ignoring NOT_FOUND errors."""
    try:
        stub.DeleteFile(linuxcnc_pb2.DeleteFileRequest(filename=filename))
    except grpc.RpcError as e:
        if e.code() != grpc.StatusCode.NOT_FOUND:
            raise


def send_state_command(stub, state):
    """Send a state command and return the response."""
    cmd = linuxcnc_pb2.LinuxCNCCommand(
        state=linuxcnc_pb2.StateCommand(state=state)
    )
    return stub.SendCommand(cmd)


def send_mode_command(stub, mode):
    """Send a mode command and return the response."""
    cmd = linuxcnc_pb2.LinuxCNCCommand(
        mode=linuxcnc_pb2.ModeCommand(mode=mode)
    )
    return stub.SendCommand(cmd)


def ensure_machine_on(stub):
    """Bring the machine to STATE_ON in MANUAL mode."""
    # Estop reset
    resp = send_state_command(stub, linuxcnc_pb2.STATE_ESTOP_RESET)
    assert resp.status != linuxcnc_pb2.RCS_ERROR, (
        f"Estop reset failed: {resp.error_message}"
    )
    wait_for_condition(
        stub,
        lambda s: s.task.task_state != linuxcnc_pb2.STATE_ESTOP,
        description="estop reset",
    )

    # Machine on
    resp = send_state_command(stub, linuxcnc_pb2.STATE_ON)
    assert resp.status != linuxcnc_pb2.RCS_ERROR, (
        f"Machine on failed: {resp.error_message}"
    )
    wait_for_condition(
        stub,
        lambda s: s.task.task_state == linuxcnc_pb2.STATE_ON,
        description="machine on",
    )

    # Manual mode
    resp = send_mode_command(stub, linuxcnc_pb2.MODE_MANUAL)
    assert resp.status != linuxcnc_pb2.RCS_ERROR, (
        f"Manual mode failed: {resp.error_message}"
    )
    wait_for_condition(
        stub,
        lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MANUAL,
        description="manual mode",
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def grpc_channel():
    """Create a gRPC channel to the real server."""
    channel = grpc.insecure_channel(E2E_TARGET)
    # Verify the channel is connected
    try:
        grpc.channel_ready_future(channel).result(timeout=10)
    except grpc.FutureTimeoutError:
        pytest.skip(f"gRPC server not available at {E2E_TARGET}")
    yield channel
    channel.close()


@pytest.fixture(scope="session")
def linuxcnc_stub(grpc_channel):
    """LinuxCNC service stub."""
    return linuxcnc_pb2_grpc.LinuxCNCServiceStub(grpc_channel)


@pytest.fixture(scope="session")
def hal_stub(grpc_channel):
    """HAL service stub."""
    return hal_pb2_grpc.HalServiceStub(grpc_channel)


def connect_websocket_client():
    """
    A WebSocketClient connected to E2E_WEBSOCKET_URL, or a test failure.

    A missing bridge or a missing `websockets` package fails rather than
    skips: the e2e workflow starts the server with the bridge, and a skip
    there would hide that it is not running.
    """
    try:
        from linuxcnc_grpc.websocket_client import WebSocketClient
    except ImportError as import_error:
        pytest.fail(
            f"The WebSocket tests need the 'websockets' package "
            f"(pip install 'linuxcnc-grpc[websocket]'): {import_error}"
        )
    try:
        return WebSocketClient(E2E_WEBSOCKET_URL, open_timeout=10)
    except Exception as connect_error:
        pytest.fail(
            f"The gRPC server is up but its WebSocket bridge is not reachable at "
            f"{E2E_WEBSOCKET_URL} (start the server with --websocket-port, or set "
            f"E2E_WEBSOCKET_URL): {type(connect_error).__name__}: {connect_error}"
        )


@pytest.fixture(scope="session", autouse=True)
def e2e_addresses_are_paired(request):
    """
    With WebSocket tests in the run, E2E_GRPC_TARGET and E2E_WEBSOCKET_URL
    are set both or neither, or the whole run fails.

    With only one set, the other default points at whatever runs on
    localhost, which may be another server and another machine. Checked once,
    at the start of the session and before any fixture that changes the
    machine (autouse and session-scoped, so it is set up first, and every
    test errors with this message), so no earlier test turns a machine on
    for a run that cannot be right.
    """
    uses_the_bridge = any(
        "websocket_client" in getattr(item, "fixturenames", ())
        for item in request.session.items
    )
    given_variables = [name for name in E2E_ADDRESS_VARIABLES if name in os.environ]
    if uses_the_bridge and len(given_variables) == 1:
        missing_variable = next(
            name for name in E2E_ADDRESS_VARIABLES if name not in given_variables
        )
        pytest.fail(
            f"{given_variables[0]} is set but {missing_variable} is not: set both, to "
            f"the gRPC port and the WebSocket bridge of the same server, or neither"
        )


def prove_the_connection_reaches_this_linuxcnc(client, linuxcnc_stub):
    """
    Fail unless `client` reaches the LinuxCNC the gRPC server at E2E_TARGET
    talks to.

    StreamErrors is opened on this very connection, an operator message with
    random text is sent over gRPC, and it must arrive on the stream. LinuxCNC
    has one error channel, so only a server attached to the same LinuxCNC
    can deliver it; sharing a file system or a version proves nothing of the
    kind. The connection checked is the one the test then commands through.

    Needs the server's error channel on (auto, the default, on-demand or
    always): with --error-channel off, StreamErrors is refused and the test
    fails saying so. In on-demand mode (and auto when it chose on-demand)
    the open stream is what makes the server read.

    LinuxCNC's error queue gives each message to one reader only. On a
    simulator with a GUI that reads the queue (AXIS, for example) the GUI can
    take the message before the server does, and this check then fails
    although the connection is right. CI's simulator is headless, so the
    server is the only reader there.
    """
    from linuxcnc_grpc.websocket_client import LinuxCNCWebSocketStub

    identity_text = f"e2e identity check {os.urandom(16).hex()}"
    error_stream = LinuxCNCWebSocketStub(client).StreamErrors(
        linuxcnc_pb2.StreamErrorsRequest(), timeout=WEBSOCKET_CALL_TIMEOUT * 2
    )
    reader_thread, received_messages, stream_outcome = start_websocket_stream_reader(
        error_stream
    )
    try:
        # The server sends the headers once it has subscribed, so a message
        # posted afterwards is delivered.
        try:
            subscribed = error_stream.wait_for_headers(WEBSOCKET_CALL_TIMEOUT)
        except Exception as stream_error:
            pytest.fail(
                f"Cannot check that {E2E_WEBSOCKET_URL} reaches the LinuxCNC of "
                f"{E2E_TARGET}: StreamErrors over WebSocket failed (the check needs the "
                f"error channel on, not --error-channel off): "
                f"{type(stream_error).__name__}: {stream_error}"
            )
        if not subscribed:
            pytest.fail(
                f"Cannot check that {E2E_WEBSOCKET_URL} reaches the LinuxCNC of "
                f"{E2E_TARGET}: StreamErrors over WebSocket did not start: {stream_outcome}"
            )
        linuxcnc_stub.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(
                operator_message=linuxcnc_pb2.OperatorMessageCommand(
                    type=linuxcnc_pb2.OperatorMessageCommand.ERROR, message=identity_text
                )
            ),
            timeout=WEBSOCKET_CALL_TIMEOUT,
        )
        deadline = time.monotonic() + WEBSOCKET_CALL_TIMEOUT
        while time.monotonic() < deadline:
            if any(identity_text in message.message for message in received_messages):
                return
            if not reader_thread.is_alive():
                break
            time.sleep(0.05)
        pytest.fail(
            f"{E2E_WEBSOCKET_URL} does not reach the LinuxCNC of {E2E_TARGET}: an operator "
            f"message sent over gRPC did not arrive on StreamErrors over WebSocket within "
            f"{WEBSOCKET_CALL_TIMEOUT}s ({stream_outcome or 'the stream stayed open'})"
        )
    finally:
        error_stream.cancel()
        reader_thread.join(timeout=WEBSOCKET_CALL_TIMEOUT)
        # A cancelled stream keeps its place among the bridge's long-running
        # calls for a moment (LONG_RUNNING_SLOT_LINGER_SECONDS). Waiting it
        # out leaves the test every one of those places it had before the
        # check.
        from linuxcnc_grpc.websocket_bridge import LONG_RUNNING_SLOT_LINGER_SECONDS

        time.sleep(LONG_RUNNING_SLOT_LINGER_SECONDS + 0.2)


@pytest.fixture
def websocket_client(linuxcnc_stub):
    """
    A WebSocketClient connected to the server's WebSocket bridge, proven to
    reach the LinuxCNC the gRPC server talks to.

    Depends on linuxcnc_stub so that, without a server, the test skips for
    the same reason as every other e2e test. The check
    (prove_the_connection_reaches_this_linuxcnc) runs on this connection,
    before machine_on changes anything, and the test uses the same
    connection.
    """
    client = connect_websocket_client()
    try:
        prove_the_connection_reaches_this_linuxcnc(client, linuxcnc_stub)
    except BaseException:
        client.close()
        raise
    yield client
    client.close()


@pytest.fixture(autouse=True)
def machine_on(request, linuxcnc_stub):
    """
    Ensure machine is ON and in MANUAL mode before each test.

    For a test that uses the WebSocket bridge the bridge is checked first,
    so a bridge in front of another machine fails the test before this
    machine is changed.
    """
    if "websocket_client" in request.fixturenames:
        request.getfixturevalue("websocket_client")
    ensure_machine_on(linuxcnc_stub)


# ---------------------------------------------------------------------------
# Status Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EStatus:
    """Verify GetStatus returns real LinuxCNC data."""

    def test_get_status_returns_real_version(self, linuxcnc_stub):
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        # Real LinuxCNC reports a version like "2.9.3" -- mock uses "2.9.0-mock"
        assert status.version != ""
        assert "mock" not in status.version.lower()

    def test_get_status_has_joints(self, linuxcnc_stub):
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        # The sim/axis config has 3 joints (X, Y, Z)
        # joints is a repeated JointStatus at the top level
        assert len(status.joints) >= 3

    def test_get_status_lists_only_the_machines_joints_and_spindles(self, linuxcnc_stub):
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        # LinuxCNC's own status has 16 joint and 8 spindle entries whatever
        # the machine has; the server reports the real ones only.
        assert status.trajectory.joints >= 3
        assert status.trajectory.spindles >= 1
        assert len(status.joints) == status.trajectory.joints
        assert [joint.joint_number for joint in status.joints] == list(
            range(status.trajectory.joints)
        )
        assert len(status.spindles) == status.trajectory.spindles
        assert len(status.limits.limit_flags) == status.trajectory.joints
        assert len(status.limits.homed) == status.trajectory.joints

    def test_get_status_tool_table_entries_carry_their_table_index(self, linuxcnc_stub):
        """
        table_index is the index pocket_prepped refers to.

        Measured on the sim/axis configuration: ids [-1, 1, 2, 3, 99999, 4]
        at indices 0..5, and pocket_prepped 5 after "T4". So after preparing
        a tool, the one entry whose table_index equals pocket_prepped must
        carry that tool's id; an index shifted by any constant would name
        another entry or none.
        """
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        tool_table = list(status.tool.tool_table)
        table_summary = [(tool_entry.table_index, tool_entry.id) for tool_entry in tool_table]
        assert tool_table, "the simulator's tool table came back empty"
        assert all(tool_entry.HasField("table_index") for tool_entry in tool_table)
        table_indices = [tool_entry.table_index for tool_entry in tool_table]
        # Indices follow LinuxCNC's table order and no two entries share one.
        assert table_indices == sorted(set(table_indices)), table_summary
        assert all(tool_entry.id != 0 for tool_entry in tool_table), table_summary

        # A tool that is not the one already prepared or loaded, so that
        # preparing it changes pocket_prepped. Preferably one whose id differs
        # from its index (the last such entry: tool 4 at index 5 in sim/axis),
        # so that the two cannot be mistaken for each other.
        pocket_prepped_before = status.tool.pocket_prepped
        candidate_entries = [
            tool_entry for tool_entry in tool_table
            if tool_entry.id > 0
            and tool_entry.table_index != pocket_prepped_before
            and tool_entry.id != status.tool.tool_in_spindle
        ]
        assert candidate_entries, (
            f"no tool to prepare: table (index, id) = {table_summary}, "
            f"pocket_prepped = {pocket_prepped_before}, "
            f"tool_in_spindle = {status.tool.tool_in_spindle}"
        )
        entries_with_id_unlike_index = [
            tool_entry for tool_entry in candidate_entries
            if tool_entry.id != tool_entry.table_index
        ]
        chosen_entry = (entries_with_id_unlike_index or candidate_entries)[-1]
        chosen_tool_id = chosen_entry.id

        home_all(linuxcnc_stub)
        try:
            mode_response = send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
            assert mode_response.status != linuxcnc_pb2.RCS_ERROR, mode_response.error_message
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
                description="MDI mode for the tool prepare",
            )

            prepare_response = linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
                mdi=linuxcnc_pb2.MdiCommand(command=f"T{chosen_tool_id}")
            ))
            assert prepare_response.status != linuxcnc_pb2.RCS_ERROR, (
                prepare_response.error_message
            )
            assert prepare_response.HasField("linuxcnc_serial")
            completion = linuxcnc_stub.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(
                linuxcnc_serial=prepare_response.linuxcnc_serial, timeout=15.0
            ))
            assert completion.status == linuxcnc_pb2.RCS_DONE, (
                f"T{chosen_tool_id}: WaitComplete returned {completion.status}: "
                f"{completion.error_message}"
            )

            # The prepare can reach the status a little after the command is done.
            status_after = wait_for_condition(
                linuxcnc_stub,
                lambda s: s.tool.pocket_prepped != pocket_prepped_before,
                description=(
                    f"pocket_prepped to change from {pocket_prepped_before} "
                    f"after T{chosen_tool_id}"
                ),
            )
            pocket_prepped_after = status_after.tool.pocket_prepped
            table_summary_after = [
                (tool_entry.table_index, tool_entry.id)
                for tool_entry in status_after.tool.tool_table
            ]
            ids_at_the_prepped_index = [
                tool_entry.id for tool_entry in status_after.tool.tool_table
                if tool_entry.table_index == pocket_prepped_after
            ]
            assert ids_at_the_prepped_index == [chosen_tool_id], (
                f"after T{chosen_tool_id}: pocket_prepped went from "
                f"{pocket_prepped_before} to {pocket_prepped_after}, "
                f"table (index, id) = {table_summary_after}"
            )
        finally:
            # Back to the mode the other tests start from.
            send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MANUAL,
                description="manual mode after the tool prepare",
            )

    def test_get_status_has_ini_filename(self, linuxcnc_stub):
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert status.task.ini_filename != ""
        assert ".ini" in status.task.ini_filename

    def test_get_status_position_fields(self, linuxcnc_stub):
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        # Position is at status.position.actual_position
        pos = status.position.actual_position
        assert pos is not None
        # Values are floats (could be 0.0 at startup, that's fine)
        assert isinstance(pos.x, float)
        assert isinstance(pos.y, float)
        assert isinstance(pos.z, float)

    def test_get_status_task_state_is_on(self, linuxcnc_stub):
        """Verify our fixture brought the machine to ON state."""
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert status.task.task_state == linuxcnc_pb2.STATE_ON


# ---------------------------------------------------------------------------
# State Transition Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EStateTransitions:
    """Verify real state machine transitions."""

    def test_estop_and_recovery(self, linuxcnc_stub):
        # Put into estop
        send_state_command(linuxcnc_stub, linuxcnc_pb2.STATE_ESTOP)
        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_state == linuxcnc_pb2.STATE_ESTOP,
            description="estop",
        )
        assert status.task.task_state == linuxcnc_pb2.STATE_ESTOP

        # Recover from estop
        send_state_command(linuxcnc_stub, linuxcnc_pb2.STATE_ESTOP_RESET)
        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_state == linuxcnc_pb2.STATE_ESTOP_RESET,
            description="estop reset",
        )
        assert status.task.task_state == linuxcnc_pb2.STATE_ESTOP_RESET

    def test_machine_on_off(self, linuxcnc_stub):
        # Machine should already be ON from fixture
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert status.task.task_state == linuxcnc_pb2.STATE_ON

        # In LinuxCNC, "off" means back to ESTOP_RESET (not a separate OFF state).
        # STATE_OFF maps to the linuxcnc "machine off" command which goes to
        # ESTOP_RESET state.
        send_state_command(linuxcnc_stub, linuxcnc_pb2.STATE_OFF)
        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_state != linuxcnc_pb2.STATE_ON,
            description="machine off (not ON)",
        )
        assert status.task.task_state in (
            linuxcnc_pb2.STATE_OFF,
            linuxcnc_pb2.STATE_ESTOP_RESET,
        )

    def test_mode_changes(self, linuxcnc_stub):
        # Switch to MDI mode
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode",
        )
        assert status.task.task_mode == linuxcnc_pb2.MODE_MDI

        # Switch back to manual
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MANUAL,
            description="manual mode",
        )
        assert status.task.task_mode == linuxcnc_pb2.MODE_MANUAL


# ---------------------------------------------------------------------------
# Command Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2ECommands:
    """Verify real command execution."""

    def test_home_joint(self, linuxcnc_stub):
        home_all(linuxcnc_stub)

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert len(status.joints) > 0 and status.joints[0].homed

    def test_mdi_command(self, linuxcnc_stub):
        home_all(linuxcnc_stub)

        # Switch to MDI mode
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode for command",
        )

        # Send a rapid move and use WaitComplete
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="G0 X1")
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        wait_complete(linuxcnc_stub, timeout=15.0)

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert abs(status.position.actual_position.x - 1.0) < 0.01

    def test_feedrate_override(self, linuxcnc_stub):
        # Set feedrate override to 50%
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            feedrate=linuxcnc_pb2.FeedrateCommand(scale=0.5)
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: abs(s.trajectory.feedrate - 0.5) < 0.01,
            description="feedrate 50%",
        )
        assert abs(status.trajectory.feedrate - 0.5) < 0.01

        # Restore to 100%
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            feedrate=linuxcnc_pb2.FeedrateCommand(scale=1.0)
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, (
            f"Feedrate restore failed: {resp.error_message}"
        )
        wait_for_condition(
            linuxcnc_stub,
            lambda s: abs(s.trajectory.feedrate - 1.0) < 0.01,
            description="feedrate restored to 100%",
        )

    def test_spindle_override(self, linuxcnc_stub):
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            spindle_override=linuxcnc_pb2.SpindleOverrideCommand(
                scale=0.75, spindle=0
            )
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: (
                len(s.spindles) > 0
                and abs(s.spindles[0].override - 0.75) < 0.01
            ),
            description="spindle override 75%",
        )

        # Restore
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            spindle_override=linuxcnc_pb2.SpindleOverrideCommand(
                scale=1.0, spindle=0
            )
        )
        linuxcnc_stub.SendCommand(cmd)


# ---------------------------------------------------------------------------
# Streaming Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EStreaming:
    """Verify streaming RPCs work with real LinuxCNC."""

    def test_stream_status_yields_updates(self, linuxcnc_stub):
        request = linuxcnc_pb2.StreamStatusRequest(interval_ms=100)
        count = 0
        stream = linuxcnc_stub.StreamStatus(request, timeout=5.0)
        try:
            for status in stream:
                assert status.task.task_state == linuxcnc_pb2.STATE_ON
                count += 1
                if count >= 3:
                    break
        finally:
            stream.cancel()
        assert count >= 3

    def test_stream_errors_connects(self, linuxcnc_stub):
        """Verify StreamErrors doesn't immediately error.

        We can't easily generate errors in sim, so just verify the stream
        can be opened and cancelled without crashing.
        """
        request = linuxcnc_pb2.StreamErrorsRequest()
        stream = linuxcnc_stub.StreamErrors(request)
        # Cancel after a short wait -- there may be no errors to stream
        stream.cancel()


def collect_stream_errors(stub, expected_text, replay_buffered=False, timeout=10.0):
    """
    Open StreamErrors in a thread and collect messages until one contains expected_text.

    Returns (thread, collected_messages, ready_event). ready_event is set once
    the stream is open on the server, so the caller knows a message posted
    afterwards will be seen.
    """
    import threading

    collected_messages = []
    stream_is_open = threading.Event()

    def read_stream():
        stream = stub.StreamErrors(
            linuxcnc_pb2.StreamErrorsRequest(replay_buffered=replay_buffered),
            timeout=timeout,
        )
        try:
            # The server sends the response headers once it has subscribed.
            stream.initial_metadata()
            stream_is_open.set()
            for error_message in stream:
                collected_messages.append(error_message)
                if expected_text in error_message.message:
                    break
        except grpc.RpcError:
            pass
        finally:
            stream_is_open.set()
            stream.cancel()

    reader = threading.Thread(target=read_stream, daemon=True)
    reader.start()
    return reader, collected_messages, stream_is_open


def post_operator_error(stub, text):
    """Have LinuxCNC put an operator error on its error channel."""
    return stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
        operator_message=linuxcnc_pb2.OperatorMessageCommand(
            type=linuxcnc_pb2.OperatorMessageCommand.ERROR, message=text
        )
    ))


@pytest.mark.e2e
class TestE2EErrors:
    """Verify error fan-out against LinuxCNC's real error channel."""

    def test_two_streams_both_receive_the_same_message(self, linuxcnc_stub):
        """Every subscriber gets every message, with the same sequence number."""
        text = f"e2e fan-out {time.time_ns()}"
        first_reader, first_messages, first_open = collect_stream_errors(linuxcnc_stub, text)
        second_reader, second_messages, second_open = collect_stream_errors(linuxcnc_stub, text)
        assert first_open.wait(5.0) and second_open.wait(5.0)

        post_operator_error(linuxcnc_stub, text)
        first_reader.join(timeout=10.0)
        second_reader.join(timeout=10.0)

        first_match = [m for m in first_messages if text in m.message]
        second_match = [m for m in second_messages if text in m.message]
        assert len(first_match) == 1 and len(second_match) == 1
        assert first_match[0].type == linuxcnc_pb2.ErrorMessage.OPERATOR_ERROR
        assert first_match[0].sequence > 0
        assert first_match[0].sequence == second_match[0].sequence
        assert first_match[0].timestamp == second_match[0].timestamp

    def test_status_errors_and_replay_carry_the_streamed_message(self, linuxcnc_stub):
        """A message read for a stream shows up in status.errors and in a later replay."""
        text = f"e2e status errors {time.time_ns()}"
        reader, messages, stream_open = collect_stream_errors(linuxcnc_stub, text)
        assert stream_open.wait(5.0)
        post_operator_error(linuxcnc_stub, text)
        reader.join(timeout=10.0)
        streamed = [m for m in messages if text in m.message]
        assert len(streamed) == 1

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        in_status = [e for e in status.errors if text in e.message]
        assert len(in_status) == 1
        assert in_status[0].sequence == streamed[0].sequence

        # A subscriber that connects afterwards can ask for the buffer.
        replay_reader, replayed_messages, replay_open = collect_stream_errors(
            linuxcnc_stub, text, replay_buffered=True
        )
        replay_reader.join(timeout=10.0)
        replayed = [m for m in replayed_messages if text in m.message]
        assert len(replayed) == 1
        assert replayed[0].sequence == streamed[0].sequence

    def test_mdi_rejection_reaches_the_stream(self, linuxcnc_stub):
        """A real LinuxCNC error (MDI in manual mode) arrives through StreamErrors."""
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MANUAL,
            description="MANUAL mode",
        )
        marker = f"e2e marker {time.time_ns()}"
        reader, messages, stream_open = collect_stream_errors(linuxcnc_stub, marker)
        assert stream_open.wait(5.0)

        linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="G0 X0")
        ))
        time.sleep(0.5)
        # The marker ends the collection; everything before it is LinuxCNC's own.
        post_operator_error(linuxcnc_stub, marker)
        reader.join(timeout=10.0)

        before_marker = [m for m in messages if marker not in m.message]
        assert any("MDI" in m.message or "mode" in m.message.lower() for m in before_marker), (
            f"expected LinuxCNC's MDI rejection, got {[m.message for m in messages]}"
        )


# LinuxCNC's error queue holds 25 messages. With nobody reading, the 26th and
# every later one keeps the task waiting 5 seconds (measured on the 2.9.4
# simulator), so more than 25 errors tell whether the server reads them.
ERRORS_PAST_A_FULL_QUEUE = 30
# Far below the 5-second stall, far above a command that is not held up.
MAX_SECONDS_FOR_A_REFUSED_MDI_LINE = 2.0


@pytest.mark.e2e
class TestE2EErrorChannelWithoutAGui:
    """
    The simulator here runs without a GUI (DISPLAY = headless), so the
    server's default error-channel mode must read LinuxCNC's errors itself.
    """

    def test_many_errors_without_a_subscriber_do_not_stall_linuxcnc(self, linuxcnc_stub):
        server_info = linuxcnc_stub.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest())
        if server_info.error_channel_mode != "always":
            pytest.skip(
                "the server does not read LinuxCNC's errors without a subscriber "
                f"(error_channel_mode {server_info.error_channel_mode!r}); this test needs "
                "a machine without a GUI and the default mode"
            )
        home_all(linuxcnc_stub)
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode for the refused lines",
        )
        status_before = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        last_sequence_before = status_before.errors[-1].sequence if status_before.errors else 0

        seconds_per_line = []
        try:
            for _ in range(ERRORS_PAST_A_FULL_QUEUE):
                started = time.monotonic()
                # An unknown M code: the interpreter refuses it and posts an error.
                response = linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
                    mdi=linuxcnc_pb2.MdiCommand(command="M999")
                ), timeout=30)
                assert response.HasField("linuxcnc_serial"), response.error_message
                linuxcnc_stub.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(
                    linuxcnc_serial=response.linuxcnc_serial, timeout=20
                ), timeout=30)
                seconds_per_line.append(time.monotonic() - started)
        finally:
            # A refused MDI line leaves the task's state RCS_ERROR until the
            # next command; a mode change that succeeds clears it for the
            # tests that follow.
            send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
            wait_complete(linuxcnc_stub)

        assert max(seconds_per_line) < MAX_SECONDS_FOR_A_REFUSED_MDI_LINE, (
            f"slowest refused line took {max(seconds_per_line):.2f} s: "
            f"{[round(seconds, 2) for seconds in seconds_per_line]}"
        )
        # The server's reader polls every 50 ms, so the last message can
        # still be on its way into the buffer.
        wait_for_condition(
            linuxcnc_stub,
            lambda status: bool(status.errors) and (
                status.errors[-1].sequence - last_sequence_before >= ERRORS_PAST_A_FULL_QUEUE
            ),
            description=f"{ERRORS_PAST_A_FULL_QUEUE} new messages in status.errors",
        )


# ---------------------------------------------------------------------------
# HAL Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EHal:
    """Verify real HAL data is accessible."""

    def test_get_system_status(self, hal_stub):
        status = hal_stub.GetSystemStatus(hal_pb2.GetSystemStatusRequest())
        # Should have pins, signals, and components from the sim config
        assert len(status.pins) > 0
        assert len(status.components) > 0

    def test_query_pins_returns_real_pins(self, hal_stub):
        resp = hal_stub.QueryPins(hal_pb2.QueryPinsCommand(pattern="motion.*"))
        # A real sim config should have motion controller pins
        assert len(resp.pins) > 0
        pin_names = [p.name for p in resp.pins]
        # motion-controller creates pins like motion.in-position
        assert any("motion" in name for name in pin_names)

    def test_query_components(self, hal_stub):
        resp = hal_stub.QueryComponents(hal_pb2.QueryComponentsCommand(pattern="*"))
        assert len(resp.components) > 0
        comp_names = [c.name for c in resp.components]
        # motmod (motion module) should be loaded in any sim config
        assert any("motion" in name or "motmod" in name for name in comp_names), (
            f"Expected a motion component, got: {comp_names}"
        )

    def test_query_signals(self, hal_stub):
        resp = hal_stub.QuerySignals(hal_pb2.QuerySignalsCommand(pattern="*"))
        # Sim configs typically have signals connecting components
        # Even if empty, the RPC should succeed
        assert resp is not None


# ---------------------------------------------------------------------------
# File Management Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EFiles:
    """Verify file upload/list/delete against the real NC files directory."""

    TEST_FILENAME = "e2e_test_program.ngc"
    TEST_CONTENT = "(e2e test program)\nG0 X0 Y0 Z0\nM2\n"

    def test_upload_list_delete_cycle(self, linuxcnc_stub):
        # Upload
        upload_resp = linuxcnc_stub.UploadFile(
            linuxcnc_pb2.UploadFileRequest(
                filename=self.TEST_FILENAME,
                content=self.TEST_CONTENT,
            )
        )
        assert self.TEST_FILENAME in upload_resp.path

        # List and verify it appears
        list_resp = linuxcnc_stub.ListFiles(linuxcnc_pb2.ListFilesRequest())
        names = [f.name for f in list_resp.files]
        assert self.TEST_FILENAME in names

        # Delete
        delete_resp = linuxcnc_stub.DeleteFile(
            linuxcnc_pb2.DeleteFileRequest(filename=self.TEST_FILENAME)
        )
        assert self.TEST_FILENAME in delete_resp.path

        # Verify it's gone
        list_resp = linuxcnc_stub.ListFiles(linuxcnc_pb2.ListFilesRequest())
        names = [f.name for f in list_resp.files]
        assert self.TEST_FILENAME not in names


    def test_read_file_returns_uploaded_content(self, linuxcnc_stub):
        """ReadFile gives back exactly what UploadFile wrote, whole and in chunks."""
        filename = "e2e_read_test.ngc"
        upload_test_file(linuxcnc_stub, filename, self.TEST_CONTENT)
        try:
            whole = linuxcnc_stub.ReadFile(linuxcnc_pb2.ReadFileRequest(filename=filename))
            assert whole.content.decode() == self.TEST_CONTENT
            assert whole.end_of_file
            assert whole.total_size_bytes == len(self.TEST_CONTENT.encode())

            collected = b""
            while True:
                chunk = linuxcnc_stub.ReadFile(linuxcnc_pb2.ReadFileRequest(
                    filename=filename, offset=len(collected), max_bytes=7
                ))
                assert chunk.modified_timestamp == whole.modified_timestamp
                collected += chunk.content
                if chunk.end_of_file:
                    break
            assert collected == whole.content
        finally:
            delete_test_file(linuxcnc_stub, filename)

    def test_read_file_rejects_path_traversal(self, linuxcnc_stub):
        with pytest.raises(grpc.RpcError) as error_info:
            linuxcnc_stub.ReadFile(linuxcnc_pb2.ReadFileRequest(filename="../../etc/passwd"))
        assert error_info.value.code() == grpc.StatusCode.INVALID_ARGUMENT

    def test_resolve_file_identifies_loaded_program(self, linuxcnc_stub):
        """After program_open, ResolveFile marks that name, and only that name, as loaded."""
        loaded_name = "e2e_resolve_loaded.ngc"
        other_name = "e2e_resolve_other.ngc"
        upload_resp = upload_test_file(linuxcnc_stub, loaded_name, self.TEST_CONTENT)
        upload_test_file(linuxcnc_stub, other_name, self.TEST_CONTENT)
        try:
            send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_AUTO)
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.task_mode == linuxcnc_pb2.MODE_AUTO,
                description="AUTO mode",
            )
            linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
                program=linuxcnc_pb2.ProgramCommand(open=loaded_name)
            ))
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.file.endswith(loaded_name),
                description="program loaded",
            )

            loaded = linuxcnc_stub.ResolveFile(
                linuxcnc_pb2.ResolveFileRequest(filename=loaded_name)
            )
            assert loaded.exists
            assert loaded.is_loaded_program
            assert loaded.path == upload_resp.path
            assert loaded.loaded_program == loaded.path
            assert loaded.interp_state == linuxcnc_pb2.INTERP_IDLE

            other = linuxcnc_stub.ResolveFile(
                linuxcnc_pb2.ResolveFileRequest(filename=other_name)
            )
            assert other.exists
            assert not other.is_loaded_program
            assert other.loaded_program == loaded.path
        finally:
            send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
            delete_test_file(linuxcnc_stub, loaded_name)
            delete_test_file(linuxcnc_stub, other_name)


@pytest.mark.e2e
class TestE2EServerInfo:
    """Verify GetServerInfo against the running server and simulator."""

    def test_server_info_reports_the_package_version_and_linuxcnc(self, linuxcnc_stub):
        import linuxcnc_grpc

        server_info = linuxcnc_stub.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest())
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())

        assert server_info.server_version == linuxcnc_grpc.__version__
        assert server_info.linuxcnc_connected
        assert server_info.linuxcnc_version != ""
        assert server_info.linuxcnc_version == status.version
        # Connected, so a server started with "auto" has decided.
        assert server_info.error_channel_mode in ("on-demand", "always", "off")


@pytest.mark.e2e
class TestE2EMachineConfig:
    """Verify GetMachineConfig against the sim's real INI file and status."""

    def test_machine_config_matches_sim_axis_config(self, linuxcnc_stub):
        config = linuxcnc_stub.GetMachineConfig(linuxcnc_pb2.GetMachineConfigRequest())
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())

        assert config.ini_readable
        assert config.ini_filename == status.task.ini_filename
        assert config.kinematics_module == "trivkins"
        assert config.kinematics_type == status.trajectory.kinematics_type
        assert config.coordinates == "XYZ"
        assert config.axis_mask == status.trajectory.axis_mask == 7
        assert config.joint_count == status.trajectory.joints == 3
        assert config.spindle_count >= 1

        # The sim axis config is in inches.
        assert config.linear_units == status.trajectory.linear_units
        assert config.linear_units_name == "inch"
        assert config.angular_units_name == "degree"
        assert config.max_linear_velocity > 0

        assert config.joint_axis_mapping_known
        assert [joint.axis_letter for joint in config.joints] == ["X", "Y", "Z"]
        assert [axis.letter for axis in config.axes] == ["X", "Y", "Z"]
        assert [list(axis.joints) for axis in config.axes] == [[0], [1], [2]]

        for joint_config, joint_status in zip(config.joints, status.joints):
            assert joint_config.joint_type == linuxcnc_pb2.JOINT_LINEAR
            assert joint_config.min_limit == joint_status.min_position_limit
            assert joint_config.max_limit == joint_status.max_position_limit
            assert joint_config.max_velocity > 0
            assert joint_config.max_acceleration > 0
            assert joint_config.HasField("home_sequence")

        for axis_config in config.axes:
            assert axis_config.max_limit > axis_config.min_limit
            assert axis_config.max_velocity > 0

        assert config.nc_files_directory


# ---------------------------------------------------------------------------
# WaitComplete Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EWaitComplete:
    """Verify WaitComplete RPC behavior."""

    def test_wait_complete_after_mode_change(self, linuxcnc_stub):
        """WaitComplete returns RCS_DONE after a mode switch."""
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_complete(linuxcnc_stub, timeout=5.0)

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert status.task.task_mode == linuxcnc_pb2.MODE_MDI

        # Restore
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
        wait_complete(linuxcnc_stub)

    def test_wait_complete_after_mdi_motion(self, linuxcnc_stub):
        """WaitComplete blocks until MDI motion finishes."""
        home_all(linuxcnc_stub)

        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode",
        )

        cmd = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="G0 X5")
        )
        linuxcnc_stub.SendCommand(cmd)
        wait_complete(linuxcnc_stub, timeout=10.0)

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert abs(status.position.actual_position.x - 5.0) < 0.01

    def test_send_command_returns_linuxcnc_serial(self, linuxcnc_stub):
        """SendCommand's linuxcnc_serial is the serial LinuxCNC's task echoes."""
        resp = send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        assert resp.HasField("linuxcnc_serial")

        # LinuxCNC's send returns once the task has echoed the command, so the
        # echo serial has already reached it.
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert status.task.echo_serial_number >= resp.linuxcnc_serial

        next_resp = send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
        assert next_resp.linuxcnc_serial > resp.linuxcnc_serial
        wait_complete(linuxcnc_stub)

    def test_wait_complete_on_linuxcnc_serial_ignores_later_command(self, linuxcnc_stub):
        """A wait on an earlier command's linuxcnc_serial is done while a later one runs."""
        home_all(linuxcnc_stub)
        abort_command = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(abort=True)
        )
        try:
            mode_resp = send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
                description="MDI mode",
            )

            # A ten minute dwell, so that no pause between the RPCs below can
            # outlast it. It is aborted afterwards, so its length costs nothing.
            dwell_resp = linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
                mdi=linuxcnc_pb2.MdiCommand(command="G4 P600")
            ))
            assert dwell_resp.status == linuxcnc_pb2.RCS_DONE, dwell_resp.error_message
            assert dwell_resp.linuxcnc_serial > mode_resp.linuxcnc_serial
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.echo_serial_number == dwell_resp.linuxcnc_serial,
                description="the dwell's serial to be echoed",
            )

            # The echo serial is past the mode change, so this answers at once
            # and the long timeout is never used.
            earlier = linuxcnc_stub.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(
                linuxcnc_serial=mode_resp.linuxcnc_serial, timeout=30.0
            ))
            assert earlier.status == linuxcnc_pb2.RCS_DONE

            current = linuxcnc_stub.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(
                linuxcnc_serial=dwell_resp.linuxcnc_serial, timeout=0.3
            ))
            assert current.status == linuxcnc_pb2.RCS_EXEC

            # Once the abort has been echoed, the wait on the dwell's serial
            # answers RCS_DONE: a later command was echoed, and the wait no
            # longer says how the dwell ended.
            abort_resp = linuxcnc_stub.SendCommand(abort_command)
            assert abort_resp.linuxcnc_serial > dwell_resp.linuxcnc_serial
            overtaken = linuxcnc_stub.WaitComplete(linuxcnc_pb2.WaitCompleteRequest(
                linuxcnc_serial=dwell_resp.linuxcnc_serial, timeout=30.0
            ))
            assert overtaken.status == linuxcnc_pb2.RCS_DONE
        finally:
            # Always stop the dwell and go back to manual mode, or a failure
            # here would leave the simulator busy for the tests that follow.
            linuxcnc_stub.SendCommand(abort_command)
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE,
                description="interpreter idle after abort",
            )
            send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
            wait_complete(linuxcnc_stub)

    def test_wait_complete_timeout(self, linuxcnc_stub):
        """WaitComplete with a very short timeout returns before motion completes."""
        home_all(linuxcnc_stub)

        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode",
        )

        # Send a slow, short move well within sim limits
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="G1 X5 F5")
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, (
            f"MDI command failed: {resp.error_message}"
        )

        # Very short timeout — the WaitComplete RPC should return promptly
        # rather than blocking indefinitely. We primarily expect RCS_EXEC
        # (motion still running), but also accept RCS_DONE (motion completed
        # very fast in CI) or RCS_ERROR (timeout mechanism returned an error).
        # The key guarantee: the call respects the timeout and returns.
        resp = linuxcnc_stub.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(timeout=0.05)
        )
        assert resp.status in (
            linuxcnc_pb2.RCS_EXEC,
            linuxcnc_pb2.RCS_DONE,
            linuxcnc_pb2.RCS_ERROR,
        )

        # Abort and wait for idle
        abort_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(abort=True)
        )
        linuxcnc_stub.SendCommand(abort_cmd)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE,
            description="interp idle after abort",
        )

        # Reset position to origin so later tests don't inherit a stale X
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode for position reset",
        )
        reset_cmd = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="G0 X0 Y0 Z0")
        )
        linuxcnc_stub.SendCommand(reset_cmd)
        wait_complete(linuxcnc_stub, timeout=15.0)


# ---------------------------------------------------------------------------
# G-code Execution Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EGcodeExecution:
    """Verify program open/run/pause/resume/abort/step."""

    PROGRAM_FILE = "e2e_gcode_test.ngc"

    def _upload_and_open(self, linuxcnc_stub, filename, content):
        """Upload a file, switch to AUTO, and open it."""
        delete_test_file(linuxcnc_stub, filename)
        upload_test_file(linuxcnc_stub, filename, content)

        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_AUTO)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_AUTO,
            description="AUTO mode",
        )

        open_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(open=filename)
        )
        resp = linuxcnc_stub.SendCommand(open_cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message
        wait_complete(linuxcnc_stub)

    def test_upload_open_run_verify_position(self, linuxcnc_stub):
        """Full cycle: upload, open, run, verify final position."""
        home_all(linuxcnc_stub)

        gcode = "G0 X10 Y5\nM2\n"
        self._upload_and_open(linuxcnc_stub, self.PROGRAM_FILE, gcode)

        run_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(run_from_line=0)
        )
        linuxcnc_stub.SendCommand(run_cmd)

        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE
            and abs(s.position.actual_position.x - 10.0) < 0.1,
            timeout=15.0,
            description="program complete at X=10 Y=5",
        )

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert abs(status.position.actual_position.x - 10.0) < 0.1
        assert abs(status.position.actual_position.y - 5.0) < 0.1

        delete_test_file(linuxcnc_stub, self.PROGRAM_FILE)

    def test_program_pause_resume(self, linuxcnc_stub):
        """Pause a running program, then resume and verify completion."""
        home_all(linuxcnc_stub)

        # Use a dwell to create a reliable pause window
        gcode = "G0 X0 Y0\nG4 P2\nG0 X3\nM2\n"
        self._upload_and_open(linuxcnc_stub, self.PROGRAM_FILE, gcode)

        run_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(run_from_line=0)
        )
        linuxcnc_stub.SendCommand(run_cmd)

        # Wait for the program to start executing
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state != linuxcnc_pb2.INTERP_IDLE,
            timeout=5.0,
            description="program started",
        )

        # Pause
        pause_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(pause=True)
        )
        linuxcnc_stub.SendCommand(pause_cmd)

        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.trajectory.paused,
            timeout=5.0,
            description="program paused",
        )

        # Resume
        resume_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(resume=True)
        )
        linuxcnc_stub.SendCommand(resume_cmd)

        # Wait for completion
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE
            and abs(s.position.actual_position.x - 3.0) < 0.1,
            timeout=15.0,
            description="program complete at X=3 after resume",
        )

        delete_test_file(linuxcnc_stub, self.PROGRAM_FILE)

    def test_program_abort(self, linuxcnc_stub):
        """Aborting a running program returns interp to IDLE."""
        home_all(linuxcnc_stub)

        gcode = "G4 P5\nG0 X20\nM2\n"
        self._upload_and_open(linuxcnc_stub, self.PROGRAM_FILE, gcode)

        run_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(run_from_line=0)
        )
        linuxcnc_stub.SendCommand(run_cmd)

        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state != linuxcnc_pb2.INTERP_IDLE,
            timeout=5.0,
            description="program started for abort test",
        )

        abort_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(abort=True)
        )
        linuxcnc_stub.SendCommand(abort_cmd)

        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE,
            timeout=10.0,
            description="interp idle after abort",
        )

        delete_test_file(linuxcnc_stub, self.PROGRAM_FILE)

    def test_program_step(self, linuxcnc_stub):
        """Single-stepping executes one line at a time."""
        home_all(linuxcnc_stub)

        # Use large gap between positions so read-ahead ambiguity doesn't matter
        gcode = "G0 X5\nG0 X50\nM2\n"
        self._upload_and_open(linuxcnc_stub, self.PROGRAM_FILE, gcode)

        step_cmd = linuxcnc_pb2.LinuxCNCCommand(
            program=linuxcnc_pb2.ProgramCommand(step=True)
        )
        linuxcnc_stub.SendCommand(step_cmd)

        # Wait for step to finish (paused before next line, or interp idle)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE
            or s.trajectory.paused,
            timeout=10.0,
            description="step complete or paused",
        )

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        # After first step, X should NOT be at the second line's X=50
        assert status.position.actual_position.x < 20.0, (
            f"Expected X < 20 after first step, got X={status.position.actual_position.x}"
        )

        delete_test_file(linuxcnc_stub, self.PROGRAM_FILE)


# ---------------------------------------------------------------------------
# Negative Path Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2ENegativePaths:
    """Verify error handling and validation."""

    def test_mdi_empty_command(self, linuxcnc_stub):
        """Empty MDI string returns RCS_ERROR."""
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode",
        )

        cmd = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="")
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status == linuxcnc_pb2.RCS_ERROR

    def test_mdi_wrong_mode(self, linuxcnc_stub):
        """MDI command while in MANUAL mode should fail or be rejected."""
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MANUAL)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MANUAL,
            description="manual mode",
        )

        cmd = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="G0 X99")
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        # LinuxCNC may reject synchronously (RCS_ERROR) or accept silently.
        # Either way, the command should not successfully execute.
        if resp.status == linuxcnc_pb2.RCS_ERROR:
            return  # Rejected synchronously — good

        # If accepted, verify it didn't actually run (mode is still MANUAL)
        time.sleep(0.5)
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert status.task.task_mode == linuxcnc_pb2.MODE_MANUAL
        # Position should NOT be at X=99
        assert abs(status.position.actual_position.x - 99.0) > 1.0

    def test_jog_invalid_axis(self, linuxcnc_stub):
        """Jogging an out-of-range axis index returns RCS_ERROR."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            jog=linuxcnc_pb2.JogCommand(
                type=linuxcnc_pb2.JOG_CONTINUOUS,
                is_joint=False,
                index=99,
                velocity=10.0,
            )
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status == linuxcnc_pb2.RCS_ERROR

    def test_upload_path_traversal(self, linuxcnc_stub):
        """Path traversal in filename is rejected with INVALID_ARGUMENT."""
        with pytest.raises(grpc.RpcError) as exc_info:
            linuxcnc_stub.UploadFile(
                linuxcnc_pb2.UploadFileRequest(
                    filename="../../etc/passwd",
                    content="malicious content",
                )
            )
        assert exc_info.value.code() == grpc.StatusCode.INVALID_ARGUMENT

    def test_delete_nonexistent_file(self, linuxcnc_stub):
        """Deleting a nonexistent file returns NOT_FOUND."""
        with pytest.raises(grpc.RpcError) as exc_info:
            linuxcnc_stub.DeleteFile(
                linuxcnc_pb2.DeleteFileRequest(
                    filename="nonexistent_e2e_file_99999.ngc"
                )
            )
        assert exc_info.value.code() == grpc.StatusCode.NOT_FOUND

    def test_upload_fail_if_exists(self, linuxcnc_stub):
        """Upload with fail_if_exists=True rejects duplicate filenames."""
        filename = "e2e_duplicate_test.ngc"
        content = "G0 X0\nM2\n"

        # Clean up first
        delete_test_file(linuxcnc_stub, filename)

        # First upload succeeds
        upload_test_file(linuxcnc_stub, filename, content)

        # Second upload with fail_if_exists should fail
        try:
            with pytest.raises(grpc.RpcError) as exc_info:
                linuxcnc_stub.UploadFile(
                    linuxcnc_pb2.UploadFileRequest(
                        filename=filename,
                        content=content,
                        fail_if_exists=True,
                    )
                )
            assert exc_info.value.code() == grpc.StatusCode.ALREADY_EXISTS
        finally:
            delete_test_file(linuxcnc_stub, filename)


# ---------------------------------------------------------------------------
# Jog Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EJog:
    """Verify jogging commands."""

    def test_jog_increment(self, linuxcnc_stub):
        """Incremental jog moves the axis by the specified amount."""
        home_all(linuxcnc_stub)

        # Enable teleop mode for axis jogging
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            teleop=linuxcnc_pb2.TeleopCommand(enable=True)
        )
        linuxcnc_stub.SendCommand(cmd)
        wait_complete(linuxcnc_stub)

        # Record starting position
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        start_x = status.position.actual_position.x

        # Jog increment on X axis
        jog_cmd = linuxcnc_pb2.LinuxCNCCommand(
            jog=linuxcnc_pb2.JogCommand(
                type=linuxcnc_pb2.JOG_INCREMENT,
                is_joint=False,
                index=0,
                velocity=10.0,
                increment=1.0,
            )
        )
        linuxcnc_stub.SendCommand(jog_cmd)

        # Wait for position to change by ~1.0
        wait_for_condition(
            linuxcnc_stub,
            lambda s: abs(s.position.actual_position.x - (start_x + 1.0)) < 0.5,
            timeout=10.0,
            description="X moved ~1.0 after jog increment",
        )

    def test_jog_continuous_and_stop(self, linuxcnc_stub):
        """Continuous jog moves the axis, stop halts it."""
        home_all(linuxcnc_stub)

        cmd = linuxcnc_pb2.LinuxCNCCommand(
            teleop=linuxcnc_pb2.TeleopCommand(enable=True)
        )
        linuxcnc_stub.SendCommand(cmd)
        wait_complete(linuxcnc_stub)

        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        start_x = status.position.actual_position.x

        # Start continuous jog
        jog_cmd = linuxcnc_pb2.LinuxCNCCommand(
            jog=linuxcnc_pb2.JogCommand(
                type=linuxcnc_pb2.JOG_CONTINUOUS,
                is_joint=False,
                index=0,
                velocity=10.0,
            )
        )
        linuxcnc_stub.SendCommand(jog_cmd)

        # Brief delay to let it move
        time.sleep(0.5)

        # Stop jog
        stop_cmd = linuxcnc_pb2.LinuxCNCCommand(
            jog=linuxcnc_pb2.JogCommand(
                type=linuxcnc_pb2.JOG_STOP,
                is_joint=False,
                index=0,
            )
        )
        linuxcnc_stub.SendCommand(stop_cmd)

        # Verify position changed
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        assert abs(status.position.actual_position.x - start_x) > 0.1, (
            "Position should have changed after continuous jog"
        )

    def test_axis_jog_is_visible_in_velocity_not_inpos(self, linuxcnc_stub):
        """During an axis jog trajectory.inpos stays true; velocity is what shows motion."""
        home_all(linuxcnc_stub)
        linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
            teleop=linuxcnc_pb2.TeleopCommand(enable=True)
        ))
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.trajectory.motion_mode == linuxcnc_pb2.TRAJ_MODE_TELEOP,
            description="teleop mode",
        )

        linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
            jog=linuxcnc_pb2.JogCommand(
                type=linuxcnc_pb2.JOG_CONTINUOUS, is_joint=False, index=0, velocity=0.5
            )
        ))
        try:
            moving_status = wait_for_condition(
                linuxcnc_stub,
                lambda s: abs(s.axes[0].velocity) > 0.01,
                timeout=5.0,
                description="X axis moving",
            )
            assert moving_status.trajectory.inpos, (
                "documented behaviour: inpos stays true during an axis jog"
            )
            assert moving_status.trajectory.current_vel > 0.01
        finally:
            linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
                jog=linuxcnc_pb2.JogCommand(type=linuxcnc_pb2.JOG_STOP, is_joint=False, index=0)
            ))
        wait_for_condition(
            linuxcnc_stub,
            lambda s: abs(s.axes[0].velocity) < 0.001,
            description="X axis stopped",
        )

    def test_joint_jog_in_teleop_is_refused_by_linuxcnc_not_by_send_command(
        self, linuxcnc_stub
    ):
        """The server does not switch teleop: a joint jog in teleop is dispatched and ignored."""
        home_all(linuxcnc_stub)
        linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
            teleop=linuxcnc_pb2.TeleopCommand(enable=True)
        ))
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.trajectory.motion_mode == linuxcnc_pb2.TRAJ_MODE_TELEOP,
            description="teleop mode",
        )
        start_x = linuxcnc_stub.GetStatus(
            linuxcnc_pb2.GetStatusRequest()
        ).position.actual_position.x
        marker = f"e2e teleop marker {time.time_ns()}"
        reader, messages, stream_open = collect_stream_errors(linuxcnc_stub, marker)
        assert stream_open.wait(5.0)

        response = linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
            jog=linuxcnc_pb2.JogCommand(
                type=linuxcnc_pb2.JOG_INCREMENT, is_joint=True, index=0,
                velocity=1.0, increment=0.1,
            )
        ))
        # "Dispatched", even though LinuxCNC will refuse it.
        assert response.status == linuxcnc_pb2.RCS_DONE
        time.sleep(0.7)
        post_operator_error(linuxcnc_stub, marker)
        reader.join(timeout=10.0)

        end_x = linuxcnc_stub.GetStatus(
            linuxcnc_pb2.GetStatusRequest()
        ).position.actual_position.x
        assert abs(end_x - start_x) < 0.001, "the refused jog must not move the joint"
        refusals = [m.message for m in messages if "TELEOP" in m.message]
        assert refusals, f"expected LinuxCNC's refusal, got {[m.message for m in messages]}"


# ---------------------------------------------------------------------------
# Coolant Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2ECoolant:
    """Verify coolant commands."""

    def test_coolant_mist_on_off(self, linuxcnc_stub):
        """Mist coolant can be toggled on and off."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            coolant=linuxcnc_pb2.CoolantCommand(mist=True, flood=False)
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.io.mist == linuxcnc_pb2.COOLANT_ON,
            description="mist on",
        )
        assert status.io.mist == linuxcnc_pb2.COOLANT_ON

        # Turn off
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            coolant=linuxcnc_pb2.CoolantCommand(mist=False, flood=False)
        )
        linuxcnc_stub.SendCommand(cmd)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.io.mist == linuxcnc_pb2.COOLANT_OFF,
            description="mist off",
        )

    def test_coolant_flood_on_off(self, linuxcnc_stub):
        """Flood coolant can be toggled on and off."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            coolant=linuxcnc_pb2.CoolantCommand(mist=False, flood=True)
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.io.flood == linuxcnc_pb2.COOLANT_ON,
            description="flood on",
        )
        assert status.io.flood == linuxcnc_pb2.COOLANT_ON

        # Turn off
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            coolant=linuxcnc_pb2.CoolantCommand(mist=False, flood=False)
        )
        linuxcnc_stub.SendCommand(cmd)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.io.flood == linuxcnc_pb2.COOLANT_OFF,
            description="flood off",
        )


# ---------------------------------------------------------------------------
# Rapid Rate and Max Velocity Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2ERapidAndMaxvel:
    """Verify rapidrate and maxvel commands."""

    def test_rapidrate_override(self, linuxcnc_stub):
        """Rapid rate override changes trajectory.rapidrate."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            rapidrate=linuxcnc_pb2.RapidrateCommand(scale=0.5)
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: abs(s.trajectory.rapidrate - 0.5) < 0.01,
            description="rapidrate 50%",
        )
        assert abs(status.trajectory.rapidrate - 0.5) < 0.01

        # Restore
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            rapidrate=linuxcnc_pb2.RapidrateCommand(scale=1.0)
        )
        linuxcnc_stub.SendCommand(cmd)

    def test_maxvel_command(self, linuxcnc_stub):
        """Max velocity command changes trajectory.max_velocity."""
        # Read current max_velocity
        status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest())
        original_maxvel = status.trajectory.max_velocity

        new_maxvel = original_maxvel * 0.5
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            maxvel=linuxcnc_pb2.MaxVelCommand(velocity=new_maxvel)
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: abs(s.trajectory.max_velocity - new_maxvel) < 0.1,
            description="max_velocity changed",
        )
        assert abs(status.trajectory.max_velocity - new_maxvel) < 0.1

        # Restore
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            maxvel=linuxcnc_pb2.MaxVelCommand(velocity=original_maxvel)
        )
        linuxcnc_stub.SendCommand(cmd)


# ---------------------------------------------------------------------------
# Override Config Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EOverrideConfig:
    """Verify override configuration commands."""

    def test_disable_feed_override(self, linuxcnc_stub):
        """Disabling feed override is reflected in trajectory status."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            override_config=linuxcnc_pb2.OverrideConfigCommand(
                feed_override_enable=False,
                spindle_override_enable=True,
                feed_hold_enable=True,
                adaptive_feed_enable=False,
            )
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: not s.trajectory.feed_override_enabled,
            description="feed override disabled",
        )
        assert not status.trajectory.feed_override_enabled

        # Re-enable
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            override_config=linuxcnc_pb2.OverrideConfigCommand(
                feed_override_enable=True,
                spindle_override_enable=True,
                feed_hold_enable=True,
                adaptive_feed_enable=False,
            )
        )
        linuxcnc_stub.SendCommand(cmd)

    def test_disable_spindle_override(self, linuxcnc_stub):
        """Disabling spindle override is reflected in spindle status."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            override_config=linuxcnc_pb2.OverrideConfigCommand(
                feed_override_enable=True,
                spindle_override_enable=False,
                spindle=0,
                feed_hold_enable=True,
                adaptive_feed_enable=False,
            )
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: len(s.spindles) > 0 and not s.spindles[0].override_enabled,
            description="spindle override disabled",
        )
        assert not status.spindles[0].override_enabled

        # Re-enable
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            override_config=linuxcnc_pb2.OverrideConfigCommand(
                feed_override_enable=True,
                spindle_override_enable=True,
                spindle=0,
                feed_hold_enable=True,
                adaptive_feed_enable=False,
            )
        )
        linuxcnc_stub.SendCommand(cmd)


# ---------------------------------------------------------------------------
# Program Options Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EProgramOptions:
    """Verify optional_stop and block_delete commands."""

    def test_optional_stop(self, linuxcnc_stub):
        """Setting optional_stop is reflected in task status."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            program_options=linuxcnc_pb2.ProgramOptionsCommand(
                optional_stop=True, block_delete=False
            )
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.optional_stop,
            description="optional_stop enabled",
        )
        assert status.task.optional_stop

        # Restore
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            program_options=linuxcnc_pb2.ProgramOptionsCommand(
                optional_stop=False, block_delete=False
            )
        )
        linuxcnc_stub.SendCommand(cmd)

    def test_block_delete(self, linuxcnc_stub):
        """Setting block_delete is reflected in task status."""
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            program_options=linuxcnc_pb2.ProgramOptionsCommand(
                optional_stop=False, block_delete=True
            )
        )
        resp = linuxcnc_stub.SendCommand(cmd)
        assert resp.status != linuxcnc_pb2.RCS_ERROR, resp.error_message

        status = wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.block_delete,
            description="block_delete enabled",
        )
        assert status.task.block_delete

        # Restore
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            program_options=linuxcnc_pb2.ProgramOptionsCommand(
                optional_stop=False, block_delete=False
            )
        )
        linuxcnc_stub.SendCommand(cmd)


# ---------------------------------------------------------------------------
# HAL GetValue Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EHalGetValue:
    """Verify HAL GetValue RPC."""

    def test_get_value_known_pin(self, hal_stub):
        """GetValue for a known pin returns a value."""
        resp = hal_stub.GetValue(hal_pb2.GetValueCommand(name="motion.in-position"))
        assert resp.success, f"GetValue failed: {resp.error}"
        # motion.in-position is a bit (boolean) pin
        assert resp.type == hal_pb2.HAL_BIT

    def test_get_value_nonexistent(self, hal_stub):
        """GetValue for a nonexistent pin returns success=False."""
        resp = hal_stub.GetValue(hal_pb2.GetValueCommand(name="nonexistent.pin"))
        assert not resp.success


# ---------------------------------------------------------------------------
# HAL QueryParams Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EHalQueryParams:
    """Verify HAL QueryParams RPC."""

    def test_query_params_all(self, hal_stub):
        """QueryParams with wildcard returns params."""
        resp = hal_stub.QueryParams(hal_pb2.QueryParamsCommand(pattern="*"))
        assert resp.success, f"QueryParams failed: {resp.error}"
        # Sim config should have at least some parameters
        assert len(resp.params) > 0

    def test_query_params_filtered(self, hal_stub):
        """QueryParams with a filter pattern returns matching params."""
        resp = hal_stub.QueryParams(hal_pb2.QueryParamsCommand(pattern="motion-command-handler.*"))
        assert resp.success, f"QueryParams failed: {resp.error}"
        for param in resp.params:
            assert "motion-command-handler" in param.name, (
                f"Param {param.name} doesn't match filter"
            )


# ---------------------------------------------------------------------------
# HAL StreamStatus Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EHalStreamStatus:
    """Verify HAL StreamStatus RPC."""

    def test_hal_stream_status(self, hal_stub):
        """HAL StreamStatus yields updates with pins and components."""
        request = hal_pb2.HalStreamStatusRequest(interval_ms=200)
        count = 0
        stream = hal_stub.StreamStatus(request, timeout=10.0)
        try:
            for status in stream:
                assert len(status.pins) > 0
                assert len(status.components) > 0
                count += 1
                if count >= 3:
                    break
        finally:
            stream.cancel()
        assert count >= 3


# ---------------------------------------------------------------------------
# HAL SendCommand Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EHalSendCommand:
    """Verify HAL SendCommand RPC for query commands.

    Note: the query-style commands component_exists, component_ready, and
    pin_has_writer all go through SendCommand and return HalCommandResponse,
    but they do not all use identical success/error conventions:

    - component_exists and pin_has_writer: the server sets success=True for
      both positive and negative results, using the error field to communicate
      negative outcomes (e.g. "does not exist", "has no writer").
    - component_ready: the server returns success=False when the component
      does not exist, and success=True when it does (with the error field
      indicating whether it is ready).

    The tests in this class assume this behavior and should be updated if the
    RPC contract changes.
    """

    @staticmethod
    def _find_existing_component(hal_stub):
        """Try common HAL component names until we find one that exists.

        Note: hal.component_exists() uses the HAL-registered name which may
        differ from the derived names in QueryComponents (which are inferred
        from pin prefixes).
        """
        # Common component names in LinuxCNC sim configs
        candidates = ["halui", "motmod", "motion", "iocontrol.0", "iocontrol"]
        for name in candidates:
            cmd = hal_pb2.HalCommand(
                component_exists=hal_pb2.ComponentExistsCommand(name=name)
            )
            resp = hal_stub.SendCommand(cmd)
            if resp.success and resp.error == "":
                return name
        pytest.skip(f"No known HAL component found (tried: {candidates})")

    def test_hal_component_exists(self, hal_stub):
        """component_exists for a real component returns success with no error."""
        name = self._find_existing_component(hal_stub)
        cmd = hal_pb2.HalCommand(
            component_exists=hal_pb2.ComponentExistsCommand(name=name)
        )
        resp = hal_stub.SendCommand(cmd)
        assert resp.success
        assert resp.error == "", f"Expected no error for '{name}', got: {resp.error}"

    def test_hal_component_exists_nonexistent(self, hal_stub):
        """component_exists for a fake name returns success=True but error message."""
        cmd = hal_pb2.HalCommand(
            component_exists=hal_pb2.ComponentExistsCommand(name="nonexistent_component_xyz")
        )
        resp = hal_stub.SendCommand(cmd)
        assert resp.success
        assert "does not exist" in resp.error

    def test_hal_component_ready(self, hal_stub):
        """component_ready for a real component returns success."""
        name = self._find_existing_component(hal_stub)
        cmd = hal_pb2.HalCommand(
            component_ready=hal_pb2.ComponentReadyCommand(name=name)
        )
        resp = hal_stub.SendCommand(cmd)
        assert resp.success, f"component_ready failed for '{name}': {resp.error}"

    def test_hal_pin_has_writer(self, hal_stub):
        """pin_has_writer RPC returns a valid response for a known pin."""
        # Use motion.in-position — a well-known pin in any sim config.
        # We just verify the RPC succeeds and returns a meaningful response,
        # not the specific boolean value (which depends on signal connections).
        cmd = hal_pb2.HalCommand(
            pin_has_writer=hal_pb2.PinHasWriterCommand(name="motion.in-position")
        )
        resp = hal_stub.SendCommand(cmd)
        assert resp.success
        # Response should either be empty (has writer) or contain "has no writer"
        assert resp.error == "" or "has no writer" in resp.error


# ---------------------------------------------------------------------------
# HAL WatchValues Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestE2EHalWatchValues:
    """Verify HAL WatchValues RPC."""

    def test_watch_values_receives_updates(self, hal_stub, linuxcnc_stub):
        """WatchValues stream can be opened and delivers batches."""
        import threading

        home_all(linuxcnc_stub)

        request = hal_pb2.WatchRequest(
            names=["motion.in-position"],
            interval_ms=100,
        )
        stream = hal_stub.WatchValues(request)

        # Collect batches in a background thread with a hard timeout
        batches = []
        collect_done = threading.Event()

        def collect():
            try:
                for batch in stream:
                    batches.append(batch)
                    if len(batches) >= 2:
                        break
            except grpc.RpcError:
                pass
            finally:
                collect_done.set()

        t = threading.Thread(target=collect, daemon=True)
        t.start()

        # Trigger motion to generate value changes
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode for watch test",
        )
        cmd = linuxcnc_pb2.LinuxCNCCommand(
            mdi=linuxcnc_pb2.MdiCommand(command="G1 X2 F100")
        )
        linuxcnc_stub.SendCommand(cmd)

        # Wait up to 15s for at least one batch, then cancel
        collect_done.wait(timeout=15.0)
        stream.cancel()
        t.join(timeout=5.0)

        assert len(batches) >= 1, "Expected at least one ValueChangeBatch"

        # Wait for motion to complete
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE,
            description="interp idle after watch test",
        )


# ---------------------------------------------------------------------------
# A LinuxCNC task that does not answer
# ---------------------------------------------------------------------------

# LinuxCNC's task process. Freezing it with SIGSTOP is what a task that has
# stopped answering looks like to the server.
TASK_PROCESS_NAME = "milltask"
# How long the send has to have been out, and not back, before the other
# RPCs are tried. The send waits about 5 seconds for the frozen task.
SECONDS_BEFORE_PROBING = 1.0
# Deadline of each other RPC made during the freeze. They run at the same
# time, from SECONDS_BEFORE_PROBING on, so together they end by about 4 s,
# inside the send's 5 s wait. Generous, for a loaded runner; what is checked
# above all is that each answered before the send returned.
PROBE_DEADLINE_SECONDS = 3.0
# How long to wait for the queued command, and the state put back, after
# the task runs again.
SETTLE_SECONDS = 15.0
# LinuxCNC's buffers whose semaphores a stop of the task can land on.
LINUXCNC_BUFFER_NAMES = ("emcCommand", "emcStatus", "emcError")
# semctl's commands on Linux (linux/sem.h): the process that last changed the
# semaphore, and its value.
SEMCTL_GETPID = 11
SEMCTL_GETVAL = 12
# Longest hunt for a stop of the task that lands while it holds a buffer's
# semaphore. Measured on the 2.9.4 simulator, 1.5 to 2.0 % of stops do, and
# one try takes 2 to 25 ms, so a hunt finds one within a few seconds.
HUNT_SECONDS = 60.0
# How long the stopped task holds the status buffer in the stall test.
STALL_HOLD_SECONDS = 3.0
# Longest any call may take while the status buffer is held: the server
# reads the status with a 0.1 s timeout, and nothing else waits for it.
STALL_CALL_DEADLINE_SECONDS = 1.0


def task_process_ids():
    """Process ids of LinuxCNC's task on this host, found by name in /proc."""
    process_ids = []
    for process_directory in Path("/proc").glob("[0-9]*"):
        try:
            if (process_directory / "comm").read_text().strip() == TASK_PROCESS_NAME:
                process_ids.append(int(process_directory.name))
        except OSError:
            continue  # the process ended while it was being looked at
    return process_ids


def ini_file_of_process(process_id):
    """The resolved path after '-ini' on a process's command line, or None."""
    try:
        arguments = Path(f"/proc/{process_id}/cmdline").read_bytes().split(b"\0")
        working_directory = os.readlink(f"/proc/{process_id}/cwd")
    except OSError:
        return None
    arguments = [argument.decode(errors="replace") for argument in arguments]
    if "-ini" not in arguments[:-1]:
        return None
    ini_argument = arguments[arguments.index("-ini") + 1]
    return os.path.realpath(os.path.join(working_directory, ini_argument))


class SignalTarget:
    """
    One process to signal, through a pidfd (Linux 5.3 and newer): a signal
    can only reach the process the pidfd was opened for, even if its
    process id is reused. Without pidfd support there is no SignalTarget
    (PidfdUnavailable); a plain os.kill could reach a process that took
    the id over.
    """

    def __init__(self, process_id):
        self.process_id = process_id
        if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
            raise PidfdUnavailable("this Python has no os.pidfd_open")
        try:
            self._pidfd = os.pidfd_open(process_id)
        except ProcessLookupError:
            raise
        except OSError as open_error:
            raise PidfdUnavailable(f"pidfd_open failed: {open_error}") from open_error

    def send(self, signal_number):
        signal.pidfd_send_signal(self._pidfd, signal_number)

    def continue_if_alive(self):
        """SIGCONT; a task that has exited meanwhile needs none."""
        try:
            self.send(signal.SIGCONT)
        except ProcessLookupError:
            pass

    def close(self):
        if self._pidfd is not None:
            os.close(self._pidfd)
            self._pidfd = None


class PidfdUnavailable(Exception):
    """This system cannot open a pidfd, so a process cannot be signalled safely."""


# A gRPC target that is exactly one loopback endpoint: localhost, 127.x.x.x
# or [::1], with a port, optionally behind one of gRPC's dns:///, ipv4: or
# ipv6: schemes. Anything else (an address list, another authority, a name
# that resolves to loopback) does not match.
_LOOPBACK_GRPC_TARGET_PATTERN = re.compile(
    r"(?:dns:///|ipv4:)?(?:localhost|127\.\d{1,3}\.\d{1,3}\.\d{1,3}):\d{1,5}"
    r"|(?:dns:///|ipv6:)?\[::1\]:\d{1,5}"
)


def grpc_target_is_loopback(target):
    """
    Whether a gRPC target is exactly one endpoint on this host's loopback.

    Only the literal forms count (see _LOOPBACK_GRPC_TARGET_PATTERN);
    nothing is looked up, so a name that happens to resolve to loopback, an
    address list (ipv6:[::1]:1,[2001:db8::2]:1) or anything else counts as
    remote.
    """
    if not _LOOPBACK_GRPC_TARGET_PATTERN.fullmatch(target):
        return False
    address_match = re.search(r"127\.(\d+)\.(\d+)\.(\d+)", target)
    if address_match and any(int(part) > 255 for part in address_match.groups()):
        return False
    return int(target.rpartition(":")[2]) <= 65535


def process_start_time(process_id):
    """Field 22 of /proc/<pid>/stat (start time in clock ticks since boot), or None."""
    try:
        stat_text = Path(f"/proc/{process_id}/stat").read_text()
    except OSError:
        return None
    # The name (field 2) is in parentheses and may contain spaces; count
    # the fields after its closing parenthesis, which start at field 3.
    fields_after_name = stat_text.rpartition(")")[2].split()
    if len(fields_after_name) < 20:
        return None
    return fields_after_name[19]


def task_process_given_by_the_runner():
    """
    (pid, start time) from E2E_LINUXCNC_TASK_PID and
    E2E_LINUXCNC_TASK_START_TIME, or a skip.

    Freezing a process is only safe for the one whose simulator this run
    owns, and nothing the server reports ties it to a process: a name and an
    INI path are the same on another machine or in another container, and a
    loopback target can be a tunnel. So whoever started the simulator says
    which process it is, with its start time so that a process that took
    the id over later is told apart, and the target must also be on this
    host.
    """
    given_process_id = os.environ.get(E2E_LINUXCNC_TASK_PID_VARIABLE, "")
    given_start_time = os.environ.get(E2E_LINUXCNC_TASK_START_TIME_VARIABLE, "")
    if not given_process_id or not given_start_time:
        pytest.skip(
            f"Cannot freeze LinuxCNC's task: {E2E_LINUXCNC_TASK_PID_VARIABLE} and "
            f"{E2E_LINUXCNC_TASK_START_TIME_VARIABLE} are not both set. Set them to the "
            f"pid of the '{TASK_PROCESS_NAME}' of the simulator you started for this run "
            f"and to field 22 of its /proc/<pid>/stat, and only then"
        )
    if not given_process_id.isdigit() or int(given_process_id) <= 0:
        pytest.fail(
            f"{E2E_LINUXCNC_TASK_PID_VARIABLE}={given_process_id!r} is not a process id"
        )
    if not given_start_time.isdigit():
        pytest.fail(
            f"{E2E_LINUXCNC_TASK_START_TIME_VARIABLE}={given_start_time!r} is not a "
            f"start time (field 22 of /proc/<pid>/stat)"
        )
    if not grpc_target_is_loopback(E2E_TARGET):
        pytest.skip(
            f"Cannot freeze LinuxCNC's task: the gRPC target {E2E_TARGET!r} is not "
            f"exactly one of localhost, 127.x.x.x or [::1] with a port, so its "
            f"LinuxCNC need not be on this host"
        )
    return int(given_process_id), given_start_time


def task_of_this_linuxcnc(ini_filename):
    """
    The task process of the LinuxCNC the server talks to, or a skip.

    It must be the process E2E_LINUXCNC_TASK_PID names (with a loopback
    target, see task_process_given_by_the_runner) and have been started at
    E2E_LINUXCNC_TASK_START_TIME, be called TASK_PROCESS_NAME, be the only
    process of that name on this host, and its command line must name the
    INI file the server's status reports. The checks are made after the
    pidfd is opened, so they are about the process the pidfd will signal;
    without pidfd support the test skips. Nothing is signalled before they
    pass.
    """
    given_process_id, given_start_time = task_process_given_by_the_runner()
    candidates = task_process_ids()
    if candidates != [given_process_id]:
        pytest.skip(
            f"Cannot freeze LinuxCNC's task: expected one '{TASK_PROCESS_NAME}' "
            f"process on this host, pid {given_process_id} "
            f"({E2E_LINUXCNC_TASK_PID_VARIABLE}), found {candidates}"
        )
    try:
        target = SignalTarget(given_process_id)
    except ProcessLookupError:
        pytest.skip(f"Cannot freeze LinuxCNC's task: '{TASK_PROCESS_NAME}' ended")
    except PidfdUnavailable as unavailable:
        pytest.skip(
            f"Cannot freeze LinuxCNC's task: no pidfd ({unavailable}), and without "
            f"one a signal could reach a process that reused the id"
        )
    start_time_now = process_start_time(target.process_id)
    if start_time_now != given_start_time:
        target.close()
        pytest.skip(
            f"Cannot freeze LinuxCNC's task: pid {target.process_id} started at "
            f"{start_time_now}, not at {given_start_time} "
            f"({E2E_LINUXCNC_TASK_START_TIME_VARIABLE}): it is another process"
        )
    try:
        process_name = Path(f"/proc/{target.process_id}/comm").read_text().strip()
    except OSError:
        process_name = None
    if process_name != TASK_PROCESS_NAME:
        target.close()
        pytest.skip(
            f"Cannot freeze LinuxCNC's task: pid {target.process_id} is "
            f"{process_name!r} now, not '{TASK_PROCESS_NAME}'"
        )
    task_ini_file = ini_file_of_process(target.process_id)
    if not ini_filename or task_ini_file != os.path.realpath(ini_filename):
        target.close()
        pytest.skip(
            f"Cannot freeze LinuxCNC's task: '{TASK_PROCESS_NAME}' "
            f"(pid {target.process_id}) runs {task_ini_file!r}, the server's LinuxCNC "
            f"{ini_filename!r}"
        )
    return target


def linuxcnc_buffer_keys():
    """
    The keys of LinuxCNC's buffers (and of their semaphores), from the NML
    file the linuxcnc module names, else LinuxCNC's stock keys.
    """
    from linuxcnc_grpc import linuxcnc_instance

    try:
        import linuxcnc

        keys = linuxcnc_instance.nml_buffer_keys(linuxcnc.nmlfile)
    except Exception:
        keys = {}
    return {name: keys.get(name, linuxcnc_instance.DEFAULT_NML_BUFFER_KEYS[name]) for name in LINUXCNC_BUFFER_NAMES}


def semaphore_reader():
    """semctl(key, command) for LinuxCNC's semaphores, or None where it cannot be used."""
    import ctypes

    if not sys.platform.startswith("linux"):
        return None
    try:
        c_library = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None

    def read(semaphore_key, command):
        semaphore_id = c_library.semget(ctypes.c_int(semaphore_key).value, 0, 0)
        return None if semaphore_id < 0 else c_library.semctl(semaphore_id, 0, command)

    return read


def buffers_held_by(read_semaphore, buffer_keys, process_id):
    """
    Which buffers the (stopped) process holds: value 0 twice, 3 ms apart,
    and the process is the last one that changed the semaphore.
    """
    first_values = {name: read_semaphore(key, SEMCTL_GETVAL) for name, key in buffer_keys.items()}
    time.sleep(0.003)
    return {
        name for name, key in buffer_keys.items()
        if first_values[name] == 0
        and read_semaphore(key, SEMCTL_GETVAL) == 0
        and read_semaphore(key, SEMCTL_GETPID) == process_id
    }


def stop_task_holding_nothing(task):
    """
    SIGSTOP the task at a moment it holds none of LinuxCNC's buffers.

    A stop that lands while the task holds the status buffer makes the
    status unreadable for as long as the task is stopped (see
    TestE2EStatusBufferHeldByStoppedTask), which is not what a test of a
    task that does not answer is about. Where the semaphores cannot be
    read, the task is simply stopped.
    """
    import random

    read_semaphore = semaphore_reader()
    buffer_keys = linuxcnc_buffer_keys()
    if read_semaphore is None or read_semaphore(buffer_keys["emcStatus"], SEMCTL_GETVAL) is None:
        task.send(signal.SIGSTOP)
        return
    deadline = time.monotonic() + HUNT_SECONDS
    while True:
        task.send(signal.SIGSTOP)
        time.sleep(0.002)
        if not buffers_held_by(read_semaphore, buffer_keys, task.process_id):
            return
        task.send(signal.SIGCONT)
        if time.monotonic() > deadline:
            pytest.fail("Every stop of LinuxCNC's task landed while it held a buffer")
        time.sleep(random.uniform(0, 0.02))


def serial_reached(echo_serial_number, linuxcnc_serial):
    """Whether the echo serial is at or past the serial, as LinuxCNC compares them."""
    difference = (echo_serial_number - linuxcnc_serial + 2**31) % 2**32 - 2**31
    return difference >= 0


def settle_after_freeze(stub, send, outcome):
    """
    After the task runs again: let the queued command finish and put the
    mode back, whatever the test found. Records in ``outcome`` what it saw;
    never raises, so it cannot hide the test's own failure.
    """
    try:
        response = send.result(timeout=60)[0]
        outcome["response"] = response
        deadline = time.monotonic() + SETTLE_SECONDS
        while time.monotonic() < deadline:
            status = stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=5)
            if (
                response.HasField("linuxcnc_serial")
                and serial_reached(status.task.echo_serial_number, response.linuxcnc_serial)
                and status.task.task_mode == linuxcnc_pb2.MODE_MDI
            ):
                outcome["took_effect"] = True
                break
            time.sleep(STATE_POLL_INTERVAL)
    except Exception as settle_error:
        outcome["settle_error"] = repr(settle_error)
    try:
        outcome["mode_back"] = stub.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(
                mode=linuxcnc_pb2.ModeCommand(mode=linuxcnc_pb2.MODE_MANUAL)
            ),
            timeout=30,
        )
    except Exception as restore_error:
        outcome["restore_error"] = repr(restore_error)


@pytest.mark.e2e
class TestE2EUnresponsiveTask:
    """A command for a frozen task does not stall the rest of the server."""

    # Up to HUNT_SECONDS to freeze the task holding nothing, then 60 s RPC
    # deadlines and the settle after the thaw: near 300 s in the worst case.
    @pytest.mark.timeout(600)
    def test_frozen_task_blocks_only_the_command(self, linuxcnc_stub, grpc_channel):
        from concurrent import futures

        from grpc_health.v1 import health_pb2, health_pb2_grpc

        status_before = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=10)
        task = task_of_this_linuxcnc(status_before.task.ini_filename)
        health_stub = health_pb2_grpc.HealthStub(grpc_channel)
        mode_mdi = linuxcnc_pb2.LinuxCNCCommand(
            mode=linuxcnc_pb2.ModeCommand(mode=linuxcnc_pb2.MODE_MDI)
        )

        def timed(call):
            started = time.monotonic()
            result = call()
            finished = time.monotonic()
            return result, finished - started, finished

        try:
            stop_task_holding_nothing(task)
        except PermissionError:
            task.close()
            pytest.skip(
                f"Cannot freeze LinuxCNC's task: no permission to signal pid {task.process_id}"
            )
        except ProcessLookupError:
            task.close()
            pytest.skip(f"Cannot freeze LinuxCNC's task: pid {task.process_id} has ended")
        send = None
        rpc_pool = None
        probes = {}
        outcome = {}
        try:
            rpc_pool = futures.ThreadPoolExecutor(max_workers=4)
            send_submitted = time.monotonic()
            send = rpc_pool.submit(
                timed, lambda: linuxcnc_stub.SendCommand(mode_mdi, timeout=60)
            )
            # The send is blocked: it has been out for a while without
            # coming back. A frozen task cannot have echoed it.
            while time.monotonic() - send_submitted < SECONDS_BEFORE_PROBING:
                assert not send.done(), (
                    f"SendCommand came back although the task was frozen: {send.result()}"
                )
                time.sleep(0.05)
            # All at once, so their deadlines cannot add up past the send.
            probe_calls = {
                "GetServerInfo": lambda: linuxcnc_stub.GetServerInfo(
                    linuxcnc_pb2.GetServerInfoRequest(), timeout=PROBE_DEADLINE_SECONDS
                ),
                "GetStatus": lambda: linuxcnc_stub.GetStatus(
                    linuxcnc_pb2.GetStatusRequest(), timeout=PROBE_DEADLINE_SECONDS
                ),
                "health": lambda: health_stub.Check(
                    health_pb2.HealthCheckRequest(service=""), timeout=PROBE_DEADLINE_SECONDS
                ),
            }
            probe_futures = {
                probe_name: rpc_pool.submit(timed, probe_call)
                for probe_name, probe_call in probe_calls.items()
            }
            for probe_name, probe_future in probe_futures.items():
                probes[probe_name] = probe_future.result(timeout=60)
            response, send_seconds, send_finished = send.result(timeout=60)
        finally:
            # Each step runs whatever the one before did, and none of them
            # replaces the test's own failure.
            try:
                task.continue_if_alive()
            finally:
                try:
                    task.close()
                finally:
                    try:
                        if rpc_pool is not None:
                            rpc_pool.shutdown(wait=False)
                    finally:
                        if send is not None:
                            settle_after_freeze(linuxcnc_stub, send, outcome)

        # The other RPCs answered while the send was still waiting.
        for probe_name, (_, probe_seconds, probe_finished) in probes.items():
            assert probe_finished < send_finished, (
                f"{probe_name} answered only after the send ({probe_seconds:.3f}s)"
            )
        server_info = probes["GetServerInfo"][0]
        status = probes["GetStatus"][0]
        health = probes["health"][0]
        assert server_info.linuxcnc_connected
        assert status.task.task_mode == linuxcnc_pb2.MODE_MANUAL
        assert serial_reached(status.task.echo_serial_number, status_before.task.echo_serial_number)
        assert health.status == health_pb2.HealthCheckResponse.SERVING

        # LinuxCNC gave up waiting for the echo after about 5 seconds; the
        # command was written all the same.
        assert response.status == linuxcnc_pb2.RCS_DONE, response.error_message
        assert response.HasField("linuxcnc_serial")
        assert not serial_reached(status.task.echo_serial_number, response.linuxcnc_serial)
        assert response.HasField("acknowledged")
        assert response.acknowledged is False
        assert not response.not_sent
        assert send_seconds > 4.0, f"SendCommand took only {send_seconds:.3f}s"

        # The command stayed queued and ran once the task ran again.
        assert outcome.get("took_effect"), f"the queued mode change did not take effect: {outcome}"
        assert outcome["mode_back"].acknowledged is True, outcome


@pytest.mark.e2e
class TestE2EStatusBufferHeldByStoppedTask:
    """
    The task stopped while it holds the status buffer's semaphore (a natural
    stop, found by stopping and checking, as on the simulator 1.5 to 2.0 % of
    stops land there). The status cannot be read meanwhile; nothing else may
    wait for it, nothing may be answered from it, and the server must not
    reconnect.
    """

    # Up to HUNT_SECONDS of hunting, then the held calls and waits of 10 to 30 s.
    @pytest.mark.timeout(600)
    def test_status_unreadable_without_stall_or_reconnect(self, linuxcnc_stub, grpc_channel):
        import random

        from grpc_health.v1 import health_pb2, health_pb2_grpc

        status_before = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=10)
        read_semaphore = semaphore_reader()
        buffer_keys = linuxcnc_buffer_keys()
        if read_semaphore is None or read_semaphore(buffer_keys["emcStatus"], SEMCTL_GETVAL) is None:
            pytest.skip("Cannot read LinuxCNC's status semaphore on this host")
        health_stub = health_pb2_grpc.HealthStub(grpc_channel)
        sent = linuxcnc_stub.SendCommand(
            linuxcnc_pb2.LinuxCNCCommand(feedrate=linuxcnc_pb2.FeedrateCommand(scale=1.0)),
            timeout=30,
        )
        assert sent.status == linuxcnc_pb2.RCS_DONE and sent.HasField("linuxcnc_serial")
        wait_for_condition(
            linuxcnc_stub,
            lambda s: serial_reached(s.task.echo_serial_number, sent.linuxcnc_serial),
            description="the feed override taken",
        )
        task = task_of_this_linuxcnc(status_before.task.ini_filename)
        hit = False
        observed = {}
        try:
            deadline = time.monotonic() + HUNT_SECONDS
            tries = 0
            while time.monotonic() < deadline:
                try:
                    task.send(signal.SIGSTOP)
                except PermissionError:
                    pytest.skip(
                        f"Cannot freeze LinuxCNC's task: no permission to signal pid {task.process_id}"
                    )
                tries += 1
                time.sleep(0.002)
                if "emcStatus" in buffers_held_by(read_semaphore, buffer_keys, task.process_id):
                    hit = True
                    break
                task.send(signal.SIGCONT)
                time.sleep(random.uniform(0, 0.02))
            if not hit:
                pytest.skip(
                    f"No stop of LinuxCNC's task out of {tries} in {HUNT_SECONDS:.0f} s landed "
                    "while it held the status buffer"
                )
            stopped = time.monotonic()

            def timed(call):
                started = time.monotonic()
                try:
                    return call(), None, time.monotonic() - started
                except grpc.RpcError as rpc_error:
                    return None, rpc_error, time.monotonic() - started

            observed["info"] = timed(lambda: linuxcnc_stub.GetServerInfo(
                linuxcnc_pb2.GetServerInfoRequest(), timeout=STALL_CALL_DEADLINE_SECONDS))
            observed["status"] = timed(lambda: linuxcnc_stub.GetStatus(
                linuxcnc_pb2.GetStatusRequest(), timeout=STALL_CALL_DEADLINE_SECONDS))
            observed["health"] = timed(lambda: health_stub.Check(
                health_pb2.HealthCheckRequest(service="linuxcnc.LinuxCNCService"),
                timeout=STALL_CALL_DEADLINE_SECONDS))
            observed["wait"] = timed(lambda: linuxcnc_stub.WaitComplete(
                linuxcnc_pb2.WaitCompleteRequest(linuxcnc_serial=sent.linuxcnc_serial, timeout=0.5),
                timeout=STALL_CALL_DEADLINE_SECONDS + 0.5))
            observed["still_held"] = "emcStatus" in buffers_held_by(
                read_semaphore, buffer_keys, task.process_id
            )
            time.sleep(max(0.0, stopped + STALL_HOLD_SECONDS - time.monotonic()))
        finally:
            try:
                task.continue_if_alive()
            finally:
                task.close()
        status_after = first_status_within(linuxcnc_stub, seconds=5.0)
        wait_after = linuxcnc_stub.WaitComplete(
            linuxcnc_pb2.WaitCompleteRequest(linuxcnc_serial=sent.linuxcnc_serial, timeout=5),
            timeout=10,
        )
        info_after = linuxcnc_stub.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest(), timeout=5)

        assert observed["still_held"], "the task let go of the status buffer during the test"
        info, info_error, info_seconds = observed["info"]
        assert info_error is None and info.linuxcnc_connected, observed["info"]
        assert info_seconds < STALL_CALL_DEADLINE_SECONDS
        status, status_error, status_seconds = observed["status"]
        assert status is None, "a status was served while it could not be read"
        assert status_error.code() == grpc.StatusCode.UNAVAILABLE, status_error
        assert ("linuxcnc-grpc-reason", "status-unreadable") in (status_error.trailing_metadata() or ())
        assert status_seconds < STALL_CALL_DEADLINE_SECONDS
        health, health_error, _ = observed["health"]
        assert health_error is None
        assert health.status == health_pb2.HealthCheckResponse.SERVING
        wait, wait_error, _ = observed["wait"]
        assert wait_error is None, wait_error
        # Not answered from a status that could not be read.
        assert wait.status == linuxcnc_pb2.RCS_EXEC, wait
        # Afterwards: readable again, the serial still known (no reconnect).
        assert status_after is not None, "the status was not readable 5 s after the task ran again"
        assert status_after.task.task_state != 0
        assert serial_reached(status_after.task.echo_serial_number, sent.linuxcnc_serial)
        assert wait_after.status == linuxcnc_pb2.RCS_DONE, wait_after
        assert info_after.linuxcnc_connected


def first_status_within(stub, seconds):
    """The first status GetStatus returns within so many seconds, or None."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            return stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=2)
        except grpc.RpcError:
            time.sleep(0.05)
    return None


# ---------------------------------------------------------------------------
# Stops first
# ---------------------------------------------------------------------------

# Pacing of the frozen-task stop test (what happened is read from the
# answers, not assumed from these): the E-stop is sent this long after the
# blocked command, and the queued command just before it.
SECONDS_BEFORE_THE_STOP = 1.0
QUEUED_COMMAND_SECONDS = 0.3
# LinuxCNC waits about 5 s for the echo of each message; the E-stop's own
# RPC answers after the blocked command's wait and its own.
LINUXCNC_ECHO_WAIT = 5.0
# The two clients of the healthy test.
JOG_PAIRS = 30
SECONDS_A_JOG_RUNS = 0.05
SECONDS_FOR_A_JOG_TO_STOP = 2.0
STOPPED_VELOCITY = 1e-3

STOP_NOT_TAKEN_MESSAGE = "A stop has not been taken by LinuxCNC yet; the command was not sent"
STOP_OVERTOOK_COMMAND_MESSAGE = "A stop was issued; the command was not sent"


def stops_not_taken(stub):
    return stub.GetServerInfo(linuxcnc_pb2.GetServerInfoRequest(), timeout=5).stops_not_taken


# Rounds of the frozen-task stop test before it gives up on the order it needs.
FROZEN_STOP_ROUNDS = 3


def frozen_stop_round(linuxcnc_stub, ini_filename):
    """
    One round of TestE2EStopsFirst's frozen-task test: returns what was
    observed. On every way out the task runs again; if the E-stop was
    submitted, its RPC is waited for and then the server is read until it
    holds no stop (the E-stop taken); then the machine is put back on,
    checked. A failure to restore fails the round unless the round has
    already failed (then it is printed, so the first failure stays the one
    reported).
    """
    from concurrent import futures

    mode_mdi = linuxcnc_pb2.LinuxCNCCommand(
        mode=linuxcnc_pb2.ModeCommand(mode=linuxcnc_pb2.MODE_MDI)
    )
    e_stop = linuxcnc_pb2.LinuxCNCCommand(
        state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ESTOP)
    )

    def feed_override(scale):
        return linuxcnc_pb2.LinuxCNCCommand(feedrate=linuxcnc_pb2.FeedrateCommand(scale=scale))

    task = task_of_this_linuxcnc(ini_filename)
    rpc_pool = futures.ThreadPoolExecutor(max_workers=3)
    observed = {}
    stop_call = None
    round_failed = True
    try:
        try:
            stop_task_holding_nothing(task)
        except (PermissionError, ProcessLookupError) as signal_error:
            pytest.skip(f"Cannot freeze LinuxCNC's task: {signal_error}")
        blocked = rpc_pool.submit(linuxcnc_stub.SendCommand, mode_mdi, timeout=60)
        time.sleep(SECONDS_BEFORE_THE_STOP)
        assert not blocked.done(), f"the command came back from a frozen task: {blocked.result()}"
        queued = rpc_pool.submit(linuxcnc_stub.SendCommand, feed_override(0.8), timeout=60)
        time.sleep(QUEUED_COMMAND_SECONDS)
        stop_sent = time.monotonic()
        stop_call = rpc_pool.submit(linuxcnc_stub.SendCommand, e_stop, timeout=60)
        observed["queued_response"] = queued.result(timeout=60)
        observed["blocked_response"] = blocked.result(timeout=60)
        observed["stop_answer"] = stop_call.result(timeout=60)
        observed["stop_seconds"] = time.monotonic() - stop_sent
        # Still frozen: the E-stop is written and not taken.
        observed["counted_while_frozen"] = stops_not_taken(linuxcnc_stub)
        observed["refused"] = linuxcnc_stub.SendCommand(feed_override(1.0), timeout=30)
        task.continue_if_alive()
        round_failed = False
    finally:
        try:
            task.continue_if_alive()
        finally:
            task.close()
            rpc_pool.shutdown(wait=False)
        try:
            deadline = time.monotonic() + SETTLE_SECONDS
            if stop_call is not None:
                # The E-stop was submitted, so the machine is not put back on
                # until it has been taken. An RPC that answered ended after
                # the stop was written (or refused), and the hold is recorded
                # before that, so from then on a count of 0 means taken (or
                # never written); a count sampled earlier could be 0 because
                # the stop was not written yet. Its echo, where its serial is
                # known, also shows it taken.
                futures.wait([stop_call], timeout=max(0.0, deadline - time.monotonic()))
                assert stop_call.done(), "the E-stop's RPC did not end after the thaw"
                stop_serial = None
                if stop_call.exception() is not None:
                    # Ended by its client (a deadline, say), not by the server:
                    # once accepted, the stop is still written. Wait until it
                    # has been counted, so the wait below does not end at once.
                    while (
                        stops_not_taken(linuxcnc_stub) == 0
                        and time.monotonic() < deadline
                    ):
                        time.sleep(STATE_POLL_INTERVAL)
                elif stop_call.result().HasField("linuxcnc_serial"):
                    stop_serial = stop_call.result().linuxcnc_serial
                while True:
                    status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=10)
                    if stop_serial is not None and serial_reached(
                        status.task.echo_serial_number, stop_serial
                    ):
                        break
                    if stops_not_taken(linuxcnc_stub) == 0:
                        break
                    assert time.monotonic() < deadline, "the E-stop was not taken after the thaw"
                    time.sleep(STATE_POLL_INTERVAL)
            else:
                status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=10)
            observed["status_after"] = status
            observed["accepted_after"] = linuxcnc_stub.SendCommand(
                feed_override(1.0), timeout=30
            )
            ensure_machine_on(linuxcnc_stub)
            observed["restored"] = linuxcnc_stub.GetStatus(
                linuxcnc_pb2.GetStatusRequest(), timeout=10
            )
        except BaseException as restore_error:
            if not round_failed:
                raise
            print(f"could not restore the machine after the failed round: {restore_error!r}")
    return observed


@pytest.mark.e2e
class TestE2EStopsFirst:
    """A stop is answered within its bound, goes first, and holds the other commands."""

    # FROZEN_STOP_ROUNDS rounds, each up to HUNT_SECONDS to freeze the task
    # holding nothing, LinuxCNC's 5 s waits, 60 s RPC deadlines and SETTLE_SECONDS.
    @pytest.mark.timeout(900)
    def test_e_stop_behind_a_command_the_frozen_task_has_not_taken(
        self, linuxcnc_stub
    ):
        """
        The task is frozen (at a moment it holds none of LinuxCNC's
        buffers). A mode command is written and waits for the task; a feed
        override follows it; an E-stop comes. The E-stop is written next,
        right after the mode command's call returns; the feed override is
        refused without being written; the E-stop's RPC answers after
        LinuxCNC's own wait, written and not taken; while the task stays
        frozen the server counts it and refuses a command; once the task
        runs, the count is 0 and a command is accepted.

        The order is read from the answers, not assumed from the pauses
        between the sends: if a slow runner let the E-stop arrive before the
        mode command had its turn, the mode command is refused as overtaken
        and the round is run again, after the machine has been put back.
        """
        status_before = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=10)
        for _ in range(FROZEN_STOP_ROUNDS):
            observed = frozen_stop_round(linuxcnc_stub, status_before.task.ini_filename)
            if observed["blocked_response"].status == linuxcnc_pb2.RCS_DONE:
                break
        else:
            pytest.fail(
                f"In {FROZEN_STOP_ROUNDS} rounds the mode command never had its turn before "
                f"the E-stop arrived: {observed['blocked_response']}"
            )

        blocked_response = observed["blocked_response"]
        stop_answer = observed["stop_answer"]
        # Both calls waited for LinuxCNC's echo and gave up: written, not taken.
        assert blocked_response.acknowledged is False
        assert stop_answer.status == linuxcnc_pb2.RCS_DONE, stop_answer.error_message
        assert stop_answer.acknowledged is False
        # Written next: nothing went between the mode command and the E-stop.
        assert stop_answer.linuxcnc_serial == blocked_response.linuxcnc_serial + 1
        assert observed["stop_seconds"] > LINUXCNC_ECHO_WAIT
        # The feed override was not written: refused as overtaken if it was
        # waiting for the turn when the E-stop came, or held if it arrived
        # after it. Either way, nothing of it reached LinuxCNC.
        queued_response = observed["queued_response"]
        assert queued_response.status == linuxcnc_pb2.RCS_ERROR
        assert queued_response.not_sent
        assert queued_response.error_message in (
            STOP_OVERTOOK_COMMAND_MESSAGE, STOP_NOT_TAKEN_MESSAGE
        )
        assert observed["counted_while_frozen"] == 1
        refused = observed["refused"]
        assert refused.status == linuxcnc_pb2.RCS_ERROR
        assert refused.not_sent
        assert refused.error_message == STOP_NOT_TAKEN_MESSAGE
        # After the thaw: the mode command took effect first, the E-stop
        # after it, nothing is left untaken, and a command is accepted.
        status_after = observed["status_after"]
        assert status_after.task.task_state == linuxcnc_pb2.STATE_ESTOP
        assert status_after.task.task_mode == linuxcnc_pb2.MODE_MDI
        assert serial_reached(status_after.task.echo_serial_number, stop_answer.linuxcnc_serial)
        # The feed override never reached LinuxCNC.
        assert status_after.trajectory.feedrate != pytest.approx(0.8)
        assert observed["accepted_after"].status == linuxcnc_pb2.RCS_DONE
        # The machine was put back on (frozen_stop_round).
        assert observed["restored"].task.task_state == linuxcnc_pb2.STATE_ON

    def test_jog_pairs_and_a_streaming_client_lose_nothing_silently(self, linuxcnc_stub, grpc_channel):
        """
        One client streams feed overrides while another sends jog start and
        jog stop pairs. A feed override a jog stop overtakes is refused with
        not_sent; none is lost without saying so, and after every jog stop
        the axis stops.
        """
        home_all(linuxcnc_stub)
        linuxcnc_stub.SendCommand(linuxcnc_pb2.LinuxCNCCommand(
            teleop=linuxcnc_pb2.TeleopCommand(enable=True)
        ))
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.trajectory.motion_mode == linuxcnc_pb2.TRAJ_MODE_TELEOP,
            description="teleop mode",
        )
        streaming_stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(grpc_channel)
        jogging_channel = grpc.insecure_channel(E2E_TARGET)
        jogging_stub = linuxcnc_pb2_grpc.LinuxCNCServiceStub(jogging_channel)
        stop_streaming = threading.Event()
        streamed = []
        streaming_failures = []

        def stream_feed_overrides():
            index = 0
            try:
                while not stop_streaming.is_set():
                    streamed.append(streaming_stub.SendCommand(
                        linuxcnc_pb2.LinuxCNCCommand(
                            feedrate=linuxcnc_pb2.FeedrateCommand(scale=0.9 if index % 2 else 1.0)
                        ),
                        timeout=10,
                    ))
                    index += 1
            except BaseException as streaming_error:
                # Recorded and checked below: a thread's exception would
                # otherwise not fail the test.
                streaming_failures.append(streaming_error)

        jog_stop = linuxcnc_pb2.LinuxCNCCommand(
            jog=linuxcnc_pb2.JogCommand(type=linuxcnc_pb2.JOG_STOP, is_joint=False, index=0)
        )
        streaming_thread = threading.Thread(target=stream_feed_overrides)
        streaming_thread.start()
        jog_starts = []
        left_moving = []
        pairs_seen_moving = 0
        try:
            for pair in range(JOG_PAIRS):
                jog_start = jogging_stub.SendCommand(
                    linuxcnc_pb2.LinuxCNCCommand(jog=linuxcnc_pb2.JogCommand(
                        type=linuxcnc_pb2.JOG_CONTINUOUS, is_joint=False, index=0,
                        velocity=1.0 if pair % 2 == 0 else -1.0,
                    )),
                    timeout=10,
                )
                jog_starts.append(jog_start)
                time.sleep(SECONDS_A_JOG_RUNS)
                if jog_start.status == linuxcnc_pb2.RCS_DONE:
                    moving = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=5)
                    if abs(moving.axes[0].velocity) >= STOPPED_VELOCITY:
                        pairs_seen_moving += 1
                stop_response = jogging_stub.SendCommand(jog_stop, timeout=10)
                assert stop_response.status == linuxcnc_pb2.RCS_DONE, stop_response.error_message
                # Written (the axis stopping is checked by polling below).
                assert stop_response.HasField("linuxcnc_serial"), stop_response
                stopped_by = time.monotonic() + SECONDS_FOR_A_JOG_TO_STOP
                while True:
                    status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=5)
                    if abs(status.axes[0].velocity) < STOPPED_VELOCITY:
                        break
                    if time.monotonic() > stopped_by:
                        left_moving.append((pair, status.axes[0].velocity))
                        break
                    time.sleep(0.02)
        finally:
            stop_streaming.set()
            streaming_thread.join(30)
            final_stop = jogging_stub.SendCommand(jog_stop, timeout=10)
            jogging_channel.close()
            final_status = wait_for_condition(
                linuxcnc_stub,
                lambda s: abs(s.axes[0].velocity) < STOPPED_VELOCITY,
                timeout=SECONDS_FOR_A_JOG_TO_STOP,
                description="the axis stopped after the final jog stop",
            )
            feed_restored = linuxcnc_stub.SendCommand(
                linuxcnc_pb2.LinuxCNCCommand(feedrate=linuxcnc_pb2.FeedrateCommand(scale=1.0)),
                timeout=10,
            )

        assert final_stop.status == linuxcnc_pb2.RCS_DONE, final_stop.error_message
        assert abs(final_status.axes[0].velocity) < STOPPED_VELOCITY
        assert feed_restored.status == linuxcnc_pb2.RCS_DONE, feed_restored.error_message
        assert not streaming_failures, f"the streaming client failed: {streaming_failures[0]!r}"
        assert not left_moving, f"the axis was left moving after a jog stop: {left_moving}"
        # The jog stops stopped something: most jogs were seen moving first.
        assert pairs_seen_moving >= JOG_PAIRS // 2, f"only {pairs_seen_moving} jogs seen moving"
        assert streamed, "the streaming client sent nothing"
        accepted_serials = []
        for response in streamed + jog_starts:
            if response.status == linuxcnc_pb2.RCS_DONE:
                assert response.HasField("linuxcnc_serial"), response
                accepted_serials.append(response.linuxcnc_serial)
                continue
            assert response.status == linuxcnc_pb2.RCS_ERROR and response.not_sent, response
            assert response.error_message in (
                STOP_OVERTOOK_COMMAND_MESSAGE, STOP_NOT_TAKEN_MESSAGE
            ), response.error_message
        # Every accepted command was taken: LinuxCNC's task takes its queue
        # in order, so an echo at or past the highest accepted serial covers
        # them all.
        highest_accepted = max(accepted_serials)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: serial_reached(s.task.echo_serial_number, highest_accepted),
            description="every accepted command taken",
        )
# WebSocket Bridge Tests
# ---------------------------------------------------------------------------

# Deadline for every unary call through the bridge. The Python WebSocket
# client has no timeout of its own while it waits for a frame, so every call
# carries a deadline and every stream is read in a thread with a bounded join.
WEBSOCKET_CALL_TIMEOUT = 10.0

# How quickly an E-stop sent through the bridge must be answered while a
# stream and a long WaitComplete run on the same connection. On the simulator
# a state command is answered in milliseconds; LinuxCNC gives up on a task
# that does not echo after about 5 s, so this bound also stays below that.
WEBSOCKET_ESTOP_RESPONSE_BOUND_SECONDS = 3.0

# Timeout of the probe wait sent after the long WaitComplete in the E-stop
# test: long enough that an RCS_EXEC after it means the server waited on a
# running dwell, short beside the 20 s dwell.
WAIT_PROBE_TIMEOUT_SECONDS = 0.5


def start_websocket_stream_reader(websocket_stream):
    """
    Iterate a WebSocketStream in a daemon thread.

    Returns (reader_thread, received_messages, stream_outcome). received_messages
    grows as messages arrive; stream_outcome["error"] is set to the
    WebSocketRpcError the stream ended with, if any.
    """
    from linuxcnc_grpc.websocket_client import WebSocketRpcError

    received_messages = []
    stream_outcome = {}

    def read_stream():
        try:
            for message in websocket_stream:
                received_messages.append(message)
        except WebSocketRpcError as stream_error:
            stream_outcome["error"] = stream_error

    reader_thread = threading.Thread(
        target=read_stream, name="e2e-websocket-stream-reader", daemon=True
    )
    reader_thread.start()
    return reader_thread, received_messages, stream_outcome


def wait_until(predicate, timeout, description):
    """Poll predicate() until it is true or fail after timeout seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail(f"Timed out after {timeout}s waiting for {description}")


@pytest.mark.e2e
class TestE2EWebSocketBridge:
    """The API through the server's WebSocket bridge (--websocket-port)."""

    def test_get_status_matches_grpc(self, linuxcnc_stub, websocket_client):
        """GetStatus over WebSocket reports the same machine as GetStatus over gRPC."""
        from linuxcnc_grpc.websocket_client import LinuxCNCWebSocketStub

        websocket_stub = LinuxCNCWebSocketStub(websocket_client)
        grpc_status = linuxcnc_stub.GetStatus(linuxcnc_pb2.GetStatusRequest(), timeout=5.0)
        websocket_status = websocket_stub.GetStatus(
            linuxcnc_pb2.GetStatusRequest(), timeout=WEBSOCKET_CALL_TIMEOUT
        )

        def machine_facts(status):
            # Fields that do not change between two calls on an idle machine.
            return {
                "version": status.version,
                "ini_filename": status.task.ini_filename,
                "task_state": status.task.task_state,
                "task_mode": status.task.task_mode,
                "joint_count": status.trajectory.joints,
                "spindle_count": status.trajectory.spindles,
                "axis_mask": status.trajectory.axis_mask,
                "linear_units": status.trajectory.linear_units,
                "angular_units": status.trajectory.angular_units,
                "kinematics_type": status.trajectory.kinematics_type,
                "joint_numbers": [joint.joint_number for joint in status.joints],
                "listed_spindle_count": len(status.spindles),
            }

        assert machine_facts(websocket_status) == machine_facts(grpc_status)
        assert websocket_status.task.task_state == linuxcnc_pb2.STATE_ON
        assert len(websocket_status.joints) >= 3

    def test_stream_status_yields_updates_and_stops_on_cancel(self, websocket_client):
        """StreamStatus delivers several updates and ends CANCELLED after cancel()."""
        from linuxcnc_grpc.websocket_client import LinuxCNCWebSocketStub

        websocket_stub = LinuxCNCWebSocketStub(websocket_client)
        # The deadline is only a backstop: it ends the stream with
        # DEADLINE_EXCEEDED, which the assertion below tells apart.
        status_stream = websocket_stub.StreamStatus(
            linuxcnc_pb2.StreamStatusRequest(interval_ms=100), timeout=30.0
        )
        reader_thread, received_statuses, stream_outcome = start_websocket_stream_reader(
            status_stream
        )
        try:
            wait_until(
                lambda: len(received_statuses) >= 3,
                timeout=10.0,
                description="three StreamStatus updates over WebSocket",
            )
            cancel_started = time.monotonic()
            status_stream.cancel()
            reader_thread.join(timeout=10.0)
            seconds_to_end = time.monotonic() - cancel_started
        finally:
            status_stream.cancel()
            reader_thread.join(timeout=10.0)

        assert not reader_thread.is_alive(), "the stream did not end after cancel()"
        assert "error" in stream_outcome, "the stream ended OK instead of CANCELLED"
        assert stream_outcome["error"].code == grpc.StatusCode.CANCELLED, (
            stream_outcome["error"]
        )
        assert seconds_to_end < 5.0
        assert all(
            status.task.task_state == linuxcnc_pb2.STATE_ON for status in received_statuses
        )

    def test_hal_query_pins_matches_grpc(self, hal_stub, websocket_client):
        """A HalService call through the bridge returns the pins gRPC returns."""
        from linuxcnc_grpc.websocket_client import HalWebSocketStub

        hal_websocket_stub = HalWebSocketStub(websocket_client)
        pin_query = hal_pb2.QueryPinsCommand(pattern="motion.*")
        websocket_response = hal_websocket_stub.QueryPins(
            pin_query, timeout=WEBSOCKET_CALL_TIMEOUT
        )
        grpc_response = hal_stub.QueryPins(pin_query, timeout=5.0)

        websocket_pin_names = sorted(pin.name for pin in websocket_response.pins)
        assert websocket_pin_names, "no motion.* pins over WebSocket"
        assert websocket_pin_names == sorted(pin.name for pin in grpc_response.pins)

    def test_unary_error_status_passes_through(self, linuxcnc_stub, websocket_client):
        """ReadFile of a missing file is NOT_FOUND over WebSocket, as over gRPC."""
        from linuxcnc_grpc.websocket_client import LinuxCNCWebSocketStub, WebSocketRpcError

        websocket_stub = LinuxCNCWebSocketStub(websocket_client)
        missing_file_request = linuxcnc_pb2.ReadFileRequest(
            filename=f"e2e_websocket_missing_{time.time_ns()}.ngc"
        )
        with pytest.raises(WebSocketRpcError) as websocket_error_info:
            websocket_stub.ReadFile(missing_file_request, timeout=WEBSOCKET_CALL_TIMEOUT)
        with pytest.raises(grpc.RpcError) as grpc_error_info:
            linuxcnc_stub.ReadFile(missing_file_request, timeout=5.0)

        assert websocket_error_info.value.code == grpc.StatusCode.NOT_FOUND
        assert grpc_error_info.value.code() == grpc.StatusCode.NOT_FOUND
        assert websocket_error_info.value.details == grpc_error_info.value.details()

    def test_stream_error_status_passes_through(self, websocket_client):
        """HAL WatchValues with no names ends INVALID_ARGUMENT over WebSocket."""
        from linuxcnc_grpc.websocket_client import HalWebSocketStub

        hal_websocket_stub = HalWebSocketStub(websocket_client)
        watch_stream = hal_websocket_stub.WatchValues(
            hal_pb2.WatchRequest(names=[], interval_ms=100), timeout=WEBSOCKET_CALL_TIMEOUT
        )
        reader_thread, received_batches, stream_outcome = start_websocket_stream_reader(
            watch_stream
        )
        reader_thread.join(timeout=WEBSOCKET_CALL_TIMEOUT + 5.0)
        if reader_thread.is_alive():
            watch_stream.cancel()
            reader_thread.join(timeout=5.0)
            pytest.fail("WatchValues with no names did not end")

        assert received_batches == []
        assert "error" in stream_outcome, "WatchValues with no names ended OK"
        assert stream_outcome["error"].code == grpc.StatusCode.INVALID_ARGUMENT, (
            stream_outcome["error"]
        )

    def test_estop_is_answered_while_a_stream_and_a_wait_run_on_the_connection(
        self, linuxcnc_stub, websocket_client
    ):
        """
        The safety property of the bridge: one call never waits behind another.

        With a StreamStatus and a WaitComplete (on a 20 s dwell, with a 60 s
        timeout) open on one WebSocket connection, an E-stop SendCommand on
        that same connection is answered promptly and the status shows E-stop.

        What it proves about the overlap: the long wait's start frame was
        with the connection before a short probe wait on the same dwell was
        sent; the bridge reads a connection's frames in order and forwards a
        WaitComplete as it reads it, so the long wait had been forwarded to
        the server when the probe was answered, and the probe's RCS_EXEC
        after its full timeout shows the dwell still running there. The long
        wait then answers only after the E-stop was sent, with a command
        status rather than its timeout. What it does not observe is the
        server's handler for the long wait starting: nothing reports that.
        That it was running is inferred from the order the bridge's channel
        sends calls in and the gRPC server's free workers taking them in
        turn. The strict property, a stop answered while waits hold every
        place, is tested against a backend that holds them at a barrier
        (test_ten_waits_do_not_keep_a_stop_from_being_answered in
        tests/test_websocket_bridge.py).
        """
        from linuxcnc_grpc.websocket_client import LinuxCNCWebSocketStub

        websocket_stub = LinuxCNCWebSocketStub(websocket_client)

        home_all(linuxcnc_stub)
        send_mode_command(linuxcnc_stub, linuxcnc_pb2.MODE_MDI)
        wait_for_condition(
            linuxcnc_stub,
            lambda s: s.task.task_mode == linuxcnc_pb2.MODE_MDI,
            description="MDI mode for the WebSocket E-stop test",
        )

        status_stream = websocket_stub.StreamStatus(
            linuxcnc_pb2.StreamStatusRequest(interval_ms=100), timeout=120.0
        )
        stream_reader_thread, streamed_statuses, _stream_outcome = (
            start_websocket_stream_reader(status_stream)
        )
        wait_outcome = {}

        def read_the_wait_answer(wait_call):
            # WaitComplete is unary; started with call_stream (see below), its
            # answer is the one message of the call.
            try:
                wait_outcome["responses"] = list(wait_call)
            except Exception as wait_error:
                wait_outcome["error"] = wait_error
            wait_outcome["answered_at"] = time.monotonic()

        wait_call = None
        wait_thread = None
        try:
            wait_until(
                lambda: len(streamed_statuses) >= 1,
                timeout=10.0,
                description="a StreamStatus update over WebSocket",
            )

            # Longer than every bound below, so the wait is still open when
            # the E-stop goes out.
            dwell_response = websocket_stub.SendCommand(
                linuxcnc_pb2.LinuxCNCCommand(mdi=linuxcnc_pb2.MdiCommand(command="G4 P20")),
                timeout=WEBSOCKET_CALL_TIMEOUT,
            )
            assert dwell_response.status != linuxcnc_pb2.RCS_ERROR, dwell_response.error_message
            assert dwell_response.HasField("linuxcnc_serial")

            # call_stream returns once the start frame is with the
            # connection, which call_unary (blocking until the answer) does
            # not tell its caller. That is what orders it before the probe.
            dwell_serial = dwell_response.linuxcnc_serial
            wait_call = websocket_client.call_stream(
                "/linuxcnc.LinuxCNCService/WaitComplete",
                linuxcnc_pb2.WaitCompleteRequest(linuxcnc_serial=dwell_serial, timeout=60.0),
                linuxcnc_pb2.CommandResponse,
                timeout=90.0,
            )
            wait_started = time.monotonic()
            wait_thread = threading.Thread(
                target=read_the_wait_answer,
                args=(wait_call,),
                name="e2e-websocket-wait-complete",
                daemon=True,
            )
            wait_thread.start()

            # The probe: a second wait on the dwell, sent after the long one
            # on the same connection, with a short timeout. The bridge reads
            # a connection's frames in order and hands a WaitComplete on to
            # the server as it reads it, so by the time the probe is answered
            # the long wait has been forwarded, and RCS_EXEC after the probe's
            # whole timeout says the dwell was still running on the server
            # then: the long wait cannot have finished by itself.
            probe_started = time.monotonic()
            probe_response = websocket_stub.WaitComplete(
                linuxcnc_pb2.WaitCompleteRequest(
                    linuxcnc_serial=dwell_serial, timeout=WAIT_PROBE_TIMEOUT_SECONDS
                ),
                timeout=WEBSOCKET_CALL_TIMEOUT,
            )
            probe_seconds = time.monotonic() - probe_started
            assert probe_response.status == linuxcnc_pb2.RCS_EXEC, (
                f"the probe wait on the dwell answered {probe_response.status} "
                f"({probe_response.error_message!r}): the dwell is not running"
            )
            assert probe_seconds >= WAIT_PROBE_TIMEOUT_SECONDS * 0.9, (
                f"the probe wait answered RCS_EXEC after {probe_seconds:.2f}s, before "
                f"its {WAIT_PROBE_TIMEOUT_SECONDS}s timeout"
            )
            assert wait_thread.is_alive(), (
                f"WaitComplete on the dwell ended early: {wait_outcome}"
            )
            assert stream_reader_thread.is_alive(), "StreamStatus ended early"

            estop_started = time.monotonic()
            estop_response = websocket_stub.SendCommand(
                linuxcnc_pb2.LinuxCNCCommand(
                    state=linuxcnc_pb2.StateCommand(state=linuxcnc_pb2.STATE_ESTOP)
                ),
                timeout=WEBSOCKET_CALL_TIMEOUT,
            )
            estop_response_seconds = time.monotonic() - estop_started

            assert estop_response.status != linuxcnc_pb2.RCS_ERROR, estop_response.error_message
            assert estop_response_seconds < WEBSOCKET_ESTOP_RESPONSE_BOUND_SECONDS, (
                f"E-stop took {estop_response_seconds:.2f}s to be answered"
            )

            wait_for_condition(
                websocket_stub,
                lambda s: s.task.task_state == linuxcnc_pb2.STATE_ESTOP,
                description="E-stop in GetStatus over WebSocket",
            )
            wait_until(
                lambda: any(
                    status.task.task_state == linuxcnc_pb2.STATE_ESTOP
                    for status in streamed_statuses
                ),
                timeout=5.0,
                description="E-stop in the StreamStatus updates",
            )

            # E-stop ends the dwell, so the long wait answers soon after it:
            # with a status of the command (RCS_DONE or RCS_ERROR, which one
            # is not asserted), not its 60 s timeout (RCS_EXEC), and long
            # before the 20 s dwell would have ended.
            wait_thread.join(timeout=10.0)
            assert not wait_thread.is_alive(), "WaitComplete did not end after the E-stop"
            assert "error" not in wait_outcome, wait_outcome
            assert len(wait_outcome["responses"]) == 1, wait_outcome
            wait_status = wait_outcome["responses"][0].status
            assert wait_status in (linuxcnc_pb2.RCS_DONE, linuxcnc_pb2.RCS_ERROR), wait_outcome
            assert wait_outcome["answered_at"] > estop_started
            assert wait_outcome["answered_at"] - wait_started < 15.0, (
                f"WaitComplete answered {wait_outcome['answered_at'] - wait_started:.1f}s "
                f"after it was started"
            )
        finally:
            status_stream.cancel()
            stream_reader_thread.join(timeout=10.0)
            if wait_thread is not None:
                wait_call.cancel()
                wait_thread.join(timeout=10.0)
            # Recovery goes over gRPC, so it does not depend on the bridge.
            # E-stop again in case the test failed before its own: that ends
            # the dwell, and ensure_machine_on resets it as for every test.
            send_state_command(linuxcnc_stub, linuxcnc_pb2.STATE_ESTOP)
            wait_for_condition(
                linuxcnc_stub,
                lambda s: s.task.interp_state == linuxcnc_pb2.INTERP_IDLE,
                description="interpreter idle after the WebSocket E-stop test",
            )
            ensure_machine_on(linuxcnc_stub)
