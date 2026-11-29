"""Offline import and attachment of a completed GROBID batch."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .coords_repair import has_damaged_coords, repair_tei_bytes
from .grobid import pool_for
from .tei import attach_tei_file
from .writer import store_writer_lock

GROBID_RECIPE = "grobid-0.9.0-crf-full"


@dataclass(frozen=True)
class FinishResult:
    doc_id: str
    parsed_pdf_sha256: str
    pool_status: str
    attachment_status: str
    references_inserted: int
    structures_inserted: int

    def as_dict(self) -> dict[str, str | int]:
        return asdict(self)


def _manifest_hashes(value: Any) -> set[str]:
    """Collect the manifest's declared parsed-PDF hashes without trusting paths."""

    found: set[str] = set()
    if isinstance(value, dict):
        digest = value.get("parsed_pdf_sha256")
        if isinstance(digest, str):
            found.add(digest.lower())
        elif isinstance(digest, list):
            found.update(item.lower() for item in digest if isinstance(item, str))
        for child in value.values():
            found.update(_manifest_hashes(child))
    elif isinstance(value, list):
        for child in value:
            found.update(_manifest_hashes(child))
    return found


def _batch_hashes(batch_dir: Path) -> tuple[str, ...]:
    manifest_path = batch_dir / "batch_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    hashes = _manifest_hashes(manifest)
    invalid = sorted(
        digest
        for digest in hashes
        if len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    )
    if invalid:
        raise ValueError(f"invalid parsed_pdf_sha256 in batch manifest: {invalid[0]!r}")
    if not hashes:
        raise ValueError("batch manifest declares no parsed_pdf_sha256 values")
    return tuple(sorted(hashes))


def _recorded_shortfall(batch_dir: Path) -> frozenset[str]:
    """TEI names the errand recorded as never produced, from its own receipt."""
    receipt = batch_dir / "errand_receipt.json"
    if not receipt.is_file():
        return frozenset()
    value = json.loads(receipt.read_text(encoding="utf-8"))
    missing = value.get("missing_tei")
    return frozenset(missing) if isinstance(missing, list) else frozenset()


def _output_tei(batch_dir: Path, digest: str) -> Path:
    output = (batch_dir / "output").resolve()
    names = (
        f"{digest}.grobid.tei.xml",
        f"{digest}.tei.xml",
        f"{digest}.pdf.tei.xml",
    )
    candidates = [path for name in names for path in output.rglob(name)]
    candidates.extend(output.rglob(f"{digest}/document.tei.xml"))
    matches = []
    for candidate in candidates:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(output):
            raise ValueError(f"GROBID output escapes batch directory: {candidate}")
        if resolved.is_file():
            matches.append(resolved)
    if len(matches) != 1:
        message = "missing" if not matches else "ambiguous"
        raise ValueError(f"{message} GROBID output for parsed PDF {digest}")
    return matches[0]


# Repeated runs vary in generated xml:id values and application timestamps.
# Ignore those changes while preserving substantive comparisons. Require a time
# component so bibliographic years are not removed.
_RUN_NOISE = re.compile(
    rb'\sxml:id="_[A-Za-z0-9]+"'
    rb'|\sref="#_[A-Za-z0-9]+(?: #_[A-Za-z0-9]+)*"'
    rb'|\swhen="\d{4}-\d{2}-\d{2}T[\d:]+[+-]\d{4}"'
)


def _without_generated_ids(raw: bytes) -> bytes:
    """The TEI with the parts that differ between two runs of the same input removed."""
    return _RUN_NOISE.sub(b"", raw)


def _same_run_output(existing: bytes, incoming: bytes) -> bool:
    """Compare repeated TEI runs, ignoring generated IDs and timestamps.

    Funder element ordering can vary between runs. Preserve comparisons of the
    substantive text, coordinates and bibliography content."""
    left, right = _without_generated_ids(existing), _without_generated_ids(incoming)
    return left == right or sorted(left.splitlines()) == sorted(right.splitlines())


# A coords value is "page,x,y,w,h" with decimal points. A GROBID run under a
# comma-decimal locale writes "1,68,64,81,37,292,80,9,85" where it should write
# "1,68.64,81.37,292.80,9.85", and the result cannot be parsed into a rectangle at all
# — CONTRACT-C already calls coords_raw "possibly decimal-comma-malformed". The
# coordinates decide which copy is kept, and the clean one always wins:
#
#   pool malformed, batch clean  → the batch output replaces it ("repaired");
#   pool clean, batch malformed  → the pool is kept ("present"), and this is NOT a
#                                  conflict, because `grobid repair-coords` may have
#                                  repaired the pool since the batch was produced.
#
# The second case is only ever taken when the batch output, with its coordinates
# repaired, IS the pooled document: a batch output that differs in anything else is a
# real conflict and still refuses. Repairing the incoming copy costs one pass over
# bytes already in hand, and it is the only test that cannot silently drop a document.
def _is_repair_of(existing: bytes, incoming: bytes) -> bool:
    """Whether the pooled TEI is this batch output with its coordinates repaired."""
    repaired, counts = repair_tei_bytes(incoming)
    return bool(counts.values_repaired) and _same_run_output(existing, repaired)


