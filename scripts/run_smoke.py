"""Process-level smoke test: wraps scripts/smoke_uvicorn.py and cleans up.

uvicorn gets its own process group so it can always be terminated, even in
sandboxes where signalling an arbitrary child PID is denied.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "smoke_uvicorn.py")],
        cwd=str(ROOT), env=env, start_new_session=True,
    )
    try:
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    sys.exit(rc)


if __name__ == "__main__":
    main()
