---
paths:
  - "src/linuxcnc_grpc/hal_service.py"
  - "src/linuxcnc_grpc/hal_mapper.py"
  - "tests/test_hal_*.py"
  - "tests/mock_server.py"
  - "proto/hal.proto"
---

**HAL service (`hal_service.py`, `hal_mapper.py`)**: read-only. `hal_mapper.py` does not
import `hal`; the service passes in what it read, so the mapper is testable without LinuxCNC.
- **Needs LinuxCNC 2.9.** The service lists everything with `hal.get_info_pins`,
  `get_info_signals` and `get_info_params`, which 2.8's `hal` module does not have.
  `HalServiceServicer()` checks for all three before it makes its component and raises
  `RuntimeError(HAL_NOT_SUPPORTED_MESSAGE)` without them; `create_server` always builds it, so
  that is how the server refuses 2.8 (see "LinuxCNC version").
- **Type numbers** come from the `hal` module (`read_hal_type_constants`; the newer names
  `HAL_BOOL`/`HAL_REAL`/`HAL_SINT`/`HAL_UINT` are tried first), with hal.h's numbers as the
  fallback: bit 1, float 2, s32 3, u32 4, **port 5**. HAL has no separate 64-bit type numbers
  in any version. Do not confuse these with the proto enum, where 5 and 6 are `HAL_S64` and
  `HAL_U64` and `HAL_PORT` is 7; 1.0 used the proto's numbers as HAL's and reported a port as
  a 64-bit integer. `HAL_S64`/`HAL_U64` are reported only for a value that does not fit 32
  bits (`_describe_integer`).
- LinuxCNC 2.9 gives no `TYPE` for parameters, and `TYPE`/`VALUE` of `None` for a port. A
  missing type is inferred from the value: an int up to 2147483647 is s32, above it u32.
  `describe_value` never makes a value up: a port, an unreadable value or an unknown type gets
  an empty `HalValue`.
- **`has_writer`** is `hal.pin_has_writer(name)`, asked pin by pin (`_read_pin_writers`).
  Each answer walks HAL's pin list, so a full status costs O(N^2) in the number of pins.
  `StreamStatus` therefore refreshes the answers only every `PIN_WRITERS_REFRESH_SECONDS`
  (2 s); `QueryPins` asks only for the matching pins. Do not go back to
  `direction == HAL_OUT`, which is what 1.0 reported.
- `HalPinInfo.signal` is always empty and `HalSignalInfo.readers` is always empty: the pin
  dicts carry no signal name.
- **Components are inferred** from pin and parameter names (the part before the last dot);
  the `hal` module has no component list. Only `name`, `pins` and `params` are known. `ready`,
  `type` and `pid` stay at the proto defaults and `id` is 0. Do not fill them with guesses
  (1.0 reported `ready = true`, `type = 1` for every component).
- **System flags** (`is_sim`, `is_rt`, `is_userspace`, `kernel_version`) are read once from
  the module (`read_hal_system_info`); `message_level` is `hal.get_msg_level()` read on every
  status, mapped through `MESSAGE_LEVELS`. A missing attribute leaves the proto default.
- A pin or parameter direction HAL does not report maps to `UNSPECIFIED`, not to a default.
- `map_each` leaves out (and logs) an item that cannot be mapped, so one odd item does not
  fail a whole listing. The loops that run before it are isolated per item the same way,
  because the constructor runs them for every listing: `_derive_components` (a pin or param
  whose name is not a string, e.g. `NAME: None`), `_build_signal_pin_map` and
  `declared_types` (a name that cannot be a dict key). The service's own per-item steps
  follow the same rule: the filtered `QueryPins`/`QuerySignals`/`QueryParams` match names in
  `_items_with_name_matching`, which leaves out and logs an item `fnmatch` cannot take (a
  name that is not a string, an item that is not a dict), and `_read_pin_writers` reads the
  name inside a `try`, so such a pin is skipped and logged (a pin HAL can no longer answer
  for is skipped without a log line, as before). `QueryComponents` filters the mapper's
  derived components through the same helper: a pin named by a tuple becomes a component
  whose name is that tuple.
- **`WatchValues`**: names are de-duplicated; more than `MAX_WATCHED_NAMES` (1000) is
  `INVALID_ARGUMENT`, as is a name that cannot be read at the start. A poll in which any name
  cannot be read counts as failed; after `MAX_CONSECUTIVE_POLL_ERRORS` (5) failed polls in a
  row the stream ends with `INTERNAL` naming the first item that failed in the last poll.
  `values_differ` treats two NaNs as equal (NaN != NaN would report a change on every poll).
  `StreamStatus` uses the same count of five.
- **`context.abort` is called once, outside the `try`**, in both streams (`abort_details` is
  set in the loop, the loop breaks, and the abort follows the `finally`). `abort` raises; an
  `except Exception` around it catches that and replaces the status with another one.
- **`SendCommand` answers only** `component_exists`, `component_ready` and `pin_has_writer`.
  `get_value` and the `query_*` commands return `success = false` naming their RPC
  (`DEDICATED_RPC_FOR_COMMAND`): the response has no field for a result, and 1.0 answered
  them `success = true` with nothing. Everything else is refused as a modification.
- `tests/mock_server.py` keeps fixed HAL values that a real server would not report (the
  comment at the top of its mock data lists them), because the client tests in four languages
  compare against `tests/fixtures/hal_status.json`.
- The mock's `WatchValues` mirrors the real one: no names, more than 1000 distinct names, or a
  name that is not one of its fixture pins, signals or params is `INVALID_ARGUMENT` (in that
  order), there is no initial batch, and a batch is sent only on a change. The mock's values
  never change, so an accepted stream sends nothing until the client goes away; tests see
  "accepted" as a client deadline passing (`DEADLINE_EXCEEDED`), not as a first batch. The
  mock knows 8 names, so "exactly 1000 names accepted" cannot be tested against it.
- In Node/TypeScript `s64_value`/`u64_value` are JavaScript numbers: exact up to 2^53, the
  nearest number beyond, never scaled (1.0 divided them by 1e6). See "Node.js 64-bit integers" in `proto-generation.md`.
