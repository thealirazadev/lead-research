"""A campaign file holds the ideal client profile and the sender, in TOML."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel

from .models import ICP, Sender


class Campaign(BaseModel):
    icp: ICP
    sender: Sender

    @classmethod
    def load(cls, path: str | Path) -> Campaign:
        return cls.model_validate(tomllib.loads(Path(path).read_text(encoding="utf-8")))
