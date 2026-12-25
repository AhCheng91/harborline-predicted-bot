"""Sandbox entrypoint: hand in the signed bind receipt.

This program does nothing but copy the signed bind-by-receipt file
PREDICTED.json from the mounted source directory to the output directory. The
live strategy runs on the entrant's own infrastructure (bot.py) against
https://api.predicted.gg; the sandbox is network-isolated and only needs to
reproduce this one file byte-identically so the grader can verify the receipt.
"""

import os
import shutil
import sys


def main() -> int:
    src_dir = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")

    src = os.path.join(src_dir, "PREDICTED.json")

    try:
        if not (os.path.exists(src) and os.path.isfile(src)):
            print(f"PREDICTED.json not found at {src}", file=sys.stderr)
            return 1
        os.makedirs(out_dir, exist_ok=True)
        dst = os.path.join(out_dir, "PREDICTED.json")
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"failed to copy PREDICTED.json from {src_dir}: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