def _import_tei(source: Path, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        existing, incoming = target.read_bytes(), source.read_bytes()
        if existing == incoming or _same_run_output(existing, incoming):
            return "present"
        if has_damaged_coords(existing) and not has_damaged_coords(incoming):
            _atomic_copy(source, target)
            return "repaired"
        if _is_repair_of(existing, incoming):
            return "present"
        raise ValueError(f"pool TEI differs from batch output: {target}")
    _atomic_copy(source, target)
    return "imported"


def _atomic_copy(source: Path, target: Path) -> None:
    descriptor, raw_staged = tempfile.mkstemp(
        prefix=".document.tei.", suffix=".tmp", dir=target.parent
    )
    os.close(descriptor)
    staged = Path(raw_staged)
    try:
        shutil.copyfile(source, staged)
        with staged.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def _papers_by_hash(store: Path) -> dict[str, list[Path]]:
    documents = store / "documents"
    matches: dict[str, list[Path]] = {}
    for paper in sorted(documents.iterdir()):
        database = paper / "paper.sqlite"
        if not paper.is_dir() or paper.name == ".staging" or not database.is_file():
            continue
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT source_sha256, parsed_pdf_sha256 FROM receipt"
            ).fetchall()
        finally:
            connection.close()
        if len(rows) != 1:
            raise ValueError(f"paper receipt must contain exactly one row: {paper}")
        for digest in {str(value).lower() for value in rows[0]}:
            matches.setdefault(digest, []).append(paper)
    return matches


def _papers_declared_by_batch(batch_dir: Path, store: Path) -> dict[str, list[Path]]:
    """Map a sent digest to the paper declared by the batch's input manifest.

    An archived repaired PDF can differ from both receipt digests. The batch records
    its source paper and provides the fallback when receipt matching finds nothing."""
    manifest = batch_dir / "input_manifest.jsonl"
    if not manifest.is_file():
        return {}
    documents = (store / "documents").resolve()
    declared: dict[str, list[Path]] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        digest = row.get("parsed_pdf", {}).get("sha256")
        paper_id = row.get("paper_ref", {}).get("paper_id")
        if not isinstance(digest, str) or not isinstance(paper_id, str):
            continue
        paper = (documents / paper_id).resolve()
        if not paper.is_relative_to(documents) or paper.parent != documents:
            raise ValueError(f"batch manifest names a paper outside the store: {paper}")
        if (paper / "paper.sqlite").is_file():
            declared.setdefault(digest.lower(), []).append(paper)
    return declared


def finish_batch(
    batch_dir: Path,
    store: Path,
    *,
    pool: Path | None = None,
) -> list[FinishResult]:
    """Import batch TEIs into the local pool and attach every matching paper."""

    with store_writer_lock(store):
        return _finish_batch(batch_dir, store, pool=pool)


def _finish_batch(
    batch_dir: Path,
    store: Path,
    *,
    pool: Path | None = None,
) -> list[FinishResult]:
    """Finish a batch while the caller holds the Contract A writer lock."""

    batch = Path(batch_dir).resolve()
    store = Path(store).resolve()
    # Resolve the pool from the library root rather than the working directory.
    pool = (pool_for(store) if pool is None else Path(pool)).resolve()
    hashes = _batch_hashes(batch)
    by_receipt = _papers_by_hash(store)
    declared = _papers_declared_by_batch(batch, store)
    papers = {
        digest: by_receipt.get(digest) or declared.get(digest, [])
        for digest in {*by_receipt, *declared}
    }
    # Skip output only when the errand explicitly recorded it as missing.
    # Other unexplained omissions remain hard failures.
    shortfall = _recorded_shortfall(batch)
    results: list[FinishResult] = []
    for digest in hashes:
        if f"{digest}.tei.xml" in shortfall:
            results.append(
                FinishResult(
                    doc_id=next(
                        (paper.name for paper in papers.get(digest, [])), "unknown"
                    ),
                    parsed_pdf_sha256=digest,
                    pool_status="absent",
                    attachment_status="no_grobid_output",
                    references_inserted=0,
                    structures_inserted=0,
                )
            )
            continue
        source = _output_tei(batch, digest)
        pooled = pool / digest / GROBID_RECIPE / "document.tei.xml"
        try:
            pool_status = _import_tei(source, pooled)
        except ValueError as exc:
            # An unexplained difference between a pooled TEI and a fresh one deserves a
            # human, but not at the price of the rest of the batch.
            results.append(
                FinishResult(
                    doc_id=next((p.name for p in papers.get(digest, [])), "unknown"),
                    parsed_pdf_sha256=digest,
                    pool_status="conflict",
                    attachment_status=f"skipped: {exc}"[:120],
                    references_inserted=0,
                    structures_inserted=0,
                )
            )
            continue
        for paper in papers.get(digest, []):
            try:
                attached = attach_tei_file(paper, pooled)
            except (ValueError, sqlite3.DatabaseError) as exc:
                # Report attachment failures and continue with other papers;
                # the CLI still exits non-zero when any row fails.
                results.append(
                    FinishResult(
                        doc_id=paper.name,
                        parsed_pdf_sha256=digest,
                        pool_status=pool_status,
                        attachment_status=f"failed: {exc}"[:120],
                        references_inserted=0,
                        structures_inserted=0,
                    )
                )
                continue
            references = int(attached["references_inserted"])
            structures = int(attached["structures_inserted"])
            results.append(
                FinishResult(
                    doc_id=paper.name,
                    parsed_pdf_sha256=digest,
                    pool_status=pool_status,
                    attachment_status=(
                        "attached" if references or structures else "unchanged"
                    ),
                    references_inserted=references,
                    structures_inserted=structures,
                )
            )
    return results
