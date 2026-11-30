"""
The one list of commands that can only stop something.

Imported by the LinuxCNC servicer, the WebSocket bridge and the Python
WebSocket client, so it imports neither `linuxcnc`, the services nor grpc.

The browser client has a copy in TypeScript, read from the encoded request
(packages/node/src/browser/stop-commands.ts): change the two together.
"""

from google.protobuf.message import DecodeError

from linuxcnc_pb import linuxcnc_pb2


def only_stops_things(request: linuxcnc_pb2.LinuxCNCCommand) -> bool:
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


def encoded_request_only_stops_things(request_bytes: bytes) -> bool:
    """
    Whether an encoded LinuxCNCService.SendCommand request only stops
    something (`only_stops_things`). A request that does not decode is not a
    stop.

    The one judgement of encoded requests: the WebSocket bridge decides with
    it which calls its connection's end must not cancel and which `cancel`
    frames it ignores, and the Python WebSocket client which calls nothing
    its caller does takes back.
    """
    try:
        command = linuxcnc_pb2.LinuxCNCCommand.FromString(request_bytes)
    except DecodeError:
        return False
    return only_stops_things(command)
