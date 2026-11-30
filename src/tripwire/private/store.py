"""Encrypted storage for personal data (portfolio, tax lots, sales).

One JSON document, encrypted with Fernet (AES-128-CBC + HMAC-SHA256, authenticated), in
`DATA_DIR/private.enc` with file mode 600. The key lives only in `.env` (`PRIVATE_DATA_KEY`,
created with `tripwire keygen`); without it the file is unreadable, and a wrong key or a
tampered file is rejected rather than silently misread.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Callable

from cryptography.fernet import Fernet, InvalidToken

FILE_NAME = "private.enc"


class PrivateStoreError(RuntimeError):
    pass


def generate_key() -> str:
    return Fernet.generate_key().decode("ascii")


class PrivateStore:
    def __init__(self, path: Path | None, key: str):
        try:
            self._fernet = Fernet(key.encode("ascii") if isinstance(key, str) else key)
        except (ValueError, TypeError) as exc:
            raise PrivateStoreError("PRIVATE_DATA_KEY is not a valid key; create one with `tripwire keygen`") from exc
        self.path = path  # None: kept in memory only (simulation, tests)
        self._lock = threading.Lock()
        self._data: dict[str, Any] | None = None

    @classmethod
    def ephemeral(cls) -> "PrivateStore":
        return cls(None, generate_key())

    def _load(self) -> dict[str, Any]:
        if self._data is not None:
            return self._data
        if self.path is None or not self.path.is_file():
            self._data = {}
            return self._data
        try:
            plain = self._fernet.decrypt(self.path.read_bytes())
        except InvalidToken as exc:
            raise PrivateStoreError(f"{self.path} cannot be decrypted: wrong PRIVATE_DATA_KEY or damaged file") from exc
        self._data = json.loads(plain.decode("utf-8"))
        return self._data

    def _write(self, data: dict[str, Any]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        token = self._fernet.encrypt(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(token)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)

    def encrypt(self, data: bytes) -> bytes:
        return self._fernet.encrypt(data)

    def decrypt(self, token: bytes) -> bytes:
        try:
            return self._fernet.decrypt(token)
        except InvalidToken as exc:
            raise PrivateStoreError("cannot decrypt: wrong PRIVATE_DATA_KEY or damaged file") from exc

    def get(self, section: str, default: Any = None) -> Any:
        with self._lock:
            value = self._load().get(section, default)
            return copy.deepcopy(value)

    def set(self, section: str, value: Any) -> None:
        with self._lock:
            data = dict(self._load())
            data[section] = copy.deepcopy(value)
            self._write(data)
            self._data = data

    def update(self, section: str, change: Callable[[Any], Any], default: Any = None) -> Any:
        """Apply `change` to a copy of the section; it returns the new value, which is then saved."""
        with self._lock:
            data = dict(self._load())
            new_value = change(copy.deepcopy(data.get(section, default)))
            data[section] = new_value
            self._write(data)
            self._data = data
            return copy.deepcopy(new_value)
