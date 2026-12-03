"""What the usage indexes (spend.SpendIndex, codex.CodexIndex) have read, saved so that after a restart they read
only what was appended since, not every session file from its first byte.

The saved state is only as good as the code that counted it: each file starts with KEY, a hash of the source of the
modules whose code shapes that state and of the config they count with, and a file with another key counts again."""

from __future__ import annotations

import hashlib
import logging
import pickle
import tempfile
from pathlib import Path
from typing import Any

from cockpit import config

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
KEY = hashlib.sha256(
    b"".join((HERE / name).read_bytes() for name in ("spend.py", "codex.py", "resume.py"))
    + config.SWEEP_PROMPT.encode()
).hexdigest().encode()


def save(path: Path, state: Any) -> None:
    """Replace the file atomically, since the service can be killed at any moment."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(KEY + b"\n")
            pickle.dump(state, handle, protocol=pickle.HIGHEST_PROTOCOL)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load(path: Path, what: str) -> Any | None:
    """The state saved in `path`, or None (logged) when it is missing, from other code, or does not load."""
    try:
        with path.open("rb") as handle:
            key = handle.readline().rstrip(b"\n")
            if key != KEY:
                log.info("%s use saved in %s was counted by other code; counting it all again", what, path)
                return None
            return pickle.load(handle)
    except FileNotFoundError:
        log.info("no %s use saved in %s; counting it all", what, path)
        return None
    except Exception:
        # A file cut short or damaged on disk; anything pickle raises on it means the same.
        log.exception("%s use saved in %s does not load; counting it all again", what, path)
        return None
