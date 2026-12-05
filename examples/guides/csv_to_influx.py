#!/usr/bin/env python3
"""Write hal_logger.py's CSV, read from standard input, to InfluxDB 2.

The connection comes from the environment: INFLUX_URL, INFLUX_ORG,
INFLUX_BUCKET and INFLUX_TOKEN.

Usage:
    python hal_logger.py -p spindle.0.speed-out | python csv_to_influx.py

Points are written with millisecond timestamps. InfluxDB keeps one point per
name and timestamp, so of two rows for one name within the same millisecond
only the later one is kept.
"""

import argparse
import csv
import math
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime

ENVIRONMENT_VARIABLES = ("INFLUX_URL", "INFLUX_ORG", "INFLUX_BUCKET", "INFLUX_TOKEN")
WRITE_TIMEOUT = 5.0  # seconds, for each write


def to_line_protocol(timestamp: str, name: str, value: str) -> str | None:
    if value == "" or not math.isfinite(float(value)):
        return None  # line protocol cannot hold an empty value, NaN or infinity
    tag = name.replace(",", r"\,").replace("=", r"\=").replace(" ", r"\ ")
    milliseconds = round(datetime.fromisoformat(timestamp).timestamp() * 1000)
    return f"hal,name={tag} value={float(value)!r} {milliseconds}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Write hal_logger.py's CSV from standard input to InfluxDB 2.",
        epilog="Set " + ", ".join(ENVIRONMENT_VARIABLES) + " in the environment.")
    parser.parse_args()
    missing_variables = [name for name in ENVIRONMENT_VARIABLES if not os.environ.get(name)]
    if missing_variables:
        parser.error("not set in the environment: " + ", ".join(missing_variables))

    write_url = os.environ["INFLUX_URL"].rstrip("/") + "/api/v2/write?" + urllib.parse.urlencode({
        "org": os.environ["INFLUX_ORG"], "bucket": os.environ["INFLUX_BUCKET"], "precision": "ms"})
    headers = {"Authorization": f"Token {os.environ['INFLUX_TOKEN']}",
               "Content-Type": "text/plain; charset=utf-8"}
    try:
        for row in csv.DictReader(sys.stdin):
            line = to_line_protocol(row["timestamp"], row["name"], row["value"])
            if line is None:
                continue
            request = urllib.request.Request(write_url, data=line.encode(), headers=headers)
            try:
                urllib.request.urlopen(request, timeout=WRITE_TIMEOUT).close()
            except (OSError, ValueError) as error:  # URLError, HTTPError and timeouts are OSErrors
                print(f"InfluxDB write failed: {error}", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        pass  # Ctrl+C reaches every program of the pipe
    return 0


if __name__ == "__main__":
    sys.exit(main())
