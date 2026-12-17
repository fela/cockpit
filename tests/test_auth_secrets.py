"""First-start authentication secrets stay stable across overlapping server starts."""

from __future__ import annotations

import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from cockpit import auth, permissions


def test_overlapping_first_starts_read_the_same_published_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "private" / "agent-token"
    both_missing = threading.Barrier(2)
    first_finished = threading.Event()
    worker = threading.local()
    exists = Path.exists

    def missing_together(candidate: Path) -> bool:
        found = exists(candidate)
        if candidate == path and not found:
            both_missing.wait(timeout=5)
        return found

    def generate(length: int) -> str:
        if worker.name == "second":
            assert first_finished.wait(timeout=5)
        return worker.name[0] * 43

    def create(name: str) -> str:
        worker.name = name
        try:
            return auth.read_or_create_secret(path)
        finally:
            if name == "first":
                first_finished.set()

    monkeypatch.setattr(Path, "exists", missing_together)
    monkeypatch.setattr(auth.secrets, "token_urlsafe", generate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(create, "first")
        second = pool.submit(create, "second")
        returned = [first.result(timeout=10), second.result(timeout=10)]

    assert returned == ["f" * 43, "f" * 43]
    assert path.read_text() == "f" * 43 + "\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


def test_failed_initialization_leaves_no_partial_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "private" / "cookie-key"

    def interrupted(length: int) -> str:
        raise OSError("random source unavailable")

    monkeypatch.setattr(auth.secrets, "token_urlsafe", interrupted)
    with pytest.raises(OSError, match="random source unavailable"):
        auth.read_or_create_secret(path)
    assert not path.exists()
    assert list(path.parent.iterdir()) == []


def test_an_existing_private_secret_is_reused(tmp_path: Path) -> None:
    path = tmp_path / "agent-token"
    path.touch(mode=0o600)
    path.write_text("saved-secret-" * 4 + "\n")
    assert auth.read_or_create_secret(path) == "saved-secret-" * 4
    assert path.read_text() == "saved-secret-" * 4 + "\n"


def test_publication_failure_propagates_and_removes_the_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "private" / "agent-token"

    def unsupported(destination: Path, source: str) -> None:
        raise OSError("hard links unavailable")

    monkeypatch.setattr(Path, "hardlink_to", unsupported)
    with pytest.raises(OSError, match="hard links unavailable"):
        auth.read_or_create_secret(path)
    assert not path.exists()
    assert list(path.parent.iterdir()) == []


def test_the_pending_secret_is_named_as_a_key_so_cockpit_never_shows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "private" / "agent-token"
    seen: list[tuple[str, Path | None]] = []
    publish = Path.hardlink_to

    def spy(destination: Path, source: str) -> None:
        seen.append((source, permissions.showable(Path(source), tmp_path)))
        publish(destination, source)

    monkeypatch.setattr(Path, "hardlink_to", spy)
    auth.read_or_create_secret(path)
    [(pending, shown)] = seen
    assert pending.endswith(".key")
    assert shown is None


def test_the_google_client_file_must_be_a_private_web_client_with_a_real_secret(tmp_path: Path) -> None:
    path = tmp_path / "google-client.json"

    def written(text: str, mode: int) -> Path:
        path.write_text(text)
        path.chmod(mode)
        return path

    good = '{"web": {"client_id": " app.apps.googleusercontent.com ", "client_secret": "GOCSPX-0123456789abcdef"}}'
    client = auth.read_google_client(written(good, 0o600))
    assert (client.client_id, client.client_secret) == ("app.apps.googleusercontent.com", "GOCSPX-0123456789abcdef")
    with pytest.raises(ValueError, match="permissions must be 0600"):
        auth.read_google_client(written(good, 0o640))
    for text, words in (
        ('{"installed": {"client_id": "app", "client_secret": "GOCSPX-0123456789abcdef"}}', 'top-level "web" object'),
        ('{"web": {"client_id": " ", "client_secret": "GOCSPX-0123456789abcdef"}}', '"web.client_id" must be'),
        ('{"web": {"client_id": "app", "client_secret": "short"}}', '"web.client_secret" must be at least 16'),
    ):
        with pytest.raises(ValueError, match=words):
            auth.read_google_client(written(text, 0o600))
