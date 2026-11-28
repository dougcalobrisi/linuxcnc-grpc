---
paths:
  - "src/linuxcnc_grpc/linuxcnc_service.py"
  - "src/linuxcnc_grpc/stop_commands.py"
  - "tests/test_linuxcnc_service.py"
  - "tests/mock_server.py"
---

**Input Validation**: Handler methods validate indices and numbers before dispatching to
LinuxCNC. A failed check raises `ValueError`, which `SendCommand` returns as `RCS_ERROR`
with nothing sent.
- **Validate only what the operation forwards; never refuse a stop over an unused field.**
  Jog velocity is checked for continuous and incremental jogs and the increment for
  incremental ones, never for `JOG_STOP`. Spindle speed is checked for forward and reverse
  only, never for off. A client must always be able to stop.
- `_require_finite(name, value)` rejects NaN and infinity: jog velocity and increment, tool
  offset values, analog output value, both `set_limit` limits. Jog velocity keeps its sign
  (the direction).
- `_require_finite_and_not_negative(name, value)`: spindle speed (forward/reverse), feedrate,
  rapidrate and spindle override scales, maxvel. It tests finiteness first because NaN passes
  any comparison.
- `set_limit` checks both limits and `min_limit < max_limit` before the first of its two
  messages goes out, so a bad request sends neither. An infinite limit would switch the soft
  limit off.
- **Indices are checked before the first message of a multi-message handler.** `set_limit`
  validates its joint and `override_config` its spindle before sending anything, so a refused
  request leaves nothing dispatched (and no partial-dispatch record). `coolant` and
  `program_options` carry only booleans and have nothing to check. Within a handler the order
  is numbers, then index, then unknown enum value; `tests/mock_server.py` mirrors that order
  and the messages.
- `_validate_joint_index(index, is_joint)` refuses every negative index. For joints the bound
  is `stat.joints` (the real joint count) when that is a plain int between 1 and
  `len(stat.joint)`, otherwise `len(stat.joint)` (always 16 on LinuxCNC); for axes it is
  `len(stat.axis)`. The "all joints" -1 belongs to `home`/`unhome` alone, which skip the
  validator for it; `set_limit` and a joint jog with -1 are refused. Axis -1 keeps its own
  message ("axis index -1 is not valid").
- `_validate_spindle_index(index)` bounds the index by `stat.spindles` (the real spindle count)
  when that is a plain int between 1 and `len(stat.spindle)`, otherwise by `len(stat.spindle)`.
  `stat.spindle` always has 8 entries (measured on the 2.9 sim: one spindle configured, 8
  listed), the same trap as the 16 joint entries.
- Not checked: `digital_output`/`analog_output` `index` and `tool_offset` `tool_number` go to
  LinuxCNC as given.
- `_validate_nc_path(filename)` resolves paths relative to the NC files directory and rejects path traversal, null bytes, empty filenames and symlink loops (all as `ValueError`, so `INVALID_ARGUMENT`). Used by both `_handle_program_cmd` and the file management RPCs. A loop is caught two ways because Python versions differ: `Path.resolve()` raises `RuntimeError` up to 3.12, and from 3.13 returns a path that still contains the link, so the function also calls `os.stat` and checks for `ELOOP`.
- `_resolved_nc_files_dir()` resolves the directory itself for ListFiles, ResolveFile and GetMachineConfig and raises `OSError(ELOOP)` for a loop (or a link chain longer than the kernel follows) on every Python version: it turns the `RuntimeError` of Python <= 3.12 into that error, and also calls `os.stat` on the directory, because from 3.13 `resolve()` does not raise. Those RPCs report it as `INTERNAL`. ResolveFile calls it before `_validate_nc_path`, so a loop in the directory is not blamed on the file name. Upload/Read/Delete resolve the directory inside `_validate_nc_path`, where a directory loop is still `INVALID_ARGUMENT` naming the file. Left that way to keep `_validate_nc_path` raising only `ValueError`.
- MDI commands reject empty strings, null bytes and commands over `MAX_MDI_COMMAND_LENGTH` (10000 characters). The full command is logged at INFO after it is sent (and its `repr` at DEBUG on arrival).
