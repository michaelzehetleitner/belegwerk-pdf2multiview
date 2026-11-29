"""Withdraw prose rows that were incorrectly classified as headings.

A level-1 prose heading incorrectly roots the section paths beneath it. Withdraw
Docling prose headings or trim body prose swallowed by a GROBID heading. Preserve
document text, character offsets, geometry and page data. Gaps in structure row
ordinals are valid because readers process those rows in order. Rebuild affected
search indexes after repairing a store."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .assemble import _reads_as_prose
from .validate import validate_paper_dir
from .writer import store_writer_lock


@dataclass(frozen=True)
class Edits:
    """What to do to one paper: rows to withdraw, and rows to cut back to a heading."""

    withdraw: list[int] = field(default_factory=list)
    trim: list[tuple[int, int, int]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.withdraw or self.trim)

    def __len__(self) -> int:
        return len(self.withdraw) + len(self.trim)


@dataclass(frozen=True)
class RepairReport:
    store: str
    dry_run: bool
    papers_scanned: int = 0
    papers_repaired: int = 0
    headings_scanned: int = 0
    headings_withdrawn: int = 0
    headings_trimmed: int = 0
    papers_failed: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


_SENTENCE_BREAK = re.compile(r"\n\n|(?<=[a-zäöüß][.!?])\s+(?=[A-ZÄÖÜ])")
_TRIM_MAX_CHARACTERS = 90
_TRIM_MAX_SHARE = 0.8


def _front_heading(fragment: str) -> str | None:
    """Return a genuine heading at the front of a row with body prose attached.

    Trim at the first sentence break. Return None when the front is itself running
    text or occupies most of the row, because there is no heading to preserve."""

    stripped = fragment.strip()
    if not stripped:
        return None
    front = _SENTENCE_BREAK.split(stripped, maxsplit=1)[0].strip()
    if not front or len(front) > _TRIM_MAX_CHARACTERS:
        return None
    if _reads_as_prose(front) or len(front) >= len(stripped) * _TRIM_MAX_SHARE:
        return None
    return front


def prose_heading_ordinals(database: Path) -> tuple[Edits, int]:
    """Return prose-heading edits and the number of headings in one paper.

    Judge heading rows with character offsets regardless of extractor; skip rows
    without offsets. Re-attaching TEI can reinsert its prose headings, so a later
    attachment may need another repair."""

    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        text = bytes(connection.execute("SELECT utf8 FROM text").fetchone()[0]).decode(
            "utf-8"
        )
        rows = connection.execute(
            "SELECT ordinal, text_start, text_end FROM structure "
            "WHERE kind='heading' AND text_start IS NOT NULL"
        ).fetchall()
    finally:
        connection.close()
    withdraw: list[int] = []
    trim: list[tuple[int, int, int]] = []
    for row in rows:
        start, end = int(row["text_start"]), int(row["text_end"])
        fragment = text[start:end]
        if not _reads_as_prose(fragment):
            continue
        front = _front_heading(fragment)
        if front is None:
            withdraw.append(int(row["ordinal"]))
            continue
        offset = start + (len(fragment) - len(fragment.lstrip()))
        trim.append((int(row["ordinal"]), offset, offset + len(front)))
    return Edits(withdraw, trim), len(rows)


def _withdraw(paper: Path, edits: Edits) -> None:
    """Apply the edits to a copy, validate it, and swap it in atomically."""

    database = paper / "paper.sqlite"
    staging = paper.parent / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    descriptor, raw_staged = tempfile.mkstemp(
        prefix=f".{paper.name}.headings-", suffix=".sqlite", dir=staging
    )
    os.close(descriptor)
    staged = Path(raw_staged)
    try:
        shutil.copy2(database, staged)
        connection = sqlite3.connect(staged)
        try:
            connection.executemany(
                "DELETE FROM structure WHERE ordinal = ? AND kind='heading'",
                [(ordinal,) for ordinal in edits.withdraw],
            )
            connection.executemany(
                "UPDATE structure SET text_start = ?, text_end = ? "
                "WHERE ordinal = ? AND kind='heading'",
                [(start, end, ordinal) for ordinal, start, end in edits.trim],
            )
            connection.commit()
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError(f"repaired SQLite failed integrity_check: {paper}")
        finally:
            connection.close()
        validate_paper_dir(paper, database_path=staged)
        with staged.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(staged, database)
    finally:
        with suppress(FileNotFoundError):
            staged.unlink()


def _papers(store: Path) -> Iterator[Path]:
    documents = store / "documents"
    for paper in sorted(documents.iterdir()):
        if (paper / "paper.sqlite").is_file():
            yield paper


def repair_headings(
    store: Path,
    *,
    dry_run: bool = False,
    progress: Callable[[str], None] | None = None,
) -> RepairReport:
    """Withdraw every prose heading row in ``store``.

    A real run takes the Contract A one-writer lock. A dry run writes nothing and takes
    nothing, so it stays runnable while an ingest holds the lock.
    """

    store = Path(store).resolve()
    if dry_run:
        return _repair(store, dry_run=True, progress=progress)
    with store_writer_lock(store):
        return _repair(store, dry_run=False, progress=progress)


def _repair(
    store: Path,
    *,
    dry_run: bool,
    progress: Callable[[str], None] | None,
) -> RepairReport:
    started = time.perf_counter()
    scanned = repaired = headings = withdrawn = trimmed = 0
    failed: list[str] = []
    for paper in _papers(store):
        scanned += 1
        try:
            edits, total = prose_heading_ordinals(paper / "paper.sqlite")
        except Exception:  # a paper we cannot read is reported, never silently skipped
            failed.append(paper.name)
            continue
        headings += total
        if not edits:
            continue
        if not dry_run:
            try:
                _withdraw(paper, edits)
            except Exception:
                failed.append(paper.name)
                continue
        repaired += 1
        withdrawn += len(edits.withdraw)
        trimmed += len(edits.trim)
        if progress is not None and repaired % 200 == 0:
            progress(
                f"repaired {repaired} papers, withdrew {withdrawn}, trimmed {trimmed}"
            )
    return RepairReport(
        store=str(store),
        dry_run=dry_run,
        papers_scanned=scanned,
        papers_repaired=repaired,
        headings_scanned=headings,
        headings_withdrawn=withdrawn,
        headings_trimmed=trimmed,
        papers_failed=failed,
        elapsed_seconds=time.perf_counter() - started,
    )
