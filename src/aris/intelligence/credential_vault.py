"""Owner-bound encrypted credentials in an ignored, private runtime directory."""

import fcntl
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkstemp
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from pydantic import JsonValue, TypeAdapter

MAX_CREDENTIAL_BYTES = 131072
_OBJECT = TypeAdapter(dict[str, JsonValue])


class CredentialUnavailable(Exception):
    """Safe to expose as an unavailable connection; never includes credential content."""


def _private_stat(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise CredentialUnavailable("Credential file must be owned and private")


def _read(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        _private_stat(fd)
        if os.fstat(fd).st_size > limit:
            raise CredentialUnavailable("Credential file exceeds its size limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read(limit + 1)
    finally:
        os.close(fd)


def _replace(path: Path, value: bytes) -> None:
    fd, temporary = mkstemp(prefix=".pending-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(value)
            stream.flush()
            os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(temporary, path)
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        if fd >= 0:
            os.close(fd)
        Path(temporary).unlink(missing_ok=True)


class PrivateModelVault:
    def __init__(self, directory: Path, *, create: bool = False) -> None:
        if create:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise CredentialUnavailable("Credential directory must be owned and private")
        self.directory = directory.resolve(strict=True)
        with self._lock("initialize"):
            key_path = self.directory / "key"
            try:
                key = _read(key_path, 128)
            except FileNotFoundError:
                if not create:
                    raise CredentialUnavailable("Credential key is unavailable") from None
                if (self.directory / "host-id").exists() or next(
                    self.directory.glob("*.credential"), None
                ) is not None:
                    raise CredentialUnavailable(
                        "Cannot replace a missing existing credential key"
                    ) from None
                key = Fernet.generate_key()
                _replace(key_path, key)
            self._cipher = Fernet(key)
            host_path = self.directory / "host-id"
            try:
                host = _read(host_path, 64).decode("ascii")
            except FileNotFoundError:
                if not create:
                    raise CredentialUnavailable("Model host identity is unavailable") from None
                host = "urn:uuid:" + str(uuid4())
                _replace(host_path, host.encode("ascii"))
            if not host.startswith("urn:uuid:") or UUID(host[9:]).version != 4:
                raise CredentialUnavailable("Model host identity is invalid")
            self.host_id = host

    @contextmanager
    def _lock(self, name: str) -> Iterator[None]:
        fd = os.open(
            self.directory / (name + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            _private_stat(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def locked(self, record_id: UUID) -> Iterator[None]:
        """Serialize a credential refresh/read/atomic replacement across processes."""
        with self._lock(str(UUID(str(record_id)))):
            yield

    @contextmanager
    def runtime_lock(self) -> Iterator[None]:
        """One dispatcher owns this host's recovery boundary at a time."""
        fd = os.open(self.directory / "runtime.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            _private_stat(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CredentialUnavailable("The model runtime is already running") from None
            yield
        finally:
            os.close(fd)

    def read(self, owner_id: UUID, record_id: UUID) -> dict[str, JsonValue] | None:
        owner_id, record_id = UUID(str(owner_id)), UUID(str(record_id))
        try:
            encrypted = _read(
                self.directory / (str(record_id) + ".credential"), MAX_CREDENTIAL_BYTES * 2
            )
            body = _OBJECT.validate_json(self._cipher.decrypt(encrypted), strict=True)
            if body.get("owner_id") != str(owner_id) or body.get("record_id") != str(record_id):
                raise CredentialUnavailable("Credential owner does not match")
            return _OBJECT.validate_python(body["value"], strict=True)
        except FileNotFoundError:
            return None
        except (InvalidToken, ValueError, KeyError):
            raise CredentialUnavailable("Credential record is invalid") from None

    def write(self, owner_id: UUID, record_id: UUID, value: dict[str, JsonValue]) -> None:
        owner_id, record_id = UUID(str(owner_id)), UUID(str(record_id))
        value = _OBJECT.validate_python(value, strict=True)
        body = json.dumps(
            {"owner_id": str(owner_id), "record_id": str(record_id), "value": value},
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
        if len(body) > MAX_CREDENTIAL_BYTES:
            raise CredentialUnavailable("Credential record exceeds its size limit")
        _replace(self.directory / (str(record_id) + ".credential"), self._cipher.encrypt(body))

    def delete(self, owner_id: UUID, record_id: UUID) -> None:
        owner_id, record_id = UUID(str(owner_id)), UUID(str(record_id))
        # Confirm ownership even when a caller presents an existing opaque record ID.
        if self.read(owner_id, record_id) is not None:
            (self.directory / (str(record_id) + ".credential")).unlink()
            parent_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
