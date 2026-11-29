"""Structured reporting for a completed differential batch run."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections import Counter
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .batch import BatchItem, read_manifest
from .cli import diff_papers
from .writer import canonical_json

_STAGES = (
    "pretells",
    "ocr",
    "docling_model_setup_one_time",
    "docling",
    "words",
    "assembly",
    "write_and_validate",
    "total",
)


def _read_rows(path: Path) -> dict[int, dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            input_index = row.get("input_index")
            if not isinstance(input_index, int) or input_index < 0:
                raise ValueError(f"run-log line {line_number} has invalid input_index")
            if input_index in rows:
                raise ValueError(f"run log repeats input_index {input_index}")
            rows[input_index] = row
    return rows


def _reference_dir(
    item: BatchItem,
    doc_id: str | None,
    reference_store: Path | None,
) -> Path:
    beside_pdf = item.pdf_path.parent
    if (beside_pdf / "paper.sqlite").is_file():
        return beside_pdf
    if reference_store is not None and doc_id:
        candidate = reference_store / "documents" / doc_id
        if (candidate / "paper.sqlite").is_file():
            return candidate
    raise FileNotFoundError(f"reference paper.sqlite not found for {item.pdf_path}")


def _legacy_route(reference_dir: Path) -> str:
    database = reference_dir / "paper.sqlite"
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        row = connection.execute("SELECT route FROM receipt").fetchone()
        if row is None:
            raise ValueError(f"reference receipt is empty: {database}")
        return str(row[0])
    finally:
        connection.close()


def _gate_decision(legacy_route: str, new_route: str) -> str:
    decisions = {
        ("native", "native"): "retained_native",
        ("native", "ocr"): "promoted_to_ocr",
        ("ocr", "native"): "released_to_native",
        ("ocr", "ocr"): "retained_ocr",
    }
    return decisions.get((legacy_route, new_route), "unknown")


def _failed_paper(item: BatchItem, row: dict[str, Any] | None) -> dict[str, Any]:
    error = "paper has no run-log row" if row is None else str(row.get("error", ""))
    error_type = (
        "MissingRunLogRow"
        if row is None
        else str(row.get("error_type", "UnknownError"))
    )
    return {
        "input_index": item.input_index,
        "pdf_path": str(item.pdf_path),
        "item_key": item.item_key,
        "attachment_key": item.attachment_key,
        "status": "failure",
        "error_type": error_type,
        "error": error,
    }


def _successful_paper(
    item: BatchItem,
    row: dict[str, Any],
    reference_store: Path | None,
) -> dict[str, Any]:
    ingest = row.get("report")
    if not isinstance(ingest, dict):
        raise ValueError(f"successful run row {item.input_index} has no report")
    doc_id = str(ingest["doc_id"])
    reference_dir = _reference_dir(item, doc_id, reference_store)
    legacy_route = _legacy_route(reference_dir)
    new_route = str(ingest["route"])
    paper_dir = Path(str(ingest["paper_dir"]))
    differential = json.loads(
        canonical_json(asdict(diff_papers(paper_dir, reference_dir)))
    )
    timings = {
        key: float(value)
        for key, value in dict(ingest.get("timings_seconds", {})).items()
    }
    ocr_pages = [int(page) for page in ingest.get("ocr_pages", [])]
    return {
        "input_index": item.input_index,
        "doc_id": doc_id,
        "pdf_path": str(item.pdf_path),
        "item_key": item.item_key,
        "attachment_key": item.attachment_key,
        "status": "success",
        "legacy_route": legacy_route,
        "new_route": new_route,
        "gate_decision": _gate_decision(legacy_route, new_route),
        "page_count": int(ingest["page_count"]),
        "ocr_pages": ocr_pages,
        "ocr_page_count": len(ocr_pages),
        "paper_elapsed_seconds": float(row.get("elapsed_seconds", 0.0)),
        "timings_seconds": timings,
        "differential": differential,
    }


def _aggregate(
    papers: list[dict[str, Any]],
    *,
    wall_seconds: float | None,
) -> dict[str, Any]:
    successes = [paper for paper in papers if paper["status"] == "success"]
    pages = sum(paper["page_count"] for paper in successes)
    stage_totals = {
        stage: round(
            sum(paper["timings_seconds"].get(stage, 0.0) for paper in successes),
            3,
        )
        for stage in _STAGES
    }
    gate_counts = Counter(paper["gate_decision"] for paper in successes)
    legacy_ocr = [paper for paper in successes if paper["legacy_route"] == "ocr"]
    return {
        "papers": len(papers),
        "succeeded": len(successes),
        "failed": len(papers) - len(successes),
        "pages": pages,
        "wall_seconds": round(wall_seconds, 3) if wall_seconds is not None else None,
        "wall_seconds_per_page": (
            round(wall_seconds / pages, 3)
            if wall_seconds is not None and pages
            else None
        ),
        "paper_elapsed_sum_seconds": round(
            sum(paper["paper_elapsed_seconds"] for paper in successes), 3
        ),
        "stage_totals_seconds": stage_totals,
        "stage_seconds_per_page": {
            stage: round(seconds / pages, 3) if pages else None
            for stage, seconds in stage_totals.items()
        },
        "gate_counts": dict(sorted(gate_counts.items())),
        "legacy_ocr_papers": len(legacy_ocr),
        "legacy_ocr_released_to_native": sum(
            paper["gate_decision"] == "released_to_native" for paper in legacy_ocr
        ),
        "flagged_pages": sum(paper["ocr_page_count"] for paper in successes),
    }


def build_scale_report(
    manifest: Path,
    run_log: Path,
    *,
    reference_store: Path | None = None,
    wall_seconds: float | None = None,
) -> dict[str, Any]:
    """Build a deterministic report from one manifest and its completed run log."""

    items = read_manifest(manifest)
    rows = _read_rows(run_log)
    unexpected = sorted(set(rows) - {item.input_index for item in items})
    if unexpected:
        raise ValueError(
            f"run log has input indexes absent from manifest: {unexpected}"
        )
    resolved_reference_store = reference_store.resolve() if reference_store else None
    papers: list[dict[str, Any]] = []
    for item in items:
        row = rows.get(item.input_index)
        if row is None or row.get("status") != "success":
            papers.append(_failed_paper(item, row))
            continue
        try:
            papers.append(_successful_paper(item, row, resolved_reference_store))
        except Exception as exc:  # reporting one paper must not hide all other results
            papers.append(
                {
                    **_failed_paper(item, row),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "ingest_status": "success",
                }
            )
    return {
        "schema": "belegwerk/scale-differential-report.v1",
        "manifest": str(manifest.resolve()),
        "run_log": str(run_log.resolve()),
        "aggregate": _aggregate(papers, wall_seconds=wall_seconds),
        "papers": papers,
    }


def scale_report_json(report: dict[str, Any], *, pretty: bool = True) -> str:
    """Serialise a report for command output or archival."""

    if pretty:
        return json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return canonical_json(report) + "\n"


def write_scale_report(path: Path, report: dict[str, Any]) -> None:
    """Atomically write a structured scale report."""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(scale_report_json(report))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(raw_temp, path)
    finally:
        with suppress(FileNotFoundError):
            Path(raw_temp).unlink()
