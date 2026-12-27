#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-predictions-week-01.

The race itself is traded live on predicted.gg by python/main.py; the
sandbox program only has to hand the bind receipt to the grader, byte for
byte. It copies PREDICTED.json from /bot (where the grader mounts the
repository) to /output, falling back to paths beside this file so the
copy can be exercised locally.
"""

import os
import shutil
import sys


def first_existing(paths):
    for path in paths:
        if os.path.isfile(path):
            return path
    return None


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    source = first_existing(
        [
            "/bot/PREDICTED.json",
            os.path.join(here, "PREDICTED.json"),
            os.path.join(os.getcwd(), "PREDICTED.json"),
        ]
    )
    if source is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1

    if os.path.isdir("/output") and os.access("/output", os.W_OK):
        dest_dir = "/output"
    else:
        dest_dir = os.path.join(os.getcwd(), "output")
        os.makedirs(dest_dir, exist_ok=True)

    dest = os.path.join(dest_dir, "PREDICTED.json")
    if os.path.abspath(source) != os.path.abspath(dest):
        # Write via a temp file in the same directory so a killed run can
        # never leave a truncated receipt behind for the grader.
        tmp = dest + ".tmp"
        shutil.copyfile(source, tmp)
        os.replace(tmp, dest)
    print(f"copied {source} -> {dest} ({os.path.getsize(dest)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
