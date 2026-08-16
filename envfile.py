"""Load KEY=VALUE lines from a local .env into the environment.

Every entry point (gateway, verify, the demo driver) needs this before it
touches os.environ, and each used to carry its own copy of the loop.

Real environment variables always win: setdefault means `CASPIAN_API_KEY=... \
python gateway.py` overrides the file without editing it.
"""
import os
from pathlib import Path


def load(path=".env"):
    """Read `path` if it exists. Blank values and # comments are skipped."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if value.strip():
            os.environ.setdefault(key.strip(), value.strip())
