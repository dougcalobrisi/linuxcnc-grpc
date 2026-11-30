---
paths:
  - "src/linuxcnc_grpc/linuxcnc_mapper.py"
  - "src/linuxcnc_grpc/machine_config.py"
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "tests/test_linuxcnc_mapper.py"
  - "tests/test_machine_config.py"
  - "tests/test_ini_settings.py"
  - "tests/test_connection.py"
  - "proto/linuxcnc.proto"
  - "tests/mock_server.py"
  - "client_test.go"
  - "packages/rust/tests/**"
  - "packages/node/src/__tests__/**"
---

**INI settings (`IniSettings`, `_read_ini_values`, `_admitted_ini_read`, `machine_is_in_cycle`,
`_refresh_ini_settings_if_due`)**: the rule is **the INI file is read in one place, once per connection, and no read is started while the last status the server has shows the machine in cycle** (why: Thread Safety, the INI reader
holds the interpreter lock). Best effort, see Thread Safety for the accepted gap. The one
exception to "one place": the `NML_FILE` lookup (`nml_file.nml_files_named_in_ini`, at start
and at every connect, in cycle or not) reads the INI with plain Python I/O, which does not hold
the interpreter lock, so a hung file holds up only its thread.
- `_read_ini_values` is the only caller of `linuxcnc.ini` in the server. One pass reads every
  key the server uses: `machine_config.ini_keys_for(stat)` (the machine-wide keys, the three
  `JOINT_n` keys for each real joint and the two `AXIS_L` keys for each axis in `axis_mask`;
  only those, because each `find` rescans the file) and, in `auto` mode only,
  `[DISPLAY]DISPLAY`. The raw `find` answers go into a dict; the file object is dropped. Never
  raises: an unreadable file, a `find` that raises or a status without `ini_filename` (no open
  is attempted then) gives `IniSettings` with `reason_unreadable`. That is cached like a
  success and not retried until the next connection. `TestIniKeysFor` fails if
  `build_machine_config` asks for a key the list does not name. `IniSettings.keys_read` records
  what the pass asked for; when a later status needs a key it did not (joints or axes changed
  under the same file name), GetMachineConfig answers that call with `ini_readable = false`
  (`_ini_lookup_for_this_status`, one warning per servicer) rather than 0 with
  `ini_readable = true`. No re-read for that, by choice.
- The settings belong to one connection (`_ini_settings`, assigned in `_swap_in_connection`,
  None when not read) and to one `ini_filename`: `_current_ini_settings()` returns None when
  the status now names another file, and the next refresh reads that one.
