import io

import pytest

from cockpit.agent_stderr import LINE_MAX, TAIL_BYTES, Stderr


@pytest.mark.parametrize(("written", "said"), [
    (b"thread 'main' panicked at src/main.rs:2:5:\nboom\n"
     b"note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace\n", ": boom"),
    (b"Error: the sign-in store is locked\n    at main (index.js:1:1)\n", ": Error: the sign-in store is locked"),
    (b"note: nothing more\n", ""),
])
def test_the_reason_is_the_line_that_says_what_went_wrong(written: bytes, said: str) -> None:
    assert Stderr(io.TextIOWrapper(io.BytesIO(written)), "x").reason(ended=True) == said


def test_a_tail_cut_inside_a_character_starts_at_the_next_one() -> None:
    written = ("é" * TAIL_BYTES + "!").encode()
    assert Stderr(io.TextIOWrapper(io.BytesIO(written)), "x").reason(ended=True) == ": " + "é" * LINE_MAX
