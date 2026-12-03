"""Declarative provision-profile.yaml schema."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from .adapters import BACKUP_CATEGORIES, PLATFORM_CODES, OSMode


class BackupProfile(BaseModel):
    categories: list[str] = Field(default_factory=lambda: ["saves"])
    platforms: list[str] = Field(default_factory=list, description="Roms subfolders; empty = all")
    emus: list[str] = Field(default_factory=list, description="Emu subfolders; empty = all")
    format: Literal["dir", "zip", "tar.zst"] = "dir"
    dest: Path | None = None

    @field_validator("categories")
    @classmethod
    def _cats(cls, v: list[str]) -> list[str]:
        bad = [c for c in v if c not in BACKUP_CATEGORIES]
        if bad:
            raise ValueError(f"unknown backup categories {bad}; valid: {list(BACKUP_CATEGORIES)}")
        return v


class PlatformSpec(BaseModel):
    code: str
    core: str | None = None

    @field_validator("code")
    @classmethod
    def _code(cls, v: str) -> str:
        v = v.upper()
        if v not in PLATFORM_CODES:
            raise ValueError(f"unknown platform '{v}'; valid: {list(PLATFORM_CODES)}")
        return v


class RomSource(BaseModel):
    path: Path
    aliases: dict[str, str] = Field(default_factory=dict, description="source folder name -> platform code")


class GameData(BaseModel):
    source: Path
    dest: str | None = Field(None, description="SD-relative destination; default = the port's install dir")


class Profile(BaseModel):
    os_mode: OSMode | None = None
    target: Path | None = None
    backup: BackupProfile = Field(default_factory=BackupProfile)
    platforms: list[PlatformSpec] = Field(default_factory=list)
    ports: list[str] = Field(default_factory=list)
    rom_sources: list[RomSource] = Field(default_factory=list)
    collision: Literal["skip", "overwrite-newer", "overwrite-all", "checksum"] = "skip"
    checksum_algo: Literal["sha1", "md5"] = "sha1"
    game_data_sources: dict[str, GameData] = Field(default_factory=dict)

    @field_validator("platforms", mode="before")
    @classmethod
    def _plats(cls, v):
        return [{"code": x} if isinstance(x, str) else x for x in (v or [])]

    @field_validator("rom_sources", mode="before")
    @classmethod
    def _roms(cls, v):
        return [{"path": x} if isinstance(x, (str, Path)) else x for x in (v or [])]

    @field_validator("game_data_sources", mode="before")
    @classmethod
    def _gd(cls, v):
        return {k: ({"source": x} if isinstance(x, (str, Path)) else x) for k, x in (v or {}).items()}


def load_profile(path: Path) -> Profile:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return Profile.model_validate(data)


def save_profile(profile: Profile, path: Path) -> None:
    data = profile.model_dump(mode="json", exclude_none=True)
    Path(path).write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