- **In cycle** (`machine_is_in_cycle(stat)`, on a status already polled, never an extra read):
  `task_state == STATE_ON` and (`interp_state != INTERP_IDLE` or not `inpos` or
  `abs(current_vel) >= STOPPED_VELOCITY` (1e-6) or a real joint's `homing`), the examples' busy
  rule plus machine on plus homing (during homing's switch-settle delay the rest reads idle).
  `STATE_ESTOP`, `STATE_ESTOP_RESET` and `STATE_OFF` are not in cycle; any other task state, a
  missing one or one that is not a plain int counts as in cycle (so a status the task has not
  written yet, task state 0, defers the read); a busy value that cannot be read counts as busy.
  A paused program is in cycle (interpreter paused), so the deferred state can last as long as
  the pause.
- **One admission path** (`_admitted_ini_read(read_plan, wait, apply_result)`): the connect and
  reconnect (`_read_ini_for_a_connect`, waiting), the watch (not waiting) and GetMachineConfig
  (waiting, both via `_refresh_ini_settings_if_due`) all read through it. `_ini_read_serializer`
  allows one read at a time per servicer; once admitted, `read_plan()` runs under the state lock
  and decides again whether to read (a queued reconnect drops out here if closed, gone, or its
  snapshot is out of date, before any I/O), the read runs with no lock, and `apply_result`
  runs still inside the serializer. At the connect the result is applied by
  `_publish_connection`/`_swap_in_connection` (stop flag, gone, snapshot checked there); a
  deferred result is applied under the state lock and `_gone_lock` (a holder of the turn sets
  the gone reason under that lock alone) only if `_connection_generation` and the status's
  `ini_filename` are those it was read for and neither `close()` nor gone has happened, else
  dropped together with its `auto` decision (so a same-generation file name change cannot
  install the old file's decision). A connect waits for a deferred read in progress (at worst
  for the length of that read).
- The deferred read: `_refresh_ini_settings_if_due` is called with no lock held by the instance
  watch after each successful poll (every `LINUXCNC_INSTANCE_CHECK_INTERVAL`, 2 s) and by
  GetMachineConfig. Not by GetStatus/StreamStatus, by choice: the read freezes every thread
  whichever thread makes it, so triggering it from more places buys nothing but an earlier
  moment, and the watch (always running under `create_server`) looks every 2 s after the
  cycle's end. Consequence: a servicer built directly (no watch) stays on provisional
  `always` and refuses GetMachineConfig only until a GetMachineConfig call finds the machine
  out of cycle (that call reads). It takes `_ini_read_serializer` (the
  watch without waiting, GetMachineConfig waiting); its plan requires the servicer connected,
  not closed, not gone, the status channel not pending replacement, nothing cached for the
  current file and the newest status showing the machine not in cycle. The 2 s is when the
  server looks, not a deadline; a GetMachineConfig call can be what makes the first read.
- Residuals, accepted and documented (server.md, CHANGELOG Known issues): a cycle can start
  between the in-cycle check and the read, and that read then runs during the cycle and freezes
  the server for its length; there is no debounce and no controller-backed idle window.
- Tests: `tests/test_ini_settings.py` (predicate table with homing and unknown task states,
  open counts with a counting stand-in, the deferred read through the watch and
  GetMachineConfig, `TestOneAdmissionPath` with a reader whose opens block on an event: one
  read at a time across watch, GetMachineConfig and a reconnect, a queued reconnect dropping
  out, results dropped on a file name, generation, close or gone change; `TestIncompleteCache`;
  a deferred read finishing after `close()` or a newer connect, and an E-stop with the machine in cycle and a stand-in that would
  hold the interpreter lock for 2 s per open: zero opens across connect, GetMachineConfig,
  GetServerInfo, StreamStatus and the watch).

**GetMachineConfig**: `machine_config.py` builds `MachineConfig` from a polled `stat` plus the
connection's INI settings (`IniSettings.lookup`; no file is opened by the RPC). `ini_filename`
is read with `getattr(stat, "ini_filename", "")` in both the RPC and `build_machine_config` (a
status without it is tolerated), and an empty name ends as `ini_readable = false` like any file
that cannot be opened.
- With no settings for the current file, the RPC polls, calls `_refresh_ini_settings_if_due`
  outside the lock (which reads only if that poll shows the machine not in cycle), and polls and
  builds again. Still nothing: `FAILED_PRECONDITION`, `INI_NOT_READ_IN_CYCLE_MESSAGE`, trailing
  metadata `linuxcnc-grpc-reason: ini-not-read-in-cycle` (`REASON_INI_NOT_READ_IN_CYCLE`),
  aborted after the `try`. Refused rather than answered with `ini_readable = false`, by
  decision: a configuration silently missing its INI half misleads a client that plans motion
  from it, and `ini_readable = false` keeps meaning "the file could not be read". Once read,
  the RPC answers in cycle too.
- Status supplies limits, units, `axis_mask`, counts and `kinematics_type`; the INI supplies
  kinematics, coordinates, velocities, accelerations, home sequences and display hints.
- `stat.joint` always has 16 entries; only the first `stat.joints` are real, and only those
  are reported. The count is `real_entry_count` imported from the status mapper (see "Status
  mapper"), so GetMachineConfig lists exactly the joints GetStatus lists also when the count
  is zero, missing or not an int (then: the full list). `spindle_count` is the same rule
  applied to `stat.spindles` and `stat.spindle`, i.e. the number of spindles the status
  lists, not the raw `stat.spindles`. `machine_config.py` imports the mapper, never the
  service.
- Joint-to-axis mapping (`joint_axis_letters`) is only derived for `trivkins`: joint N drives
  letter N of `coordinates=` (default `XYZABCUVW`), letters may repeat (gantry). Any other
  module gives `joint_axis_mapping_known = false`. Do not guess a mapping for other kinematics.
- Extra joints get no letter. motmod's `num_extrajoints=` makes the **last** N joints extra
  joints: homed like any joint, not used by the kinematics, driven after homing by
  `joint.N.posthome-cmd` (motion(9); LinuxCNC's `sim/axis/extrajoints` samples). So only the
  first `joint_count - extra_joint_count(stat, joint_count)` joints are dealt letters; the
  extra joints keep their `JointConfig` with `axis_letter` empty and are in no
  `AxisConfig.joints`, while `joint_axis_mapping_known` stays true. Without this, default
  coordinates with four joints and one extra joint reported joint 3 as A. `extra_joint_count`
  reads `stat.num_extrajoints` with `getattr` and uses 0 unless it is a
  plain int from 0 to the joint count. No proto field was added: known mapping plus empty
  letter already says "drives no axis", and `TrajectoryStatus.num_extrajoints` has the count.
- A missing INI value is 0/empty (`home_sequence` is `optional`, since 0 is a real sequence).
  An INI file that can't be opened is not an error: `ini_readable = false`.
- INI values the proto cannot carry are treated like unparsable ones, with a warning in the
  log: `_ini_int` returns `None` (field left unset) for an integer outside int32, which would
  otherwise raise when assigned; `_ini_float` returns 0.0 for anything not finite (`nan`,
  `inf`, `1e999`, all of which `float()` accepts).
- Unit names are derived from `stat.linear_units`/`angular_units`, not from the INI strings
  (which may be `inch`, `mm`, `metric` or a number).

**GetServerInfo**: returns `ServerInfo` (`server_version`, `linuxcnc_connected`,
`linuxcnc_version`, `error_channel_mode`, see "Errors") and always answers, also while the
server is waiting for LinuxCNC.
- It takes **no lock** and makes **no LinuxCNC call** (no `_abort_if_disconnected`, no
  `stat.poll()`). With `--in-process-commands` a send that waits for a task that does not
  answer stalls the whole process anyway, but no lock of the servicer may ever make a client
  asking which server it has queue behind a command. Keep it that way; `TestGetServerInfo` in `tests/test_connection.py` holds the lock in another thread
  and counts polls.
- `_connected` is read without the lock: one attribute read, and an answer that is out of date
  for a moment is harmless. It is the servicer's state, the same one health reports, so it
  does not show a crashed LinuxCNC either. Once LinuxCNC has been declared gone
  (`_linuxcnc_gone_reason`, a second lock-free read) it reports false.
- `server_version` is `linuxcnc_grpc.__version__`, read on every call. `__init__.py` is the
  one place `sync-versions.sh` writes it; do not copy the string anywhere else.
  `linuxcnc_service.py` does `import linuxcnc_grpc`, which cannot cycle: `__init__.py` sets
  `__version__` before its imports and loads the server modules lazily.
- `linuxcnc_version` is the cached `linuxcnc.version` module attribute (`self._version`), so
  it is set before LinuxCNC is connected and says nothing about whether LinuxCNC is running.
  The servicer's placeholder `UNKNOWN_LINUXCNC_VERSION` (`"unknown"`), or anything that is not
  a string, is sent as an empty string. `LinuxCNCStatus.version` still sends the placeholder
  as it is (1.0 behaviour).
- A 1.0 server has no such RPC and answers `UNIMPLEMENTED` (measured with grpcio: details
  "Method not found!"). That is the documented way for a client to tell a 1.0 server from a
  later one.
- The mock reports `MOCK_SERVER_VERSION` (`0.0.0-mock`, deliberately not a release number, and
  repeated in the Go, Node and Rust tests) and `MOCK_LINUXCNC_VERSION`, which its status uses
  too.
- `stops_not_taken` (field 5) is `CommandScheduler.stops_not_taken`, a property computed from
  the hold's two lists on every read; GetServerInfo reads it once, without the scheduler's
  mutex or any other lock. The mock reports 0 (its LinuxCNC takes everything at once) and
  answers every stop like any command, `acknowledged` true.


**Status mapper (`linuxcnc_mapper.py`)**:
- **Only real joints and spindles are reported.** `stat.joint` always has 16 entries and
  `stat.spindle` always has 8 (measured on the 2.9 sim: 3 joints and 1 spindle configured, 16
  and 8 listed). `LinuxCNCStatus.joints` gets the first `stat.joints` of them and `spindles`
  the first `stat.spindles`; 1.0 sent all 16 and 8. `limits.limit_flags` and `limits.homed`
  (`stat.homed` is as long as `stat.joint`) are cut to the same joint count. `axes` is not
  touched (`axis_mask` says which are real), nor is `limits.misc_error`.
- The count rule is `real_entry_count(reported_count, listed_entry_count)`: the reported count
  is used when it is a plain `int` (not `bool`) with `0 < count < len(list)`; anything else
  (missing attribute, wrong type, 0, negative, larger than the list) means the whole list. It
  is the rule of `_validate_joint_index`/`_validate_spindle_index`, written out again in the
  mapper because the service imports the mapper. Change both together. `machine_config.py`
  imports `real_entry_count` itself.
- `limits.misc_error` is `list(stat.misc_error)`: LinuxCNC's own array, whose length is not
  the joint count. Do not pad or cut it to the joints (1.0 sent one zero per joint).
- A status shaped like LinuxCNC 2.8's (no `ini_filename`, `num_extrajoints`,
  `tool_from_pocket` or `misc_error`, and `id` for `motion_id`) still maps: each is read with
  `getattr` and a default (and `motion_id` falls back to `id`). That is tolerance kept in the
  mapper; the server does not support 2.8 (see "LinuxCNC version"). `tests/test_linuxcnc_mapper.py`
  builds a strict 2.8-shaped status (`status_shaped_like_linuxcnc_2_8`) that raises on any
  other missing attribute; a new attribute read must be checked against it.
- `tool.tool_table` leaves out entries with id 0 (as 1.0 did; keeping empty slots would
  change what existing clients receive), while `tool.pocket_prepped` is an index into
  LinuxCNC's own table. So each returned entry carries `ToolEntry.table_index`
  (`optional int32`, field 16): its index in `stat.tool_table` before filtering. A client
  finds the prepped tool by matching `pocket_prepped` against it. Measured on the 2.9 sim
  (`sim/axis`): the table came back as ids `[-1, 1, 2, 3, 99999, 4]` with indices 0..5 (slot 0
  is the spindle slot and holds id -1 when no tool is loaded, so nothing was filtered), and
  after `T4` `pocket_prepped` was 5, matching the entry with id 4. It is `optional` because 0
  is a real index and a 1.0 server sets nothing, and because an optional field is not a
  required property in ts-proto object literals. LinuxCNC's binding builds `stat.tool_table`
  with one entry per table index and skips none (read in `emcmodule.cc`), so
  the position in that tuple is the index. So an entry's id can be -1 (an empty slot; only
  id 0 is left out), and the proto comment and `api-reference.md` tell clients to ignore
  entries whose id is not positive. The e2e test
  `test_get_status_tool_table_entries_carry_their_table_index` requires a non-empty table,
  prepares a tool with MDI `T<n>` (one that is not prepared or loaded already, preferring an
  id that differs from its index) and requires exactly one entry with
  `table_index == pocket_prepped`, with id n.
