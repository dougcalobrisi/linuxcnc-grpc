"""
A command helper that says it is ready and then answers every request with
a first line the protocol does not allow: a final reply without its
"started" line before it (``final``), a "started" line for another request
(``other_id``), a line that is not JSON (``not_json``), or a "started"
line with the right values in the wrong types (``loose_types``:
``{"id": true, "started": 1}`` for request 1), as named by the
first argument. It logs its process id once per request it reads, to
unexpected_frames.log in the stand-in's control directory.
"""

import json
import os
import sys

first_line_kind = sys.argv[1]
log_path = os.path.join(os.environ["STAND_IN_LINUXCNC_DIRECTORY"], "unexpected_frames.log")

sys.stdout.write(json.dumps({"ready": True, "pid": os.getpid(), "serial": 0}) + "\n")
sys.stdout.flush()
while True:
    request_line = sys.stdin.buffer.readline()
    if not request_line.endswith(b"\n"):
        os._exit(0)
    request = json.loads(request_line)
    with open(log_path, "a") as log_file:
        log_file.write(f"{os.getpid()}\n")
    if first_line_kind == "final":
        first_line = json.dumps({"id": request["id"], "ok": True, "serial": 1})
    elif first_line_kind == "other_id":
        first_line = json.dumps({"id": request["id"] + 100, "started": True})
    elif first_line_kind == "loose_types":
        # Equal in Python (True == 1) for request 1, but not the protocol.
        # Then a final reply, so a helper channel that took the line for
        # "started" would report the call done.
        first_line = (
            json.dumps({"id": True, "started": 1})
            + "\n"
            + json.dumps({"id": request["id"], "ok": True, "serial": 1})
        )
    else:
        first_line = "not a reply"
    sys.stdout.write(first_line + "\n")
    sys.stdout.flush()
