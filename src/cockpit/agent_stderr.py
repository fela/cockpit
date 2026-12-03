"""The end of what an agent process writes to stderr, so an error about the process can say why it ended."""

from __future__ import annotations

import logging
import re
import threading
from typing import IO

log = logging.getLogger(__name__)

TAIL_BYTES = 8192
LINE_MAX = 512
# How long an ended process's stderr gets to finish after its stdout closed.
GRACE_SECONDS = 0.25
_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# A Node launcher prints its error between a source excerpt and the stack frames; a Rust CLI starts its own with
# "error:". This picks that line over the last one.
_LABELLED = re.compile(r"^(?:[A-Za-z]*Error\b.*:|error:|fatal:)")
# A hint, such as the one a Rust panic prints after its message about RUST_BACKTRACE, never says what went wrong.
_NOTE = re.compile(r"^note:")
_CONTINUATION = bytes(range(0x80, 0xC0))


class Stderr:
    """A process's stderr, drained on a thread of its own, since an unread pipe fills and blocks the process, keeping
    the last 8 KiB."""

    def __init__(self, stream: IO[str], name: str) -> None:
        self.name = name
        self._tail = b""
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, args=(stream,), name=f"stderr-{name}", daemon=True)
        self._thread.start()

    def _drain(self, stream: IO[str]) -> None:
        # The bytes underneath: a stray byte that is not UTF-8 must not stop the draining.
        raw = stream.buffer  # type: ignore[attr-defined]
        while chunk := raw.read1(TAIL_BYTES):
            with self._lock:
                tail = self._tail + chunk
                if len(tail) > TAIL_BYTES:
                    # A cut inside a character leaves its continuation bytes, which would decode as "�".
                    tail = tail[-TAIL_BYTES:].lstrip(_CONTINUATION)
                self._tail = tail
        if self._tail.strip():
            log.warning("%s closed its stderr, which ended with:\n%s", self.name, self._tail.decode(errors="replace"))

    def reason(self, ended: bool) -> str:
        """": <the line that says what went wrong>", or "" when the process wrote nothing. For an `ended` process it
        first waits briefly for the rest of its output."""
        if ended:
            self._thread.join(GRACE_SECONDS)
        with self._lock:
            text = self._tail.decode(errors="replace")
        lines = [" ".join(_ESCAPE.sub("", line).split()) for line in text.splitlines()]
        lines = [line for line in lines if line and not _NOTE.match(line)]
        if not lines:
            return ""
        labelled = [line for line in lines if _LABELLED.match(line)]
        return ": " + (labelled or lines)[-1][:LINE_MAX]
