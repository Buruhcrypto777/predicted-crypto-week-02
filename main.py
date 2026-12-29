"""Sandbox entrypoint for the Muara Donchian entry (predicted-crypto-week-02).

The grader runs this file offline, twice, and compares the two outputs byte
for byte.  Its only job is to carry the bind receipt, PREDICTED.json, from
the repository directory into the output directory without altering a single
byte.  All live trading happens elsewhere (see python/bot.py); nothing here
touches the network or reads any secret.

Locations can be overridden for local testing:
  MAKEFUN_BOT_DIR     directory holding PREDICTED.json   (default /bot)
  MAKEFUN_OUTPUT_DIR  directory the copy is written to   (default /output)
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def copy_receipt(source_dir: Path, output_dir: Path) -> Path:
    """Copy PREDICTED.json verbatim and return the destination path.

    The copy is staged in a temporary file inside the output directory and
    renamed into place, so a reader can never observe a half-written
    receipt, and the second grader run replaces the first run's output
    cleanly instead of truncating it in place.
    """
    source = source_dir / "PREDICTED.json"
    payload = source.read_bytes()
    if not payload.strip():
        raise ValueError(f"{source} is empty; refusing to emit a blank receipt")
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / "PREDICTED.json"
    fd, staging = tempfile.mkstemp(dir=output_dir, prefix=".predicted-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        # mkstemp creates the staging file mode 0600, and the grader reads
        # the output as a different user than the one running this script.
        # Widen to 0644 explicitly before the rename, and once more after
        # it, so the visible file is world-readable under any umask.
        os.chmod(staging, 0o644)
        os.replace(staging, destination)
    except BaseException:
        try:
            os.unlink(staging)
        except OSError:
            pass
        raise
    os.chmod(destination, 0o644)
    return destination


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        destination = copy_receipt(bot_dir, output_dir)
    except (OSError, ValueError) as exc:
        print(f"could not emit PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {destination} ({destination.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
