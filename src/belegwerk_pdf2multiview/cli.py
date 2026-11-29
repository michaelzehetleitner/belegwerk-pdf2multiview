"""Command-line entry points for one-paper ingestion and comparison."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from .assemble import assemble

# The differential test lives in its own module (split rather than raise the
# per-file line budget checked by scripts/loc.py); both names stay importable
# from here, where they began.
from .diff import DiffReport, diff_papers
from .docling_run import docling_options, run_docling
from .folder import (
    FolderError,
    intake_root,
    read_source_location,
    source_location,
)
from .ocr import OcrResult, build_working_pdf
from .pretells import PageDecision, assess_and_decide
from .profile import Profile, ProfileError, read_profile
from .validate import validate_paper_dir
from .words import extract_words, page_frames
from .writer import (
    StaleStoreLockError,
    StoreBusyError,
    document_id,
    ensure_store,
    publish_paper,
    store_writer_lock,
    write_grobid_input,
)

__all__ = ["DiffReport", "diff_papers", "ingest_one", "ingest_recipe", "main"]


def _command_version(command: list[str]) -> str:
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    return (result.stdout or result.stderr).splitlines()[0]


@lru_cache(maxsize=1)
def _engine_versions() -> dict[str, str]:
    return {
        "docling": importlib.metadata.version("docling"),
        "pymupdf": importlib.metadata.version("pymupdf"),
        "numpy": importlib.metadata.version("numpy"),
        "ocrmypdf": _command_version(["ocrmypdf", "--version"]),
        "tesseract": _command_version(["tesseract", "--version"]),
    }


def _page_verdicts(
    decisions: tuple[PageDecision, ...], ocr_result: OcrResult
) -> list[dict[str, Any]]:
    """Per-page decisions, each flagged page saying whether OCR reached it."""

    failed = set(ocr_result.failed_pages)
    verdicts: list[dict[str, Any]] = []
    for decision in decisions:
        verdict = decision.as_receipt()
        if decision.ocr:
            verdict["ocr_applied"] = decision.page_index not in failed
        verdicts.append(verdict)
    return verdicts


def ingest_recipe(
    ocr_languages: Sequence[str],
    invocations: Sequence[tuple[str, Sequence[int]]],
) -> dict[str, Any]:
    """The recipe a paper's receipt digests; the languages are the profile's."""
    return {
        "docling": docling_options(ocr_languages),
        "ocrmypdf": {
            "languages": "+".join(ocr_languages),
            "output_type": "pdf",
            "optimise": 1,
            "renderer": "hocr",
            "pages_only": True,
            "invocations": [
                {"mode": mode, "pages": list(pages)} for mode, pages in invocations
            ],
        },
    }


def ingest_one(
    pdf: Path,
    store: Path,
    *,
    ocr_languages: Sequence[str],
    item_key: str | None = None,
    attachment_key: str | None = None,
    zotero_library_id: str | None = None,
    replace: bool = False,
    expected_doc_id: str | None = None,
    source_root: Path | None = None,
    emit_report: bool = True,
    update_grobid_input: bool = True,
    lock_held: bool = False,
) -> dict[str, Any]:
    if not lock_held:
        with store_writer_lock(store):
            return ingest_one(
                pdf,
                store,
                ocr_languages=ocr_languages,
                item_key=item_key,
                attachment_key=attachment_key,
                zotero_library_id=zotero_library_id,
                replace=replace,
                expected_doc_id=expected_doc_id,
                source_root=source_root,
                emit_report=emit_report,
                update_grobid_input=update_grobid_input,
                lock_held=True,
            )
    source_name, source_folder = source_location(pdf, source_root)
    root_path = intake_root(source_root)
    pdf = pdf.resolve()
    store = store.resolve()
    ensure_store(store, lock_held=True)
    doc_id = document_id(pdf)
    if expected_doc_id is not None and doc_id != expected_doc_id:
        raise ValueError(
            "source PDF document identifier does not match manifest: "
            f"expected {expected_doc_id}, got {doc_id}"
        )
    existing = store / "documents" / doc_id
    if existing.exists() and not replace:
        report = {"doc_id": doc_id, "paper_dir": str(existing), "skipped": True}
        if emit_report:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        return report
    if existing.exists():
        # Contract A §A.3: a document keeps the name of its first ingestion; a
        # rebuild under --replace is not a new intake.
        with suppress(sqlite3.Error):
            first = read_source_location(existing)
            if first[0] is not None:
                source_name, source_folder, root_path = first

    total_started = time.perf_counter()
    started = time.perf_counter()
    decisions = assess_and_decide(pdf)
    pretell_seconds = time.perf_counter() - started
    page_count = len(decisions)

    staging_root = store / "documents" / ".staging"
    with tempfile.TemporaryDirectory(
        prefix=f".{doc_id}.work-", dir=staging_root
    ) as raw_work:
        working_pdf = Path(raw_work) / "working.pdf"
        ocr_result = build_working_pdf(
            pdf, working_pdf, decisions, languages=ocr_languages
        )
        # The route names what the parsed PDF actually is: flagging pages is a
        # plan, an applied invocation is the deed.  With every invocation failed
        # the working PDF is the copied source, so the paper is native.
        route = "ocr" if ocr_result.invocations else "native"

        docling_result = run_docling(working_pdf, ocr_languages)

        started = time.perf_counter()
        words = extract_words(working_pdf)
        frames = page_frames(pdf, working_pdf)
        words_seconds = time.perf_counter() - started

        started = time.perf_counter()
        assembly = assemble(
            docling_result.document,
            words,
            docling_result.page_texts,
            frames,
        )
        assembly_seconds = time.perf_counter() - started

        quality = {
            "schema": "belegwerk/page-text-assessment.v1",
            "pages": _page_verdicts(decisions, ocr_result),
            "ocr": ocr_result.as_receipt(),
            "assembly": {
                "dehyphenated_line_breaks": assembly.dehyphenated_line_breaks,
                "line_break_hyphens_retained": assembly.line_break_hyphens_retained,
                "furniture_tokens_excluded": assembly.furniture_tokens_excluded,
            },
        }
        recipe = ingest_recipe(ocr_languages, ocr_result.invocations)
        started = time.perf_counter()
        write_result = publish_paper(
            store,
            pdf,
            working_pdf,
            assembly,
            route=route,
            recipe_config=recipe,
            engine_versions=_engine_versions(),
            quality_verdicts=quality,
            docling_document=docling_result.document,
            zotero_library_id=zotero_library_id,
            item_key=item_key,
            attachment_key=attachment_key,
            source_name=source_name,
            source_folder=source_folder,
            source_root=root_path,
            replace=replace,
            update_grobid_input=update_grobid_input,
            lock_held=True,
        )
        write_seconds = time.perf_counter() - started

    total_seconds = time.perf_counter() - total_started
    validation = validate_paper_dir(write_result.paper_dir)
    timings = {
        "pretells": pretell_seconds,
        "ocr": ocr_result.seconds,
        "docling_model_setup_one_time": docling_result.model_load_seconds,
        "docling": docling_result.conversion_seconds,
        "words": words_seconds,
        "assembly": assembly_seconds,
        "write_and_validate": write_seconds,
        "total": total_seconds,
        "seconds_per_page": total_seconds / page_count if page_count else 0.0,
        "old_pipeline_seconds_per_page": 13.0,
    }
    report = {
        "doc_id": doc_id,
        "paper_dir": str(write_result.paper_dir),
        "skipped": write_result.skipped,
        "route": route,
        "page_count": page_count,
        "ocr_pages": [page.page_index + 1 for page in decisions if page.ocr],
        "ocr_failed_pages": [page + 1 for page in ocr_result.failed_pages],
        "ocr_failures": [
            {
                "mode": failure.mode,
                "pages": [page + 1 for page in failure.pages],
                "returncode": failure.returncode,
                "reason": failure.reason,
            }
            for failure in ocr_result.failures
        ],
        "timings_seconds": {key: round(value, 3) for key, value in timings.items()},
        "validation": validation,
    }
    if emit_report:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    return report


def build_grobid_input(store: Path) -> Path:
    return write_grobid_input(store)


def attach_tei(
    paper_dir: Path, tei_xml: Path, *, replace: bool = False
) -> dict[str, Any]:
    from .tei import attach_tei_file

    paper_dir = paper_dir.resolve()
    with store_writer_lock(paper_dir.parent.parent):
        return attach_tei_file(paper_dir, tei_xml, replace=replace)


_OUT_HELP = (
    "the store to publish to; defaults to <paths.stores>/<library.store> from the "
    "profile, and is required without one"
)


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return value


def _ingest_settings(args: argparse.Namespace) -> tuple[Path, tuple[str, ...]]:
    """Store and OCR languages for `one`/`batch`/`folder`: flag > profile (F.3.1)."""
    profile = read_profile()
    purpose = f"bw-ingest {args.command}"
    store = args.out or profile.store(f"{purpose} without --out")
    return store, profile.ocr_languages(purpose)


def _grobid_profile(args: argparse.Namespace) -> Profile:
    """The profile, read once, refusing every GROBID command while GROBID is off."""
    profile = read_profile()
    profile.require_grobid(f"bw-ingest grobid {args.grobid_command}")
    return profile


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bw-ingest")
    subparsers = parser.add_subparsers(dest="command", required=True)
    one = subparsers.add_parser("one")
    one.add_argument("pdf", type=Path)
    one.add_argument("--out", type=Path, help=_OUT_HELP)
    one.add_argument("--item-key")
    one.add_argument("--attachment-key")
    one.add_argument("--zotero-library-id")
    one.add_argument("--replace", action="store_true")
    batch = subparsers.add_parser("batch")
    batch.add_argument("manifest", type=Path)
    batch.add_argument("--out", type=Path, help=_OUT_HELP)
    batch.add_argument("--workers", type=int, required=True)
    batch.add_argument(
        "--max-wall-seconds",
        type=float,
        help="stop scheduling new papers after this elapsed wall time",
    )
    folder = subparsers.add_parser(
        "folder",
        help="ingest every PDF under a folder (recursive, hidden files skipped, in "
        "relative-path order); each receipt keeps the file name and its folder",
    )
    folder.add_argument("dir", type=Path)
    folder.add_argument(
        "--limit", type=_positive_int, help="ingest only the first N PDFs"
    )
    folder.add_argument("--out", type=Path, help=_OUT_HELP)
    folder.add_argument("--workers", type=_positive_int, default=1)
    diff = subparsers.add_parser("diff")
    diff.add_argument("paper_dir", type=Path)
    diff.add_argument("reference_dir", type=Path)
    grobid = subparsers.add_parser("grobid-input")
    grobid.add_argument("store", type=Path)
    grobid_flow = subparsers.add_parser("grobid")
    grobid_commands = grobid_flow.add_subparsers(dest="grobid_command", required=True)
    grobid_stage = grobid_commands.add_parser("stage")
    grobid_stage.add_argument("store", type=Path)
    selection = grobid_stage.add_mutually_exclusive_group(required=True)
    selection.add_argument("--doc-ids", type=Path)
    selection.add_argument("--all-missing", action="store_true")
    selection.add_argument(
        "--redo-malformed-coords",
        action="store_true",
        help="re-send papers whose pooled TEI has unparseable decimal-comma "
        "coordinates; asked for by the defect, not by absence",
    )
    grobid_stage.add_argument("--batch-id", required=True)
    grobid_stage.add_argument(
        "--sandwich-archive",
        type=Path,
        help="retained OCR sandwich archive; defaults to the profile's "
        "grobid.lrz.sandwich_archive, one of the two is required, and a directory "
        "that does not exist is skipped",
    )
    grobid_check = grobid_commands.add_parser("check")
    grobid_check.add_argument("batch_dir", type=Path)
    grobid_errand = grobid_commands.add_parser("errand")
    grobid_errand.add_argument("batch_dir", type=Path)
    grobid_errand.add_argument("--operator-confirm", action="store_true")
    grobid_errand.add_argument("--accept-partial", action="store_true")
    grobid_finish = grobid_commands.add_parser("finish")
    grobid_finish.add_argument("batch_dir", type=Path)
    grobid_finish.add_argument("store", type=Path)
    repair = grobid_commands.add_parser(
        "repair-coords",
        help="restore the decimal points a comma-decimal GROBID locale wrote as "
        "commas, in the TEI pool serving the store and in the store's own rows",
    )
    repair.add_argument("store", type=Path)
    repair.add_argument(
        "--dry-run",
        action="store_true",
        help="report the same counts and write nothing; takes no writer lock",
    )
    headings = subparsers.add_parser(
        "repair-headings",
        help="withdraw the heading rows that are really sentences, in place; "
        "legacy papers may still carry them, incorrectly rooting the section "
        "paths beneath them",
    )
    headings.add_argument("store", type=Path)
    headings.add_argument(
        "--dry-run",
        action="store_true",
        help="report the same counts and write nothing; takes no writer lock",
    )
    attach = subparsers.add_parser("attach-tei")
    attach.add_argument("paper_dir", type=Path)
    attach.add_argument("tei_xml", type=Path)
    attach.add_argument(
        "--replace",
        action="store_true",
        help="drop the previously attached projection first; without this a "
        "re-extraction is skipped row by row on colliding TEI ids",
    )
    return parser


def _main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "one":
        store, ocr_languages = _ingest_settings(args)
        ingest_one(
            args.pdf,
            store,
            ocr_languages=ocr_languages,
            item_key=args.item_key,
            attachment_key=args.attachment_key,
            zotero_library_id=args.zotero_library_id,
            replace=args.replace,
        )
        return 0
    if args.command == "diff":
        report = diff_papers(args.paper_dir, args.reference_dir)
        print(json.dumps(asdict(report), indent=2, ensure_ascii=False))
        return 0 if report.passed else 2
    if args.command == "batch":
        from .batch import run_batch

        store, ocr_languages = _ingest_settings(args)
        run_batch(
            args.manifest,
            store,
            ocr_languages=ocr_languages,
            workers=args.workers,
            max_wall_seconds=args.max_wall_seconds,
        )
        return 0
    if args.command == "folder":
        from .batch import run_folder

        store, ocr_languages = _ingest_settings(args)
        run_folder(
            args.dir,
            store,
            ocr_languages=ocr_languages,
            workers=args.workers,
            limit=args.limit,
        )
        return 0
    if args.command == "grobid-input":
        print(build_grobid_input(args.store))
        return 0
    if args.command == "grobid":
        profile = _grobid_profile(args)
        purpose = f"bw-ingest grobid {args.grobid_command}"
        if args.grobid_command == "stage":
            from .grobid import stage_batch

            lrz = profile.lrz(purpose)
            archive = args.sandwich_archive or profile.sandwich_archive(
                f"{purpose} without --sandwich-archive"
            )

            # The pool is resolved from the store (CONTRACT-A A.1), not from the working
            # directory, and stage_batch refuses to run if it is not there.
            result = stage_batch(
                args.store,
                batch_id=args.batch_id,
                doc_ids_file=args.doc_ids,
                all_missing=args.all_missing,
                redo_malformed_coords=args.redo_malformed_coords,
                sandwich_archive=archive,
                lrz=lrz,
            )
            print(json.dumps(asdict(result), indent=2, default=str))
            if result.unrepairable_source_gone:
                print(
                    f"stage: {result.unrepairable_source_gone} paper(s) have malformed "
                    "TEI that cannot be replaced — the file that produced it is gone",
                    file=sys.stderr,
                )
            if result.ocr_route_sent_from_source:
                print(
                    f"stage: {result.ocr_route_sent_from_source} OCR-route paper(s) "
                    "are being sent source.pdf — the file the router rejected — "
                    "because neither a retained repaired.pdf nor an archived sandwich "
                    "exists for them",
                    file=sys.stderr,
                )
            if result.archive_declined_source_has_text:
                print(
                    f"stage: {result.archive_declined_source_has_text} OCR-route "
                    "paper(s) have an archived sandwich that was NOT used, because "
                    "source.pdf carries text of its own and the archive holds only a "
                    "whole-document forced OCR; a page-scoped re-ingestion is the fix",
                    file=sys.stderr,
                )
            return 0
        if args.grobid_command == "check":
            from .grobid import check_batch

            result = check_batch(args.batch_dir, profile.lrz(purpose))
            summary = {
                key: getattr(result, key)
                for key in ("batch_dir", "input_count", "elapsed_seconds")
            }
            print(json.dumps(summary, indent=2, default=str))
            return 0
        if args.grobid_command == "errand":
            from .grobid_errand import run_errand

            status = run_errand(
                args.batch_dir,
                lrz=profile.lrz(purpose),
                operator_confirm=args.operator_confirm,
                accept_partial=args.accept_partial,
            )
            # Print the durable receipt so each errand step has a visible outcome.
            receipt = Path(args.batch_dir) / "errand_receipt.json"
            if receipt.is_file():
                print(receipt.read_text(encoding="utf-8").rstrip())
            return status
        if args.grobid_command == "finish":
            from .grobid_finish import finish_batch

            rows = finish_batch(args.batch_dir, args.store)
            print(
                "doc_id\tparsed_pdf_sha256\tpool\tattachment\t"
                "references_inserted\tstructures_inserted"
            )
            for row in rows:
                print(
                    f"{row.doc_id}\t{row.parsed_pdf_sha256}\t{row.pool_status}\t"
                    f"{row.attachment_status}\t{row.references_inserted}\t"
                    f"{row.structures_inserted}"
                )
            failed = [row for row in rows if row.attachment_status.startswith("failed")]
            if failed:
                print(
                    f"{len(failed)} paper(s) could not be attached; see the rows above",
                    file=sys.stderr,
                )
            return 1 if failed else 0
        if args.grobid_command == "repair-coords":
            from .coords_repair import repair_coords

            report = repair_coords(
                args.store,
                dry_run=args.dry_run,
                progress=lambda line: print(f"repair-coords: {line}", file=sys.stderr),
            )
            print(json.dumps(report.as_dict(), indent=2, ensure_ascii=False))
            refused = (
                report.pool_half.counts.fragments_refused
                + report.store_half.counts.fragments_refused
            )
            if refused:
                print(
                    f"repair-coords: {refused} fragment(s) left untouched — more "
                    "numbers than a rectangle has, but not the shape this repair "
                    "understands; they are never guessed at",
                    file=sys.stderr,
                )
            for failure in report.store_half.failures:
                print(f"repair-coords: paper not updated: {failure}", file=sys.stderr)
            return 1 if report.store_half.failures else 0
    if args.command == "repair-headings":
        from .heading_repair import repair_headings

        report = repair_headings(
            args.store,
            dry_run=args.dry_run,
            progress=lambda line: print(f"repair-headings: {line}", file=sys.stderr),
        )
        print(json.dumps(report.as_dict(), indent=2, ensure_ascii=False))
        for failure in report.papers_failed:
            print(f"repair-headings: paper not updated: {failure}", file=sys.stderr)
        if not report.dry_run and report.headings_withdrawn:
            print(
                "repair-headings: rebuild the search index — the withdrawn rows are "
                "still in every heading path it holds",
                file=sys.stderr,
            )
        return 1 if report.papers_failed else 0
    if args.command == "attach-tei":
        print(
            json.dumps(
                attach_tei(args.paper_dir, args.tei_xml, replace=args.replace),
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    raise AssertionError("unreachable")


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except (StoreBusyError, StaleStoreLockError, ProfileError, FolderError) as exc:
        print(exc, file=sys.stderr)
        return exc.exit_code
