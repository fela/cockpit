"""The secrets the user hands a session from a step, such as an API key (SPEC MSG-15).

Each secret is a file named after it in one folder that only this user may open (0700), the file itself 0600.
The file holds the value encrypted with Cockpit's secret key, which lives in another folder, so a read or a search
of the secrets folder finds no value. `cockpit secret get NAME` decrypts it for the command that needs it.
The value goes to that file and nowhere else: not the database, the message, the logs or the page's storage.
The session gets the step's message, which says how to use the secret without printing it.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import threading
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from cockpit.auth import require_private_file
from cockpit.config import user_name

# Letters, digits, dash and underscore: a name that is a plain file name and nothing else (no dot, no slash), and
# that starts with a letter or digit, so `cockpit secret get NAME` never reads it as an option.
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
# An API key or token is a line well under this; the page's field takes one line.
VALUE_LIMIT = 16384
# The first line of every secret file, for whoever opens one; the encrypted value follows on the next line.
HEADER = b"Encrypted by Cockpit: `cockpit secret get <this file's name>` prints it.\n"

# One secret is written at a time, so a write's leftovers of an earlier one are never another's work in progress.
_writing = threading.Lock()

log = logging.getLogger(__name__)


class Unreadable(Exception):
    """A secret `read` cannot return: no such secret, a file Cockpit has not encrypted yet, or a key that does not
    open it."""


@dataclass
class Staged:
    """A value written beside its secret's name, waiting for `publish`."""

    path: Path
    directory: int
    partial: str
    previous: str
    published: bool = False

    def publish(self) -> None:
        """The value takes the secret's name; an earlier value stays linked aside until the block succeeded."""
        name = self.path.name
        try:
            os.link(name, self.previous, src_dir_fd=self.directory, dst_dir_fd=self.directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        os.replace(self.partial, name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
        self.published = True


@contextmanager
def staged(folder: Path, key: Path, name: str, value: str) -> Generator[Staged]:
    """Write `value`, encrypted with the key at `key`, beside the secret `name` in `folder`; the block publishes it
    inside the hand-off's transaction.

    When the block fails, also in the commit after `publish`, the secret is as it was before: an earlier value
    comes back, a new name goes. The folder is opened without following a link, made 0700 (also when it was there
    before), and every write goes through it; the file is 0600 from its first byte.
    """
    with _writing, _opened(folder) as directory:
        # Under the lock: two first hand-offs make one key, and neither writes before it is on disk.
        sealed = _sealed(value.encode(), _fernet(key, folder))
        # What a stopped server left of an earlier write holds a value too.
        for entry in os.listdir(directory):
            if entry.startswith(f".{name}."):
                os.unlink(entry, dir_fd=directory)
        # A folder in the secret's place could not be replaced: refuse it before the hand-off.
        try:
            if stat.S_ISDIR(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                raise IsADirectoryError(f"{folder / name} is a folder")
        except FileNotFoundError:
            pass
        token = uuid.uuid4().hex
        secret = Staged(folder / name, directory, f".{name}.{token}.partial", f".{name}.{token}.previous")
        try:
            _write_new(secret.partial, directory, sealed)
            yield secret
        except BaseException:
            # A restore that fails raises from here and keeps the earlier value in its `.previous` file.
            if secret.published:
                if _exists(secret.previous, directory):
                    os.replace(secret.previous, name, src_dir_fd=directory, dst_dir_fd=directory)
                else:
                    os.unlink(name, dir_fd=directory)
            _remove(secret.partial, directory)
            raise
        # The hand-off committed: a leftover that will not go must not stop its delivery. The next write of
        # this name removes it.
        try:
            _remove(secret.previous, directory)
        except OSError:
            log.exception("removing the earlier value of secret %s failed", name)


def read(folder: Path, key: Path, name: str) -> bytes:
    """The value of the secret `name` in `folder`, decrypted with the key at `key`."""
    # Also a name an earlier Cockpit took, which could start with a dash or an underscore (`secret get -- -name`).
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise Unreadable(f"{name!r} is no secret's name: a name is letters, digits, dashes and underscores")
    path = folder / name
    try:
        text = path.read_bytes()
    except FileNotFoundError:
        stored = sorted(entry.name for entry in folder.iterdir() if not entry.name.startswith(".")) if folder.is_dir() else []
        raise Unreadable(f"no secret {name}; stored: {', '.join(stored) or 'none'}") from None
    if not text.startswith(HEADER):
        raise Unreadable(f"{path} is not encrypted yet: Cockpit encrypts it when its server next starts")
    try:
        fernet = _fernet(key, None)
    except FileNotFoundError:
        raise Unreadable(f"Cockpit's secret key {key} is missing, so no secret opens") from None
    try:
        return fernet.decrypt(text[len(HEADER):].strip())
    except InvalidToken:
        raise Unreadable(f"{path} does not open with Cockpit's secret key {key}") from None


def encrypt_plain(folder: Path, key: Path) -> list[str]:
    """Encrypt in place each file in `folder` still kept as plain text, such as a secret an earlier Cockpit wrote or
    what a write it stopped in left beside one; the names it encrypted."""
    if not folder.exists():
        return []
    encrypted = []
    with _writing, _opened(folder) as directory:
        fernet = _fernet(key, folder)
        for name in sorted(os.listdir(directory)):
            if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                continue
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory), "rb") as file:
                value = file.read()
            if value.startswith(HEADER):
                continue
            partial = f".{name}.{uuid.uuid4().hex}.partial"
            _write_new(partial, directory, _sealed(value, fernet))
            os.replace(partial, name, src_dir_fd=directory, dst_dir_fd=directory)
            log.warning("encrypted secret %s, which was a plain file", name)
            encrypted.append(name)
    return encrypted


def _sealed(value: bytes, fernet: Fernet) -> bytes:
    return HEADER + fernet.encrypt(value) + b"\n"


def _fernet(key: Path, folder: Path | None) -> Fernet:
    """The cipher for Cockpit's secret key, a 0600 file at `key`. Given the secrets `folder` it is for, it makes the
    key when there is none, unless the folder holds secrets encrypted with a key that is gone: a new key would leave
    them unreadable without a word."""
    if folder is not None and not key.exists():
        sealed = _sealed_names(folder)
        if sealed:
            raise Unreadable(f"Cockpit's secret key {key} is missing, so secrets {', '.join(sealed)} do not open: put"
                             " the key back, or remove those files and hand the secrets again")
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Written aside, then linked into place, so a key file is never seen half written; a link that finds a key
        # there keeps it.
        partial = key.with_name(f".{key.name}.{uuid.uuid4().hex}.partial")
        _write_new(str(partial), None, Fernet.generate_key() + b"\n")
        try:
            os.link(partial, key)
        except FileExistsError:
            pass
        finally:
            partial.unlink()
        # The key's folder entry reaches the disk too: secrets written with a key a power cut then loses never open.
        parent = os.open(key.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    require_private_file(key)
    return Fernet(key.read_bytes().strip())


def _sealed_names(folder: Path) -> list[str]:
    """The files in `folder` that hold a value Cockpit encrypted, sorted."""
    if not folder.is_dir():
        return []
    names = []
    for entry in folder.iterdir():
        if entry.is_file() and not entry.is_symlink():
            with entry.open("rb") as file:
                if file.read(len(HEADER)) == HEADER:
                    names.append(entry.name)
    return sorted(names)


@contextmanager
def _opened(folder: Path) -> Generator[int]:
    """The folder, made when missing and 0700 always, opened without following a link."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(directory, 0o700)
        yield directory
    finally:
        os.close(directory)


def _write_new(name: str, directory: int | None, data: bytes) -> None:
    """A new file `name` holding `data`, 0600 from its first byte; an existing file of that name raises."""
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    with os.fdopen(descriptor, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def _exists(name: str, directory: int) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _remove(name: str, directory: int) -> None:
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass


def message(name: str, text: str) -> str:
    """The message that hands the step over: how to read the secret, then what the user wrote with it."""
    stored = (
        f"{user_name()} stored secret {name}, encrypted. Read it inside the command that needs it, such as"
        f" `KEY=\"$(cockpit secret get {name})\" <command>`, so its value stays out of this conversation."
    )
    return f"{stored}\n\n{text.strip()}" if text.strip() else stored
