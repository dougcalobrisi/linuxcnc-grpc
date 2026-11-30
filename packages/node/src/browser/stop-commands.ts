/**
 * Which LinuxCNCService.SendCommand requests only stop something: the same
 * list as `only_stops_things` in src/linuxcnc_grpc/stop_commands.py, which
 * the server and the bridge use. Keep the two the same.
 *
 * The browser client uses it to send a stop ahead of the frames waiting in
 * its outgoing queue (see LinuxCNCWebSocketClient). Not part of the public
 * API (browser/index.ts does not export it).
 */

import { JogType, SpindleCommand, TaskState } from './linuxcnc';
import { StrictWireReader, WIRE_TYPE_LENGTH_DELIMITED, WIRE_TYPE_VARINT } from './wire-reader';

export const SEND_COMMAND_METHOD = '/linuxcnc.LinuxCNCService/SendCommand';

/** LinuxCNCCommand's `command` oneof: the field numbers of its members (proto/linuxcnc.proto). */
const FIRST_COMMAND_FIELD = 10;
const LAST_COMMAND_FIELD = 37;
const STATE_FIELD = 10;
const JOG_FIELD = 13;
const SPINDLE_FIELD = 16;
const PROGRAM_FIELD = 24;

/** StateCommand.state, JogCommand.type, SpindleControlCommand.command: field 1 of each. */
const FIRST_FIELD = 1;

/** ProgramCommand's `command` oneof: field number and wire type of each member. */
const PROGRAM_COMMAND_FIELD_WIRE_TYPES: Record<number, number> = {
  1: WIRE_TYPE_LENGTH_DELIMITED, // open
  2: WIRE_TYPE_VARINT, // run_from_line
  3: WIRE_TYPE_VARINT, // pause
  4: WIRE_TYPE_VARINT, // resume
  5: WIRE_TYPE_VARINT, // step
  6: WIRE_TYPE_VARINT, // abort
};
const PROGRAM_PAUSE_FIELD = 3;
const PROGRAM_ABORT_FIELD = 6;

/**
 * Joins the occurrences of an embedded message: protobuf merges them as if
 * concatenated. Each occurrence is first read on its own, as a protobuf
 * parser reads it, so two that are each malformed (a tag in one, its value
 * in the next) do not join into a valid message: that throws.
 */
function concatenate(parts: Uint8Array[]): Uint8Array {
  for (const part of parts) {
    new StrictWireReader(part).skipToEnd();
  }
  const joined = new Uint8Array(parts.reduce((total, part) => total + part.length, 0));
  let offset = 0;
  for (const part of parts) {
    joined.set(part, offset);
    offset += part.length;
  }
  return joined;
}

/**
 * The oneof member set in a message, as protobuf parsers (Python's
 * WhichOneof included) read it: the member that comes last on the wire,
 * with every occurrence of it since the last other member merged. A field
 * whose wire type is not the member's is an unknown field and changes
 * nothing. Throws on bytes a protobuf parser refuses.
 */
function lastOneofMember(
  messageBytes: Uint8Array,
  memberWireType: (fieldNumber: number) => number | undefined
): { fieldNumber: number; occurrences: Uint8Array[]; lastVarint: { low32: number; fitsIn32Bits: boolean } } | undefined {
  const reader = new StrictWireReader(messageBytes);
  let member:
    | { fieldNumber: number; occurrences: Uint8Array[]; lastVarint: { low32: number; fitsIn32Bits: boolean } }
    | undefined;
  while (!reader.atEnd) {
    const { fieldNumber, wireType } = reader.tag();
    if (memberWireType(fieldNumber) !== wireType) {
      reader.skipField(fieldNumber, wireType);
      continue;
    }
    if (member === undefined || member.fieldNumber !== fieldNumber) {
      member = { fieldNumber, occurrences: [], lastVarint: { low32: 0, fitsIn32Bits: true } };
    }
    if (wireType === WIRE_TYPE_LENGTH_DELIMITED) {
      member.occurrences.push(reader.lengthDelimited());
    } else {
      member.lastVarint = reader.varint();
    }
  }
  return member;
}

/** The last value of field 1, a varint (an enum), in a message; 0 when absent. Throws on bad bytes. */
function firstFieldEnumValue(messageBytes: Uint8Array): number {
  const reader = new StrictWireReader(messageBytes);
  let value = 0;
  while (!reader.atEnd) {
    const { fieldNumber, wireType } = reader.tag();
    if (fieldNumber === FIRST_FIELD && wireType === WIRE_TYPE_VARINT) {
      // An int32 enum: the low 32 bits, signed.
      value = reader.varint().low32 | 0;
    } else {
      reader.skipField(fieldNumber, wireType);
    }
  }
  return value;
}

/**
 * Whether an encoded LinuxCNCCommand can only stop something: E-stop,
 * machine off, jog stop, spindle off, program abort or pause (a true flag).
 * Read from the bytes as the bridge reads them, so a request given with two
 * members of the `command` oneof is judged by the one the server sees (the
 * last on the wire). Bytes that do not parse are not a stop. Unlike the
 * bridge's protobuf decode, it checks only the top level and the member it
 * judges: a malformed earlier member (or invalid UTF-8 in a string) makes
 * Python's decode fail, so the bridge sees no stop where this may see one.
 * Only hand-built bytes given to callUnary can be like that; the typed
 * methods always encode well-formed requests.
 */
export function encodedCommandOnlyStopsThings(requestBytes: Uint8Array): boolean {
  try {
    const command = lastOneofMember(requestBytes, (fieldNumber) =>
      fieldNumber >= FIRST_COMMAND_FIELD && fieldNumber <= LAST_COMMAND_FIELD ? WIRE_TYPE_LENGTH_DELIMITED : undefined
    );
    if (command === undefined) {
      return false;
    }
    const memberBytes = concatenate(command.occurrences);
    switch (command.fieldNumber) {
      case STATE_FIELD: {
        // E-stop and machine off; not E-stop reset, not machine on.
        const state = firstFieldEnumValue(memberBytes);
        return state === TaskState.STATE_ESTOP || state === TaskState.STATE_OFF;
      }
      case JOG_FIELD:
        return firstFieldEnumValue(memberBytes) === JogType.JOG_STOP;
      case SPINDLE_FIELD:
        return firstFieldEnumValue(memberBytes) === SpindleCommand.SPINDLE_CMD_OFF;
      case PROGRAM_FIELD: {
        // Abort and pause; not open, run, step or resume. A false flag is not a command.
        const programCommand = lastOneofMember(
          memberBytes,
          (fieldNumber) => PROGRAM_COMMAND_FIELD_WIRE_TYPES[fieldNumber]
        );
        if (
          programCommand === undefined ||
          (programCommand.fieldNumber !== PROGRAM_PAUSE_FIELD && programCommand.fieldNumber !== PROGRAM_ABORT_FIELD)
        ) {
          return false;
        }
        return programCommand.lastVarint.low32 !== 0 || !programCommand.lastVarint.fitsIn32Bits;
      }
      default:
        return false;
    }
  } catch {
    return false;
  }
}

/** Whether a call's start frame is a SendCommand that only stops something. */
export function callOnlyStopsThings(method: string, requestBytes: Uint8Array): boolean {
  return method === SEND_COMMAND_METHOD && encodedCommandOnlyStopsThings(requestBytes);
}
