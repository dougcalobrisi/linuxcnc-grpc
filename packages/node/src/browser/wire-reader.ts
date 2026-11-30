/**
 * A strict reader of the protobuf wire format, used by the browser client
 * for the frames the server sends (client.ts) and to tell a stop among the
 * commands it sends (stop-commands.ts). Not part of the public API.
 */

export const WIRE_TYPE_VARINT = 0;
const WIRE_TYPE_FIXED64 = 1;
export const WIRE_TYPE_LENGTH_DELIMITED = 2;
const WIRE_TYPE_START_GROUP = 3;
const WIRE_TYPE_END_GROUP = 4;
const WIRE_TYPE_FIXED32 = 5;
const MAX_VARINT_BYTES = 10;
/** Protobuf parsers (upb, which the server's Python uses) read a tag from at most five bytes. */
const MAX_TAG_BYTES = 5;
const MAX_LENGTH = 0x7fffffff;
const MAX_GROUP_DEPTH = 100;

/**
 * A strict reader of the protobuf wire format. It throws on what protobuf parsers refuse: a truncated or overlong
 * varint, a tag above 32 bits or written in more than five bytes, field number 0, wire type 6 or 7, an end-group
 * tag outside its group or with another field number, a length beyond the
 * data or above 2^31-1, and (in parseCallEndOccurrence) invalid UTF-8.
 */
export class StrictWireReader {
  private position = 0;

  constructor(private readonly bytes: Uint8Array) {}

  get atEnd(): boolean {
    return this.position >= this.bytes.length;
  }

  /** The low 32 bits of a varint, whether any bit above them was set, and how many bytes carried it. */
  varint(): { low32: number; fitsIn32Bits: boolean; byteCount: number } {
    let low32 = 0;
    let fitsIn32Bits = true;
    for (let byteIndex = 0; byteIndex < MAX_VARINT_BYTES; byteIndex++) {
      if (this.position >= this.bytes.length) {
        throw new Error('truncated varint');
      }
      const byte = this.bytes[this.position++];
      const payload = byte & 0x7f;
      if (byteIndex < 4) {
        low32 |= payload << (7 * byteIndex);
      } else if (byteIndex === 4) {
        low32 |= (payload & 0x0f) << 28;
        fitsIn32Bits = fitsIn32Bits && payload <= 0x0f;
      } else if (payload !== 0) {
        fitsIn32Bits = false;
      }
      if ((byte & 0x80) === 0) {
        return { low32: low32 >>> 0, fitsIn32Bits, byteCount: byteIndex + 1 };
      }
    }
    throw new Error('varint longer than 10 bytes');
  }

  tag(): { fieldNumber: number; wireType: number } {
    const { low32, fitsIn32Bits, byteCount } = this.varint();
    const fieldNumber = low32 >>> 3;
    const wireType = low32 & 7;
    if (byteCount > MAX_TAG_BYTES) {
      throw new Error(`tag written in ${byteCount} bytes`);
    }
    if (!fitsIn32Bits || fieldNumber === 0 || wireType > WIRE_TYPE_FIXED32) {
      throw new Error(`invalid tag ${fitsIn32Bits ? low32 : '(above 32 bits)'}`);
    }
    return { fieldNumber, wireType };
  }

  lengthDelimited(): Uint8Array {
    const { low32: length, fitsIn32Bits } = this.varint();
    if (!fitsIn32Bits || length > MAX_LENGTH || length > this.bytes.length - this.position) {
      throw new Error('length beyond the end of the data');
    }
    const fieldBytes = this.bytes.subarray(this.position, this.position + length);
    this.position += length;
    return fieldBytes;
  }

  /** Skips a field whose tag was just read. An end-group tag is never valid here. */
  skipField(fieldNumber: number, wireType: number, groupDepth = 0): void {
    switch (wireType) {
      case WIRE_TYPE_VARINT:
        this.varint();
        return;
      case WIRE_TYPE_FIXED64:
        this.skipBytes(8);
        return;
      case WIRE_TYPE_FIXED32:
        this.skipBytes(4);
        return;
      case WIRE_TYPE_LENGTH_DELIMITED:
        this.lengthDelimited();
        return;
      case WIRE_TYPE_START_GROUP:
        if (groupDepth >= MAX_GROUP_DEPTH) {
          throw new Error('groups nested too deeply');
        }
        for (;;) {
          const innerTag = this.tag();
          if (innerTag.wireType === WIRE_TYPE_END_GROUP) {
            if (innerTag.fieldNumber !== fieldNumber) {
              throw new Error(
                `end-group tag of field ${innerTag.fieldNumber} closes the group of field ${fieldNumber}`
              );
            }
            return;
          }
          this.skipField(innerTag.fieldNumber, innerTag.wireType, groupDepth + 1);
        }
      default:
        throw new Error(`end-group tag of field ${fieldNumber} outside a group`);
    }
  }

  /** Reads every field to the end of the data; throws on what a protobuf parser refuses. */
  skipToEnd(): void {
    while (!this.atEnd) {
      const { fieldNumber, wireType } = this.tag();
      this.skipField(fieldNumber, wireType);
    }
  }

  private skipBytes(count: number): void {
    if (count > this.bytes.length - this.position) {
      throw new Error('truncated fixed-size field');
    }
    this.position += count;
  }
}
