"""Bounded multi-process ingestion with durable progress and failure rows."""

from __future__ import annotations

import csv
import json
import multiprocessing
import os
import signal
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .folder import (
    FolderError,
    find_folder_pdfs,
    intake_changes,
    intake_path,
    read_folder_intakes,
)
from .writer import canonical_json, ensure_store, store_writer_lock, write_grobid_input

# Reads a finished run's rows and returns extra summary sections, each a list of
# entries that is also written to the run log as rows of that `kind`.
Review = Callable[[list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]


@dataclass(frozen=True)
class BatchItem:
    input_index: int
    pdf_path: Path
    item_key: str | None
    attachment_key: str | None
    expected_doc_id: str | None = None
    source_root: Path | None = None


def _item_fields(item: BatchItem) -> dict[str, Any]:
    fields = asdict(item)
    fields["pdf_path"] = str(item.pdf_path)
    fields["source_root"] = None if item.source_root is None else str(item.source_root)
    return fields


class _SubmissionError(RuntimeError):
    def __init__(self, item: BatchItem, cause: Exception) -> None:
        super().__init__(str(cause))
        self.item = item
        self.cause = cause


def read_manifest(path: Path) -> tuple[BatchItem, ...]:
    """Read a batch manifest TSV and resolve paths beside the manifest.

    The original three-column form remains valid.  A four-column form adds a
    claimed document identifier, which is checked against the source PDF
    before that paper can be published.
    """

    manifest = path.resolve()
    with manifest.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        required = ["pdf_path", "item_key", "attachment_key"]
        with_doc_id = [*required, "doc_id"]
        with_note = [*required, "note"]
        if reader.fieldnames not in (required, with_doc_id, with_note):
            raise ValueError(
                "batch TSV header must be exactly "
                f"{required!r}, {with_doc_id!r}, or {with_note!r}"
            )
        items: list[BatchItem] = []
        for input_index, row in enumerate(reader):
            raw_pdf = (row.get("pdf_path") or "").strip()
            if not raw_pdf:
                raise ValueError(f"batch row {input_index + 2} has no pdf_path")
            pdf_path = Path(raw_pdf).expanduser()
            if not pdf_path.is_absolute():
                pdf_path = manifest.parent / pdf_path
            items.append(
                BatchItem(
                    input_index=input_index,
                    pdf_path=pdf_path.resolve(),
                    item_key=(row.get("item_key") or "").strip() or None,
                    attachment_key=(row.get("attachment_key") or "").strip() or None,
                    expected_doc_id=(row.get("doc_id") or "").strip() or None,
                )
            )
    if not items:
        raise ValueError("batch TSV contains no papers")
    return tuple(items)


def _worker(
    item: BatchItem, store: Path, ocr_languages: tuple[str, ...]
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        from .cli import ingest_one

        report = ingest_one(
            item.pdf_path,
            store,
            ocr_languages=ocr_languages,
            item_key=item.item_key,
            attachment_key=item.attachment_key,
            expected_doc_id=item.expected_doc_id,
            source_root=item.source_root,
            emit_report=False,
            update_grobid_input=False,
            lock_held=True,
        )
        actual_doc_id = report.get("doc_id")
        if item.expected_doc_id is not None and actual_doc_id != item.expected_doc_id:
            raise ValueError(
                "ingested document identifier does not match manifest: "
                f"expected {item.expected_doc_id}, got {actual_doc_id!r}"
            )
        return {
            **_item_fields(item),
            "status": "success",
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "report": report,
        }
    except Exception as exc:  # noqa: BLE001 - every paper becomes a data row
        return {
            **_item_fields(item),
            "status": "failure",
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }


def _atomic_run_log(
    path: Path,
    rows: list[dict[str, Any]],
    extra_rows: tuple[dict[str, Any], ...] = (),
) -> None:
    staging = path.parent / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, raw_temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=staging)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            for row in sorted(rows, key=lambda value: value["input_index"]):
                handle.write(canonical_json(row) + "\n")
            for row in extra_rows:
                handle.write(canonical_json(row) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(raw_temp, path)
    finally:
        with suppress(FileNotFoundError):
            Path(raw_temp).unlink()


def _submit_next(
    executor: ProcessPoolExecutor,
    pending_items: Iterator[BatchItem],
    store: Path,
    ocr_languages: tuple[str, ...],
    futures: dict[Future[dict[str, Any]], BatchItem],
) -> bool:
    try:
        item = next(pending_items)
    except StopIteration:
        return False
    try:
        future = executor.submit(_worker, item, store, ocr_languages)
    except Exception as exc:
        raise _SubmissionError(item, exc) from exc
    futures[future] = item
    return True


def _failure_row(
    item: BatchItem,
    *,
    error_type: str,
    error: str,
    elapsed_seconds: float = 0.0,
) -> dict[str, Any]:
    return {
        **_item_fields(item),
        "status": "failure",
        "elapsed_seconds": round(elapsed_seconds, 3),
        "error_type": error_type,
        "error": error,
    }


def _ocr_warning(row: dict[str, Any]) -> str | None:
    """A degraded paper is a success; say so on one line, loudly."""

    if row.get("status") != "success":
        return None
    report = row.get("report") or {}
    failures = report.get("ocr_failures") or []
    if not failures:
        return None
    pages = report.get("ocr_failed_pages") or []
    reasons = sorted({str(failure.get("reason")) for failure in failures})
    return (
        f"batch: warning {Path(row['pdf_path']).name}: OCR failed on "
        f"{len(pages)} of {len(report.get('ocr_pages') or [])} selected pages "
        f"{pages} ({', '.join(reasons)}); those pages keep the source text "
        f"layer; route={report.get('route')}"
    )


def _aggregate(
    rows: list[dict[str, Any]],
    *,
    wall_seconds: float,
    run_log: Path,
    terminated: bool,
    tripwire_max_wall_seconds: float | None,
    tripwire_triggered: bool,
) -> dict[str, Any]:
    successful = [row["report"] for row in rows if row["status"] == "success"]
    stage_names = (
        "pretells",
        "ocr",
        "docling_model_setup_one_time",
        "docling",
        "words",
        "assembly",
        "write_and_validate",
        "total",
    )
    stage_totals = {
        stage: round(
            sum(
                report.get("timings_seconds", {}).get(stage, 0.0)
                for report in successful
            ),
            3,
        )
        for stage in stage_names
    }
    page_count = sum(report.get("page_count", 0) for report in successful)
    return {
        "run_log": str(run_log),
        "papers": len(rows),
        "succeeded": len(successful),
        "failed": sum(row["status"] == "failure" for row in rows),
        "succeeded_with_failed_ocr": sum(
            1 for report in successful if report.get("ocr_failures")
        ),
        "terminated": terminated,
        "tripwire_max_wall_seconds": tripwire_max_wall_seconds,
        "tripwire_triggered": tripwire_triggered,
        "pages": page_count,
        "wall_seconds": round(wall_seconds, 3),
        "wall_seconds_per_page": round(wall_seconds / page_count, 3)
        if page_count
        else None,
        "stage_totals_seconds": stage_totals,
        "stage_seconds_per_page": {
            stage: round(value / page_count, 3) if page_count else None
            for stage, value in stage_totals.items()
        },
    }


def run_batch(
    manifest: Path,
    store: Path,
    *,
    ocr_languages: tuple[str, ...],
    workers: int,
    max_wall_seconds: float | None = None,
) -> dict[str, Any]:
    with store_writer_lock(store):
        return _run_batch(
            read_manifest(manifest),
            store,
            ocr_languages=tuple(ocr_languages),
            workers=workers,
            max_wall_seconds=max_wall_seconds,
        )


def run_folder(
    root: Path,
    store: Path,
    *,
    ocr_languages: tuple[str, ...],
    workers: int,
    limit: int | None = None,
    max_wall_seconds: float | None = None,
) -> dict[str, Any]:
    """Ingest the PDFs under `root` in relative-path order (Contract D §D.1).

    Each paper's receipt records its file name, its folder relative to `root` and
    `root` itself. Against the store's earlier intakes of the same root (other roots
    may share the store) the summary and run log list the files
    `changed_since_intake` (the new version is ingested, the old document kept) and
    those `missing_from_folder` (nothing is deleted).
    """
    if limit is not None and limit < 1:
        raise FolderError("bw-ingest folder: --limit must be at least 1")
    root = Path(os.path.abspath(root))
    every_pdf = find_folder_pdfs(root)
    if not every_pdf:
        raise FolderError(f"bw-ingest folder: no PDF files under {root}")
    present = [intake_path(pdf, root) for pdf in every_pdf]
    chosen = every_pdf if limit is None else every_pdf[:limit]
    items = tuple(
        BatchItem(index, pdf, None, None, source_root=root)
        for index, pdf in enumerate(chosen)
    )
    with store_writer_lock(store):
        previous = read_folder_intakes(store, root)

        def review(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
            ingested = [
                (present[row["input_index"]], row["report"]["doc_id"])
                for row in rows
                if row["status"] == "success"
            ]
            return intake_changes(previous, present, ingested)

        return _run_batch(
            items,
            store,
            ocr_languages=tuple(ocr_languages),
            workers=workers,
            max_wall_seconds=max_wall_seconds,
            review=review,
        )


def _run_batch(
    items: tuple[BatchItem, ...],
    store: Path,
    *,
    ocr_languages: tuple[str, ...],
    workers: int,
    max_wall_seconds: float | None = None,
    review: Review | None = None,
) -> dict[str, Any]:
    if workers < 1:
        raise ValueError("workers must be positive")
    if max_wall_seconds is not None and max_wall_seconds < 0:
        raise ValueError("max_wall_seconds must be non-negative")
    out_store = store.resolve()
    ensure_store(out_store, lock_held=True)
    run_id = datetime.now(UTC).strftime("batch-%Y%m%dT%H%M%S.%fZ")
    run_log = out_store / "runs" / f"{run_id}.jsonl"
    rows: list[dict[str, Any]] = []
    terminated = False
    tripwire_triggered = False
    started = time.perf_counter()
    last_progress = started
    eta_printed = False
    pool_failure: Exception | None = None

    def request_stop(_signum: int, _frame: Any) -> None:
        nonlocal terminated
        terminated = True
        print("batch: SIGTERM received; draining active staged papers", flush=True)

    def check_tripwire() -> bool:
        nonlocal tripwire_triggered
        if (
            max_wall_seconds is not None
            and not tripwire_triggered
            and time.perf_counter() - started > max_wall_seconds
        ):
            tripwire_triggered = True
            print(
                "batch: wall-time tripwire reached; draining active staged papers",
                flush=True,
            )
        return tripwire_triggered

    previous_handler = signal.signal(signal.SIGTERM, request_stop)
    context = multiprocessing.get_context("spawn")
    futures: dict[Future[dict[str, Any]], BatchItem] = {}
    pending_items = iter(items)
    try:
        with ProcessPoolExecutor(max_workers=workers, mp_context=context) as executor:
            for _ in range(min(workers, len(items))):
                try:
                    _submit_next(
                        executor, pending_items, out_store, ocr_languages, futures
                    )
                except _SubmissionError as exc:
                    pool_failure = exc.cause
                    rows.append(
                        _failure_row(
                            exc.item,
                            error_type=type(exc.cause).__name__,
                            error=str(exc.cause),
                            elapsed_seconds=time.perf_counter() - started,
                        )
                    )
                    _atomic_run_log(run_log, rows)
                    break
            while futures:
                done, _waiting = wait(futures, timeout=1.0, return_when=FIRST_COMPLETED)
                now = time.perf_counter()
                check_tripwire()
                if not done and now - last_progress >= 30.0:
                    print(
                        f"batch: {len(rows)}/{len(items)} complete; "
                        f"{len(futures)} active; wall={now - started:.1f}s",
                        flush=True,
                    )
                    last_progress = now
                    continue
                for future in done:
                    item = futures.pop(future)
                    try:
                        row = future.result()
                    except Exception as exc:  # a broken worker is still a paper row
                        row = _failure_row(
                            item,
                            error_type=type(exc).__name__,
                            error=str(exc),
                            elapsed_seconds=now - started,
                        )
                    rows.append(row)
                    _atomic_run_log(run_log, rows)
                    print(
                        f"batch: {len(rows)}/{len(items)} {row['status']} "
                        f"{Path(row['pdf_path']).name}",
                        flush=True,
                    )
                    warning = _ocr_warning(row)
                    if warning is not None:
                        print(warning, flush=True)
                    if len(rows) == 10 and len(items) > 10 and not eta_printed:
                        elapsed = now - started
                        eta = elapsed / len(rows) * (len(items) - len(rows))
                        print(
                            f"batch: measured ETA after 10 papers = {eta:.1f}s "
                            f"(rate={len(rows) / elapsed:.3f} papers/s)",
                            flush=True,
                        )
                        eta_printed = True
                    if not terminated and pool_failure is None and not check_tripwire():
                        try:
                            _submit_next(
                                executor,
                                pending_items,
                                out_store,
                                ocr_languages,
                                futures,
                            )
                        except _SubmissionError as exc:
                            pool_failure = exc.cause
                            rows.append(
                                _failure_row(
                                    exc.item,
                                    error_type=type(exc.cause).__name__,
                                    error=str(exc.cause),
                                    elapsed_seconds=now - started,
                                )
                            )
                            _atomic_run_log(run_log, rows)
                if now - last_progress >= 30.0:
                    print(
                        f"batch: {len(rows)}/{len(items)} complete; "
                        f"{len(futures)} active; wall={now - started:.1f}s",
                        flush=True,
                    )
                    last_progress = now
            if terminated or pool_failure is not None or tripwire_triggered:
                for item in pending_items:
                    if terminated:
                        error_type = "TerminatedBeforeStart"
                        error = "SIGTERM stopped scheduling before this paper started"
                    elif tripwire_triggered:
                        error_type = "TripwireBeforeStart"
                        error = (
                            "wall-time tripwire stopped scheduling before "
                            "this paper started"
                        )
                    else:
                        error_type = "WorkerPoolUnavailable"
                        error = (
                            "worker pool stopped scheduling after "
                            f"{type(pool_failure).__name__}: {pool_failure}"
                        )
                    rows.append(_failure_row(item, error_type=error_type, error=error))
                _atomic_run_log(run_log, rows)
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
    write_grobid_input(out_store, lock_held=True)
    summary = _aggregate(
        rows,
        wall_seconds=time.perf_counter() - started,
        run_log=run_log,
        terminated=terminated,
        tripwire_max_wall_seconds=max_wall_seconds,
        tripwire_triggered=tripwire_triggered,
    )
    if review is not None:
        sections = review(rows)
        summary.update(sections)
        extra = tuple(
            {"kind": kind, **entry}
            for kind, entries in sections.items()
            for entry in entries
        )
        _atomic_run_log(run_log, rows, extra)
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
    return summary
