"""Persists Preferences edited through the bot; profile.toml provides the initial values."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from ..preferences import Preferences
from .db import Database

KEY = "preferences"


class PreferencesStore:
    def __init__(self, db: Database, profile_file: Path):
        self._db = db
        self._profile_file = profile_file
        stored = db.get_json(KEY)
        if stored is None:
            self._prefs = Preferences.from_profile_file(profile_file)
            db.set_json(KEY, self._prefs.to_dict())
        else:
            self._prefs = Preferences.from_dict(stored)

    @property
    def current(self) -> Preferences:
        return self._prefs

    def update(self, change: Callable[[Preferences], None]) -> Preferences:
        """Apply a change to a copy, validate it, then persist. Raises ValueError on invalid input."""
        candidate = Preferences.from_dict(self._prefs.to_dict())
        change(candidate)
        candidate.validate()
        self._db.set_json(KEY, candidate.to_dict())
        self._prefs = candidate
        return candidate

    def reset_to_profile(self) -> Preferences:
        self._prefs = Preferences.from_profile_file(self._profile_file)
        self._db.set_json(KEY, self._prefs.to_dict())
        return self._prefs
