"""Choose which PDF to send to GROBID.

Prefer a retained, page-scoped repaired.pdf. Otherwise an OCR paper can use an
optional retained archive PDF if its source lacks usable text. For other cases
use source.pdf. A whole-document archive can replace good text unnecessarily,
so it is not selected when the source has a usable text layer."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pymupdf

from .writer import sha256_file

# Optional archived repaired PDFs remain read-only; new OCR papers retain their own
# repaired.pdf. The source-text gate prevents replacing a usable text layer with
# whole-document archived OCR.
SOURCE_TEXT_FLOOR = 1_000

REPAIRED = "repaired"
ARCHIVE_SANDWICH = "archive_sandwich"
SOURCE = "source"


@dataclass(frozen=True)
class Transport:
    """The file a paper's GROBID request is made of."""

    path: Path
    sent_from: str
    archive_declined: bool = False


def archived_sandwich(archive: Path | None, doc_id: str) -> Path | None:
    """The retained repaired PDF for a paper, if the archive kept one."""
    if archive is None:
        return None
    candidate = archive / doc_id / "ocrmypdf" / "ocr.pdf"
    return candidate if candidate.is_file() else None


def source_text_characters(pdf: Path, ceiling: int = SOURCE_TEXT_FLOOR) -> int:
    """Characters PyMuPDF extracts from a PDF, counted no further than ``ceiling``.

    Counting stops as soon as the ceiling is reached, so a paper with a real text layer
    costs one or two pages of extraction rather than the whole document. A PDF PyMuPDF
    cannot open has no usable text either, and counts as zero.
    """
    total = 0
    try:
        with pymupdf.open(pdf) as document:
            for page in document:
                total += len(page.get_text("text").strip())
                if total >= ceiling:
                    break
    except Exception:  # a file that will not open carries no text to lose
        return 0
    return total


def transport_matching(
    paper: Path, archive: Path | None, digest: str
) -> Transport | None:
    """Find the paper file whose bytes match the requested digest.

    Re-extraction must send the same PDF that produced the malformed pooled TEI;
    choosing another transport tier would write to a different pool key."""
    for candidate in (
        paper / "repaired.pdf",
        archived_sandwich(archive, paper.name),
        paper / "source.pdf",
    ):
        if (
            candidate is not None
            and candidate.is_file()
            and sha256_file(candidate) == digest
        ):
            sent_from = (
                REPAIRED
                if candidate.name == "repaired.pdf"
                else SOURCE
                if candidate.name == "source.pdf"
                else ARCHIVE_SANDWICH
            )
            return Transport(candidate, sent_from)
    return None


def choose_transport(paper: Path, route: str, archive: Path | None) -> Transport:
    """Pick the PDF to send for one paper: repaired, archive sandwich, or source."""
    repaired = paper / "repaired.pdf"
    if repaired.is_file():
        return Transport(repaired, REPAIRED)
    source = paper / "source.pdf"
    if route != "ocr":
        # The native route's parsed PDF is the source; a sandwich in the archive for a
        # paper that no longer takes the OCR route is not the file the store parsed.
        return Transport(source, SOURCE)
    sandwich = archived_sandwich(archive, paper.name)
    if sandwich is None:
        return Transport(source, SOURCE)
    if source_text_characters(source) < SOURCE_TEXT_FLOOR:
        return Transport(sandwich, ARCHIVE_SANDWICH)
    # A whole-document forced OCR would replace text GROBID can already read, so the
    # source is the safe choice. This count is the population where a page-scoped
    # re-ingestion — not the archive — is the real fix.
    return Transport(source, SOURCE, archive_declined=True)
