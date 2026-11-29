"""Repair TEI coordinates malformed by a comma-decimal locale.

A rectangle is page,x,y,w,h, with decimal points in its four geometry values.
The unambiguous damaged form has nine integers: the page followed by four
whole/fraction pairs. Reinsert decimal points only for that shape and count other
shapes without guessing. Repair both pooled TEI and the corresponding structure
and reference JSON payloads, changing only the coordinate bytes."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from .validate import validate_paper_dir
from .writer import store_writer_lock

POOLED_TEI_NAME = "document.tei.xml"
_PAYLOAD_MARKER = b'"coords":"'

# A page number followed by four whole/fraction pairs, with no decimal points.
# Negative geometry values keep their minus sign on the whole part.
_DAMAGED = re.compile(r"\d+(?:,-?\d+,\d+){4}")
# More numbers than a rectangle has, but not the shape above: refused and counted.
_SUSPECT = re.compile(r"-?\d+(?:,-?\d+){5,}")
# Match coordinate attributes while excluding quoted examples in body text.
_TEI_COORDS = re.compile(rb'(?<=[\s])coords="([-0-9.,;]*)"')
# The same value inside a canonical-JSON payload, at `coords` or `attributes.coords`.
# The lookbehind excludes an escaped \"coords\" occurring inside a quoted string.
_PAYLOAD_COORDS = re.compile(rb'(?<!\\)"coords":"([-0-9.,;]*)"')


@dataclass(frozen=True)
class ValueRepair:
    """One coords value, repaired as far as it unambiguously can be."""

    value: str
    repaired: int
    refused: int


@dataclass(frozen=True)
class Counts:
    """What a repair did to a stretch of bytes."""

    values_repaired: int = 0
    fragments_repaired: int = 0
    values_refused: int = 0
    fragments_refused: int = 0

    def __add__(self, other: Counts) -> Counts:
        return Counts(
            self.values_repaired + other.values_repaired,
            self.fragments_repaired + other.fragments_repaired,
            self.values_refused + other.values_refused,
            self.fragments_refused + other.fragments_refused,
        )

    def as_dict(self, prefix: str) -> dict[str, int]:
        return {
            f"{prefix}_values_repaired": self.values_repaired,
            f"{prefix}_fragments_repaired": self.fragments_repaired,
            f"{prefix}_values_refused_wrong_shape": self.values_refused,
            f"{prefix}_fragments_refused_wrong_shape": self.fragments_refused,
        }


@dataclass(frozen=True)
class PoolResult:
    files_scanned: int = 0
    files_repaired: int = 0
    counts: Counts = field(default_factory=Counts)
    bytes_rewritten: int = 0


@dataclass(frozen=True)
class StoreResult:
    papers_scanned: int = 0
    papers_repaired: int = 0
    rows_repaired: int = 0
    counts: Counts = field(default_factory=Counts)
    bytes_rewritten: int = 0
    # Report per-paper failures without aborting other repairable updates.
    failures: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepairReport:
    """Every count the command prints and returns."""

    store: str
    pool: str
    dry_run: bool
    pool_half: PoolResult = field(default_factory=PoolResult)
    store_half: StoreResult = field(default_factory=StoreResult)
    elapsed_seconds: float = 0.0

    @property
    def bytes_rewritten(self) -> int:
        return self.pool_half.bytes_rewritten + self.store_half.bytes_rewritten

    def as_dict(self) -> dict[str, object]:
        return {
            "store": self.store,
            "pool": self.pool,
            "dry_run": self.dry_run,
            "files_scanned": self.pool_half.files_scanned,
            "files_repaired": self.pool_half.files_repaired,
            **self.pool_half.counts.as_dict("pool"),
            "papers_scanned": self.store_half.papers_scanned,
            "papers_repaired": self.store_half.papers_repaired,
            "rows_repaired": self.store_half.rows_repaired,
            "papers_failed": list(self.store_half.failures),
            **self.store_half.counts.as_dict("store"),
            "bytes_rewritten": self.bytes_rewritten,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


def repair_fragment(fragment: str) -> str | None:
    """``page,a,b,c,d,e,f,g,h`` → ``page,a.b,c.d,e.f,g.h``; None if not the damage."""

    if not _DAMAGED.fullmatch(fragment):
        return None
    page, *numbers = fragment.split(",")
    pairs = (f"{numbers[i]}.{numbers[i + 1]}" for i in range(0, len(numbers), 2))
    return ",".join([page, *pairs])


def repair_coords_value(value: str) -> ValueRepair:
    """Repair each ``;``-separated fragment of one coords value independently."""

    repaired = refused = 0
    rebuilt: list[str] = []
    for fragment in value.split(";"):
        fixed = repair_fragment(fragment)
        if fixed is not None:
            repaired += 1
            rebuilt.append(fixed)
            continue
        refused += 1 if _SUSPECT.fullmatch(fragment) else 0
        rebuilt.append(fragment)
    return ValueRepair(";".join(rebuilt) if repaired else value, repaired, refused)


def _repair_values(raw: bytes, pattern: re.Pattern[bytes]) -> tuple[bytes, Counts]:
    """Substitute repaired coords values into ``raw``, touching nothing else.

    Only the bytes of a value that actually changes are replaced, so a file or a payload
    carrying no damage comes back as the very object that went in.
    """

    pieces: list[bytes] = []
    cursor = 0
    counts = Counts()
    for match in pattern.finditer(raw):
        result = repair_coords_value(match.group(1).decode("ascii"))
        counts = counts + Counts(
            values_repaired=1 if result.repaired else 0,
            fragments_repaired=result.repaired,
            values_refused=1 if result.refused else 0,
            fragments_refused=result.refused,
        )
        if not result.repaired:
            continue
        pieces.append(raw[cursor : match.start(1)])
        pieces.append(result.value.encode("ascii"))
        cursor = match.end(1)
    if not counts.values_repaired:
        return raw, counts
    pieces.append(raw[cursor:])
    return b"".join(pieces), counts


def repair_tei_bytes(raw: bytes) -> tuple[bytes, Counts]:
    """A TEI document with every damaged coords attribute repaired."""

    return _repair_values(raw, _TEI_COORDS)


def repair_payload_bytes(raw: bytes) -> tuple[bytes, Counts]:
    """One structure or references payload with its stored coords repaired."""

    return _repair_values(raw, _PAYLOAD_COORDS)


def has_damaged_coords(raw: bytes) -> bool:
    """Detect malformed coordinates, including multi-fragment values."""

    return bool(repair_tei_bytes(raw)[1].values_repaired)


class _Ticker:
    """A run over more than ten items reports progress every 30 seconds."""

    def __init__(
        self, progress: Callable[[str], None] | None, total: int, noun: str
    ) -> None:
        self.progress, self.total, self.noun = progress, total, noun
        self.started = self.last = time.monotonic()
        if progress is not None and total > 10:
            progress(f"{total} {noun}s to scan")

    def tick(self, done: int) -> None:
        now = time.monotonic()
        if self.progress is None or now - self.last < 30:
            return
        self.last = now
        rate = done / max(now - self.started, 1e-9)
        remaining = (self.total - done) / rate if rate else 0.0
        self.progress(
            f"{done}/{self.total} {self.noun}s, {now - self.started:.0f}s elapsed, "
            f"~{remaining:.0f}s left"
        )


def _atomic_write(target: Path, payload: bytes) -> None:
    """Replace ``target`` with ``payload``, the way `_atomic_copy` publishes a TEI."""

    descriptor, raw_staged = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    staged = Path(raw_staged)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def repair_pool(
    pool: Path,
    *,
    dry_run: bool = False,
    progress: Callable[[str], None] | None = None,
) -> PoolResult:
    """Repair every pooled TEI in place, atomically, under whatever recipe it sits."""

    pool = Path(pool)
    # An absent pool must not be read as "nothing is damaged": a silent zero is exactly
    # the report that would hide the defect, as `stage_batch` already notes.
    if not pool.is_dir():
        raise FileNotFoundError(f"no TEI pool at {pool}")
    files = sorted(pool.rglob(POOLED_TEI_NAME))
    scanned = repaired = written = 0
    counts = Counts()
    ticker = _Ticker(progress, len(files), "pool file")
    for path in files:
        scanned += 1
        fixed, here = repair_tei_bytes(path.read_bytes())
        counts = counts + here
        if here.values_repaired:
            repaired += 1
            written += len(fixed)
            if not dry_run:
                _atomic_write(path, fixed)
        ticker.tick(scanned)
    return PoolResult(scanned, repaired, counts, 0 if dry_run else written)


def _coords_rows(database: Path) -> list[tuple[str, int, bytes]]:
    """Read coordinate-bearing structure and reference rows of one paper."""

    tables = (("structure", "structure"), ("references", '"references"'))
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        rows: list[tuple[str, int, bytes]] = []
        for table, quoted in tables:
            rows.extend(
                (table, ordinal, bytes(payload))
                for ordinal, payload in connection.execute(
                    f"SELECT ordinal, payload FROM {quoted} "
                    "WHERE instr(payload, ?) > 0",
                    (_PAYLOAD_MARKER,),
                )
            )
        return rows
    finally:
        connection.close()


def _rewrite_paper(paper: Path, rows: list[tuple[str, int, bytes]]) -> int:
    """Update a copy of paper.sqlite, validate it, and swap it in atomically."""

    database = paper / "paper.sqlite"
    staging = paper.parent / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    descriptor, raw_staged = tempfile.mkstemp(
        prefix=f".{paper.name}.coords-", suffix=".sqlite", dir=staging
    )
    os.close(descriptor)
    staged = Path(raw_staged)
    try:
        shutil.copy2(database, staged)
        connection = sqlite3.connect(staged)
        try:
            for table, ordinal, payload in rows:
                target = '"references"' if table == "references" else "structure"
                connection.execute(
                    f"UPDATE {target} SET payload = ? WHERE ordinal = ?",
                    (payload, ordinal),
                )
            connection.commit()
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError(f"repaired SQLite failed integrity_check: {paper}")
        finally:
            connection.close()
        validate_paper_dir(paper, database_path=staged)
        size = staged.stat().st_size
        with staged.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(staged, database)
        return size
    finally:
        with suppress(FileNotFoundError):
            staged.unlink()


def repair_store_rows(
    store: Path,
    *,
    dry_run: bool = False,
    progress: Callable[[str], None] | None = None,
) -> StoreResult:
    """Repair the projections the store itself carries, paper by paper."""

    papers = sorted(
        path
        for path in (Path(store) / "documents").iterdir()
        if path.is_dir() and path.name.startswith("zot_")
    )
    scanned = repaired_papers = repaired_rows = written = 0
    counts = Counts()
    failures: list[str] = []
    ticker = _Ticker(progress, len(papers), "paper")
    for paper in papers:
        # Contract A A.8: a reader tolerates a paper appearing or being swapped between
        # two steps of a walk, so an incomplete directory is passed over, not an error.
        if not (paper / "paper.sqlite").is_file():
            continue
        scanned += 1
        changed: list[tuple[str, int, bytes]] = []
        for table, ordinal, payload in _coords_rows(paper / "paper.sqlite"):
            fixed, here = repair_payload_bytes(payload)
            counts = counts + here
            if here.values_repaired:
                changed.append((table, ordinal, fixed))
        if changed:
            if dry_run:
                repaired_papers += 1
                repaired_rows += len(changed)
            else:
                try:
                    written += _rewrite_paper(paper, changed)
                except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                    failures.append(f"{paper.name}: {exc}"[:160])
                else:
                    repaired_papers += 1
                    repaired_rows += len(changed)
        ticker.tick(scanned)
    return StoreResult(
        scanned, repaired_papers, repaired_rows, counts, written, tuple(failures)
    )


def repair_coords(
    store: Path,
    *,
    pool: Path | None = None,
    dry_run: bool = False,
    progress: Callable[[str], None] | None = None,
) -> RepairReport:
    """Repair the TEI pool serving ``store`` and the projections inside ``store``.

    A real run takes the Contract A one-writer lock for both halves: pool and paper rows
    are the same library, and `grobid finish` writes both. A dry run writes nothing and
    therefore takes nothing — it has to stay runnable while an ingest holds the lock.
    """

    from .grobid import pool_for

    store = Path(store).resolve()
    pool = (pool_for(store) if pool is None else Path(pool)).resolve()
    if dry_run:
        return _repair_coords(store, pool, dry_run=True, progress=progress)
    with store_writer_lock(store):
        return _repair_coords(store, pool, dry_run=False, progress=progress)


def _repair_coords(
    store: Path,
    pool: Path,
    *,
    dry_run: bool,
    progress: Callable[[str], None] | None,
) -> RepairReport:
    started = time.perf_counter()
    pool_half = repair_pool(pool, dry_run=dry_run, progress=progress)
    store_half = repair_store_rows(store, dry_run=dry_run, progress=progress)
    return RepairReport(
        store=str(store),
        pool=str(pool),
        dry_run=dry_run,
        pool_half=pool_half,
        store_half=store_half,
        elapsed_seconds=time.perf_counter() - started,
    )
