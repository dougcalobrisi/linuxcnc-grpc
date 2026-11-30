"""
The one list of stops, checked against the browser client's copy.

`only_stops_things` (src/linuxcnc_grpc/stop_commands.py) is what the server
and the bridge use; the browser client reads the same answer from the
encoded request (packages/node/src/browser/stop-commands.ts). Both suites run
the vectors in tests/fixtures/stop_command_vectors.json, and this file also
checks the field numbers and wire types the TypeScript copy hard-codes
against linuxcnc_pb2, so a proto change that moves them fails here.
"""

import json
import re
from pathlib import Path

import pytest
from google.protobuf import json_format
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.message import DecodeError

from linuxcnc_pb import linuxcnc_pb2
from linuxcnc_grpc.stop_commands import only_stops_things

REPOSITORY = Path(__file__).resolve().parent.parent
VECTORS_PATH = REPOSITORY / "tests" / "fixtures" / "stop_command_vectors.json"
TYPESCRIPT_STOP_COMMANDS = REPOSITORY / "packages" / "node" / "src" / "browser" / "stop-commands.ts"

WIRE_TYPE_VARINT = 0
WIRE_TYPE_LENGTH_DELIMITED = 2

VECTORS = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))["cases"]


def _judged_by_the_server(request_bytes: bytes) -> bool:
    """What the bridge decides: bytes that do not decode are not a stop."""
    try:
        request = linuxcnc_pb2.LinuxCNCCommand.FromString(request_bytes)
    except DecodeError:
        return False
    return only_stops_things(request)


def _typescript_source() -> str:
    return TYPESCRIPT_STOP_COMMANDS.read_text(encoding="utf-8")


def _typescript_number_constant(name: str) -> int:
    match = re.search(rf"^const {name} = (\d+);", _typescript_source(), re.MULTILINE)
    assert match, f"{name} not found in {TYPESCRIPT_STOP_COMMANDS.name}"
    return int(match.group(1))


def _wire_type(field: FieldDescriptor) -> int:
    if field.type in (FieldDescriptor.TYPE_STRING, FieldDescriptor.TYPE_BYTES, FieldDescriptor.TYPE_MESSAGE):
        return WIRE_TYPE_LENGTH_DELIMITED
    if field.type in (FieldDescriptor.TYPE_BOOL, FieldDescriptor.TYPE_INT32, FieldDescriptor.TYPE_ENUM):
        return WIRE_TYPE_VARINT
    raise AssertionError(f"{field.full_name}: wire type of type {field.type} not handled here")


def _oneof_fields(message_descriptor, oneof_name: str):
    return message_descriptor.oneofs_by_name[oneof_name].fields


def test_the_vectors_cover_stops_and_other_commands():
    answers = [case["only_stops_things"] for case in VECTORS]
    assert True in answers and False in answers
    assert len({case["name"] for case in VECTORS}) == len(VECTORS)


@pytest.mark.parametrize("case", VECTORS, ids=[case["name"] for case in VECTORS])
def test_only_stops_things_gives_the_recorded_answer(case):
    assert _judged_by_the_server(bytes.fromhex(case["hex"])) is case["only_stops_things"]


def test_a_divergence_only_makes_the_browser_client_treat_more_requests_as_stops():
    # A documented divergence may only be "the server says no, the browser
    # client says stop" (the request jumps the queue and the server refuses
    # it). The other direction would leave a stop in the ordinary lane, so it
    # can never be recorded as a known divergence.
    for case in VECTORS:
        assert ("browser_client_answers" in case) == ("divergence" in case), case["name"]
        if "browser_client_answers" in case:
            assert case["only_stops_things"] is False, case["name"]
            assert case["browser_client_answers"] is True, case["name"]
            assert case["divergence"].strip(), case["name"]


@pytest.mark.parametrize(
    "case",
    [case for case in VECTORS if "command" in case],
    ids=[case["name"] for case in VECTORS if "command" in case],
)
def test_a_typed_case_is_linuxcnc_pb2s_encoding_of_its_command(case):
    request = json_format.ParseDict(case["command"], linuxcnc_pb2.LinuxCNCCommand())
    assert request.SerializeToString().hex() == case["hex"]


def test_the_command_oneof_range_is_the_one_the_browser_client_reads():
    members = _oneof_fields(linuxcnc_pb2.LinuxCNCCommand.DESCRIPTOR, "command")
    numbers = sorted(field.number for field in members)
    assert numbers[0] == _typescript_number_constant("FIRST_COMMAND_FIELD")
    assert numbers[-1] == _typescript_number_constant("LAST_COMMAND_FIELD")
    # The client takes every number in the range as a member sent as a
    # message: no gap, and nothing in it that is not a message.
    assert numbers == list(range(numbers[0], numbers[-1] + 1))
    assert all(field.type == FieldDescriptor.TYPE_MESSAGE for field in members)


@pytest.mark.parametrize(
    "constant, member",
    [("STATE_FIELD", "state"), ("JOG_FIELD", "jog"), ("SPINDLE_FIELD", "spindle"), ("PROGRAM_FIELD", "program")],
)
def test_the_judged_members_have_the_browser_clients_field_numbers(constant, member):
    field = linuxcnc_pb2.LinuxCNCCommand.DESCRIPTOR.fields_by_name[member]
    assert field.containing_oneof.name == "command"
    assert field.number == _typescript_number_constant(constant)


@pytest.mark.parametrize(
    "message, field_name",
    [
        (linuxcnc_pb2.StateCommand, "state"),
        (linuxcnc_pb2.JogCommand, "type"),
        (linuxcnc_pb2.SpindleControlCommand, "command"),
    ],
)
def test_the_judged_enum_is_field_one_of_its_message(message, field_name):
    field = message.DESCRIPTOR.fields_by_name[field_name]
    assert field.number == _typescript_number_constant("FIRST_FIELD")
    assert field.type == FieldDescriptor.TYPE_ENUM


def test_the_program_command_table_is_the_protos():
    table = re.search(
        r"PROGRAM_COMMAND_FIELD_WIRE_TYPES: Record<number, number> = \{(.*?)\};",
        _typescript_source(),
        re.DOTALL,
    )
    assert table, "PROGRAM_COMMAND_FIELD_WIRE_TYPES not found"
    wire_type_values = {
        "WIRE_TYPE_VARINT": WIRE_TYPE_VARINT,
        "WIRE_TYPE_LENGTH_DELIMITED": WIRE_TYPE_LENGTH_DELIMITED,
    }
    typescript_table = {
        int(number): (wire_type_values[wire_type], name)
        for number, wire_type, name in re.findall(r"(\d+): (\w+), // (\w+)", table.group(1))
    }
    proto_table = {
        field.number: (_wire_type(field), field.name)
        for field in _oneof_fields(linuxcnc_pb2.ProgramCommand.DESCRIPTOR, "command")
    }
    assert typescript_table == proto_table

    fields = linuxcnc_pb2.ProgramCommand.DESCRIPTOR.fields_by_name
    assert fields["pause"].number == _typescript_number_constant("PROGRAM_PAUSE_FIELD")
    assert fields["abort"].number == _typescript_number_constant("PROGRAM_ABORT_FIELD")
