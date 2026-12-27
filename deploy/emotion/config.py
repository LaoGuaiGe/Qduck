"""Persistent user persona profile with a read-only factory default."""
from __future__ import annotations

from pathlib import Path

from . import personality


class PersonaStore:
    """One JSON file per board state directory; missing file means factory default."""

    def __init__(self, path):
        self.path = Path(path)

    def load(self) -> dict:
        return personality.load_persona(self.path)

    def snapshot(self) -> dict:
        profile, source = personality.load_persona_with_source(self.path)
        return {
            'profile': profile,
            'source': source,
            'factory': personality.factory_profile(),
            'fields': list(personality.FIELDS),
            'limits': dict(personality.LIMITS),
        }

    def save(self, value) -> dict:
        personality.save_persona(self.path, value)
        return self.snapshot()

    def reset(self) -> dict:
        personality.reset_persona(self.path)
        return self.snapshot()
