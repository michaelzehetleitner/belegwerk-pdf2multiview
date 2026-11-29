"""The person's profile (CONTRACT-F F.3): the values `bw-ingest` must not hard-code.

The data folder is `$BELEGWERK_DATA`, else `~/Belegwerk-Daten`; the profile is
`<data>/profile.toml`, read once at start. Only what F.4 assigns to this component is
kept; unknown keys are ignored. Paths are relative to the data folder unless absolute,
`~` expanded. A person's value that is needed and missing is never guessed: the
accessor raises `ProfileError` naming the key. Precedence (F.3.1) is flag > environment
> profile > generic default; the caller asks the profile only when no flag was given.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DATA_ENVIRONMENT_VARIABLE = "BELEGWERK_DATA"
DEFAULT_DATA_FOLDER = "~/Belegwerk-Daten"
# Generic defaults (F.2, F.3): switches and the folder layout, never a person's value.
DEFAULT_STORES = "library/stores"
GROBID_BACKENDS = ("off", "lrz")  # the first is the default
VARIANTS = ("research", "legal")  # the first is the default
# `[grobid.lrz]`: everything the staged batch, its Slurm script and the errand name.
LRZ_KEYS = ("account", "host", "remote_root", "grobid_src", "clusters", "partition", "java_module")  # fmt: skip  # noqa: E501
_TESSERACT_LANGUAGE = re.compile(r"^[A-Za-z0-9_]+$")
# What F.4 assigns to `bw-ingest`; None keeps the whole table.
_KEPT: dict[str, tuple[str, ...] | None] = {"paths": None, "library": ("store",), "features": ("ocr_languages", "grobid"), "grobid": ("lrz",), "domain": None}  # fmt: skip  # noqa: E501


class ProfileError(RuntimeError):
    """A needed profile value is missing or malformed; the message names the key."""

    exit_code = 2


@dataclass(frozen=True)
class LrzGrobid:
    """The LRZ account and Slurm site values a GROBID batch is staged for."""

    account: str
    host: str
    remote_root: str
    grobid_src: str
    clusters: str
    partition: str
    java_module: str

    @property
    def endpoint(self) -> str:
        return f"{self.account}@{self.host}"


def data_folder(environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    return Path(environ.get(DATA_ENVIRONMENT_VARIABLE) or DEFAULT_DATA_FOLDER).expanduser()  # fmt: skip  # noqa: E501


@dataclass(frozen=True)
class Profile:
    """The sections of one profile file this component reads, and where it lies."""

    data: Path
    file: Path
    found: bool
    sections: Mapping[str, Any] = field(default_factory=dict)

    def _where(self) -> str:
        if self.found:
            return f"in {self.file}"
        return (
            f"— no profile at {self.file} (the data folder is "
            f"${DATA_ENVIRONMENT_VARIABLE}, else {DEFAULT_DATA_FOLDER})"
        )

    def missing(self, key: str, purpose: str) -> ProfileError:
        """The refusal for a needed key that no source supplied (F.3.1)."""
        return ProfileError(
            f"{purpose} needs profile key {key}, which is not set {self._where()}"
        )

    def _invalid(self, key: str, shape: str) -> ProfileError:
        return ProfileError(f"profile key {key} must be {shape} {self._where()}")

    def _value(self, dotted: str) -> Any:
        value: Any = self.sections
        for part in dotted.split("."):
            value = value.get(part) if isinstance(value, Mapping) else None
        return value

    def _path(self, raw: Any, key: str) -> Path:
        if not isinstance(raw, str) or not raw:
            raise self._invalid(key, "a path")
        path = Path(raw).expanduser()
        return path if path.is_absolute() else self.data / path

    def _choice(self, key: str, allowed: tuple[str, ...]) -> str:
        value = self._value(key)
        value = allowed[0] if value is None else value
        if value not in allowed:
            raise self._invalid(key, f"one of {', '.join(allowed)}")
        return value

    def stores(self) -> Path:
        """`paths.stores`, defaulting to the F.2 layout under the data folder."""
        raw = self._value("paths.stores")
        return self._path(DEFAULT_STORES if raw is None else raw, "paths.stores")

    def store(self, purpose: str) -> Path:
        """The store `bw-ingest` publishes to: `<paths.stores>/<library.store>`."""
        name = self._value("library.store")
        if name is None:
            raise self.missing("library.store", purpose)
        if not isinstance(name, str) or not name or Path(name).name != name:
            raise self._invalid("library.store", "one directory name")
        return self.stores() / name

    def ocr_languages(self, purpose: str = "ingestion") -> tuple[str, ...]:
        """`features.ocr_languages`: tesseract codes, in the order they are tried."""
        raw = self._value("features.ocr_languages")
        if raw is None:
            raise self.missing("features.ocr_languages", purpose)
        if not isinstance(raw, list) or not raw or not all(isinstance(code, str) and _TESSERACT_LANGUAGE.fullmatch(code) for code in raw):  # fmt: skip  # noqa: E501
            raise self._invalid("features.ocr_languages", 'a list like ["deu"]')
        return tuple(raw)

    def grobid(self) -> str:
        return self._choice("features.grobid", GROBID_BACKENDS)

    def variant(self) -> str:
        """`domain.variant`; read because F.4 assigns it, used by nothing here yet."""
        return self._choice("domain.variant", VARIANTS)

    def require_grobid(self, purpose: str) -> None:
        """Refuse unless `features.grobid = "lrz"`, the only backend there is."""
        if self.grobid() != "lrz":
            raise ProfileError(
                f'GROBID is off ({purpose}): set features.grobid = "lrz" and the '
                f"[grobid.lrz] table {self._where()}"
            )

    def lrz(self, purpose: str) -> LrzGrobid:
        """`[grobid.lrz]`; refuses unless GROBID is on and every key is set."""
        self.require_grobid(purpose)
        values: dict[str, str] = {}
        for key in LRZ_KEYS:
            raw = self._value(f"grobid.lrz.{key}")
            if raw is None:
                raise self.missing(f"grobid.lrz.{key}", purpose)
            if not isinstance(raw, str) or not raw:
                raise self._invalid(f"grobid.lrz.{key}", "a non-empty string")
            values[key] = raw
        return LrzGrobid(**values)

    def sandwich_archive(self, purpose: str) -> Path:
        """`grobid.lrz.sandwich_archive`: a person's path, so unset refuses.

        A set path whose directory is absent is skipped by staging, as it always was.
        """
        raw = self._value("grobid.lrz.sandwich_archive")
        if raw is None:
            raise self.missing("grobid.lrz.sandwich_archive", purpose)
        return self._path(raw, "grobid.lrz.sandwich_archive")


def read_profile(environ: Mapping[str, str] | None = None) -> Profile:
    """Read `<data>/profile.toml`; an absent file is an empty profile."""
    data = data_folder(environ)
    file = data / "profile.toml"
    if not file.is_file():
        return Profile(data=data, file=file, found=False)
    try:
        parsed = tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"profile {file} cannot be read: {exc}") from exc
    sections: dict[str, Any] = {}
    for name, keys in _KEPT.items():
        table = parsed.get(name)
        if isinstance(table, Mapping):
            kept = table if keys is None else {k: table[k] for k in keys if k in table}
            sections[name] = dict(kept)
    return Profile(data=data, file=file, found=True, sections=sections)
