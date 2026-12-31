"""What was chosen with /setup in Discord. It wins over the container settings and config.yml."""

from __future__ import annotations

import json
import os
from pathlib import Path


class Settings:
    """`defaults` come from the container settings, for installs from before /setup existed."""

    def __init__(self, path: Path, defaults: dict | None = None):
        self.path = path
        self.defaults = defaults or {}
        self.chosen: dict = json.loads(path.read_text("utf-8")) if path.exists() else {}

    def get(self, name: str, fallback=None):
        value = self.chosen.get(name)
        if value is None:
            value = self.defaults.get(name)
        return fallback if value is None else value

    def save(self, **changes) -> None:
        """None forgets a choice, so that the container settings or config.yml count again."""
        chosen = {k: v for k, v in {**self.chosen, **changes}.items() if v is not None}
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps(chosen, indent=2), "utf-8")
        os.chmod(part, 0o600)
        part.replace(self.path)  # never leaves a half-written file
        self.chosen = chosen

    def overlay(self) -> dict:
        """The part that replaces sections of config.yml."""
        return {k: self.chosen[k] for k in ("ports", "share_ports", "existing") if k in self.chosen}
