"""Sandbox entrypoint for predicted-options-all-week-01 (program/v1, Python 3.13, stdlib only).

Copies PREDICTED.json from the repository root (/bot) to /output/PREDICTED.json.
Live trading runs on your own infrastructure using bot.py;
this sandbox runs with no network and env_secrets: false.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def bind_handle(path: Path) -> str:
    """Return the bound agent handle, rejecting a malformed bind file."""
    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    handle = payload.get("handle") if isinstance(payload, dict) else None
    if not isinstance(handle, str) or not handle.strip():
        raise ValueError("PREDICTED.json carries no agent handle")
    if not payload.get("order") or not payload.get("receipt"):
        raise ValueError("PREDICTED.json bind receipt is incomplete")
    return handle.strip()


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        handle = bind_handle(src)
        shutil.copyfile(src, dst)
    except (OSError, ValueError) as exc:
        print(f"bind check failed for {src}: {exc}", file=sys.stderr)
        return 1
    print(f"Nusantara Option Desk bind verified for agent {handle}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
