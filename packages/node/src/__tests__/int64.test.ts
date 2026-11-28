/**
 * How 64-bit integers arrive in the generated TypeScript of the gRPC client.
 * The checks are in int64-checks.ts; websocket.test.ts runs them against the
 * browser codecs.
 */

import * as hal from '../hal';
import * as linuxcnc from '../linuxcnc';
import { describeSixtyFourBitDecoding } from './int64-checks';

describeSixtyFourBitDecoding('gRPC codecs', { ...hal, ...linuxcnc });
