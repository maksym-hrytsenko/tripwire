"""Personal data: encrypted at rest, readable only with the key from .env."""

from .store import PrivateStore, PrivateStoreError, generate_key

__all__ = ["PrivateStore", "PrivateStoreError", "generate_key"]
