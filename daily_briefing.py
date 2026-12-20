#!/usr/bin/env python3
"""Authorize when needed, then build the daily packet and copy it to the clipboard.

``--instructions`` copies the standing channel instructions instead; it needs no login.
``--full`` copies the instructions and the packet together.
"""

from __future__ import annotations

import os
import subprocess
import sys
from argparse import ArgumentParser, Namespace
from datetime import datetime

from dotenv import load_dotenv

from etrade_auth import AUTH_DATE_KEY, ENV_PATH, ET


def authorization_needed(today: datetime | None = None) -> bool:
    load_dotenv(ENV_PATH, override=True)
    today_text = (today or datetime.now(ET)).strftime("%Y-%m-%d")
    return (
        os.getenv(AUTH_DATE_KEY) != today_text
        or not os.getenv("ETRADE_ACCESS_TOKEN")
        or not os.getenv("ETRADE_ACCESS_TOKEN_SECRET")
    )


def parse_args(argv) -> Namespace:
    parser = ArgumentParser(description="Build the daily packet and copy it to the clipboard.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--instructions",
        action="store_true",
        help="Copy the standing channel instructions. Skips E*TRADE authorization.",
    )
    mode.add_argument(
        "--full",
        action="store_true",
        help="Copy the standing instructions and the daily packet together.",
    )
    return parser.parse_args(list(argv))


def main(argv=()) -> int:
    args = parse_args(argv)
    builder = str(ENV_PATH.parent / "build_briefing_prompt.py")
    if args.instructions:
        build = subprocess.run([sys.executable, builder, "--instructions"])
        if build.returncode:
            print("The instructions build failed; the clipboard was not updated.", file=sys.stderr)
            return build.returncode
        print("The instructions are on your clipboard. Paste them once into your Duet channel.")
        return 0
    if authorization_needed():
        auth = subprocess.run([sys.executable, str(ENV_PATH.parent / "etrade_auth.py")])
        if auth.returncode:
            print("Daily authorization failed; no briefing was built.", file=sys.stderr)
            return auth.returncode
        # Authorization updates the file in a child; refresh what the build inherits.
        load_dotenv(ENV_PATH, override=True)
    build = subprocess.run([sys.executable, builder, *(["--full"] if args.full else [])])
    if build.returncode:
        print(
            "Live briefing build failed; the clipboard was not updated by this run.",
            file=sys.stderr,
        )
        return build.returncode
    print("The packet is on your clipboard. Paste it into your Duet stocks channel.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
