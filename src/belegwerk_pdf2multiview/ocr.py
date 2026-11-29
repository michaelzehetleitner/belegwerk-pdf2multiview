"""Page-scoped OCRmyPDF construction of a working PDF sandwich."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pymupdf

from .pretells import PageDecision

OUTPUT_TAIL_CHARACTERS = 2_000
RENDER_DPI = 300
RENDER_JPEG_QUALITY = 85


@dataclass(frozen=True)
class OcrFailure:
    """One ocrmypdf invocation that produced no usable sandwich."""

    mode: str
    pages: tuple[int, ...]
    returncode: int
    reason: str
    output_tail: str

    def as_receipt(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "pages": list(self.pages),
            "returncode": self.returncode,
            "reason": self.reason,
            "output_tail": self.output_tail,
        }


@dataclass(frozen=True)
class OcrResult:
    working_pdf: Path
    page_count: int
    flagged_pages: tuple[int, ...]
    seconds: float
    invocations: tuple[tuple[str, tuple[int, ...]], ...]
    requested: tuple[tuple[str, tuple[int, ...]], ...] = ()
    failures: tuple[OcrFailure, ...] = ()

    @property
    def enhanced_pages(self) -> tuple[int, ...]:
        """Zero-based pages whose OCR layer reached the working PDF."""

        return tuple(
            sorted({page for _mode, pages in self.invocations for page in pages})
        )

    @property
    def failed_pages(self) -> tuple[int, ...]:
        """Zero-based pages that keep the source text layer after a failure."""

        return tuple(
            sorted({page for failure in self.failures for page in failure.pages})
        )

    def as_receipt(self) -> dict[str, Any]:
        """The `ocr` quality verdict: what was asked for, what happened."""

        return {
            "requested": [
                {"mode": mode, "pages": list(pages)} for mode, pages in self.requested
            ],
            "applied": [
                {"mode": mode, "pages": list(pages)} for mode, pages in self.invocations
            ],
            "failed": [failure.as_receipt() for failure in self.failures],
            "pages_enhanced": list(self.enhanced_pages),
            "pages_kept_source_text_layer": list(self.failed_pages),
        }


def _page_spec(pages: tuple[int, ...]) -> str:
    return ",".join(str(page + 1) for page in pages)


def _capture_tail(*streams: bytes | None) -> str:
    joined = b"".join(stream for stream in streams if stream)
    return joined.decode("utf-8", errors="replace")[-OUTPUT_TAIL_CHARACTERS:]


def _output_defect(returncode: int, output: Path) -> str | None:
    """Name why an invocation's output cannot replace the working PDF."""

    if returncode != 0:
        return "ocrmypdf_exit_status"
    if not output.exists() or output.stat().st_size == 0:
        return "output_missing"
    with output.open("rb") as handle:
        if handle.read(5) != b"%PDF-":
            return "output_not_a_pdf"
    return None


def _rendered_page(page: pymupdf.Page) -> bytes:
    """The page as a greyscale JPEG at `RENDER_DPI`."""

    pixmap = page.get_pixmap(dpi=RENDER_DPI, colorspace=pymupdf.csGRAY)
    return bytes(pixmap.tobytes(output="jpg", jpg_quality=RENDER_JPEG_QUALITY))


def _prerender_pages(ocr_input: Path, pages: tuple[int, ...]) -> tuple[int, ...]:
    """Rasterise force-OCR pages in the disposable recognition copy.

    Dithered plates and light text on photographic backgrounds can lose readable
    detail when a separate rasteriser binarises them. Render greyscale JPEGs with
    PyMuPDF to control what Tesseract receives. Preserve the page rectangle so OCR
    coordinates remain aligned. The visible working PDF never receives this JPEG."""

    try:
        document = pymupdf.open(ocr_input)
    except Exception:  # not a PDF we can re-render; OCR still runs on it as-is
        return ()
    rendered: list[int] = []
    try:
        for page_index in pages:
            if not 0 <= page_index < document.page_count:
                continue
            page = document[page_index]
            try:
                raster = _rendered_page(page)
            except Exception:  # a page we cannot render is left for ocrmypdf as-is
                continue
            rectangle = page.rect
            page.clean_contents()
            page.draw_rect(rectangle, color=None, fill=(1, 1, 1), overlay=False)
            page.insert_image(rectangle, stream=raster, overlay=True)
            rendered.append(page_index)
        if rendered:
            document.saveIncr()
    finally:
        document.close()
    return tuple(rendered)


def _overlay_force_text(
    working_pdf: Path, ocr_pdf: Path, pages: tuple[int, ...], output: Path
) -> str | None:
    """Put only OCR text over source pages; keep their original visible content."""

    try:
        with pymupdf.open(working_pdf) as visible, pymupdf.open(ocr_pdf) as recognised:
            if visible.page_count != recognised.page_count:
                return "page_count_changed"
            for page_index in pages:
                source_page = visible[page_index]
                ocr_page = recognised[page_index]
                if any(
                    abs(a - b) > 0.05
                    for a, b in zip(source_page.rect, ocr_page.rect, strict=True)
                ):
                    return "page_geometry_changed"
                if ocr_page.get_drawings():
                    return "ocr_page_has_graphics"
                if any(
                    span["type"] != 3 and span["opacity"] > 0
                    for span in ocr_page.get_texttrace()
                ):
                    return "ocr_layer_not_invisible"

                # OCRmyPDF's force result consists of an OCR form and a full-page
                # image. Remove the image from the disposable result, not the source.
                image_xrefs = {image[0] for image in ocr_page.get_images(full=True)}
                for image_xref in image_xrefs:
                    ocr_page.delete_image(image_xref)

                # Textify's old OCR uses zero opacity. Remove it before inserting
                # the replacement, unless a full-page redaction would erase links
                # or annotations along with the old text.
                source_text = source_page.get_texttrace()
                has_annotations = bool(source_page.get_links()) or any(
                    source_page.annots() or ()
                )
                if (
                    source_text
                    and all(
                        span["type"] == 3 or span["opacity"] == 0
                        for span in source_text
                    )
                    and not has_annotations
                ):
                    source_page.add_redact_annot(
                        source_page.rect, fill=False, cross_out=False
                    )
                    source_page.apply_redactions(images=0, graphics=0, text=0)
                source_page.show_pdf_page(
                    source_page.rect,
                    recognised,
                    page_index,
                    keep_proportion=False,
                    overlay=True,
                )
            visible.save(output, garbage=3, deflate=True)
    except (OSError, ValueError, RuntimeError):
        return "ocr_overlay_failed"
    return None


def build_working_pdf(
    source_pdf: Path,
    working_pdf: Path,
    decisions: tuple[PageDecision, ...],
    *,
    languages: Sequence[str],
) -> OcrResult:
    """Copy the source, then OCR only explicitly selected one-based pages.

    `languages` are tesseract codes (the profile's `features.ocr_languages`).

    A failed invocation is recorded and skipped: those pages keep the source
    PDF's own text layer rather than costing the paper its ingestion.
    """

    started = time.perf_counter()
    working_pdf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_pdf, working_pdf)
    invocations: list[tuple[str, tuple[int, ...]]] = []
    requested: list[tuple[str, tuple[int, ...]]] = []
    failures: list[OcrFailure] = []
    for mode in ("force", "redo"):
        pages = tuple(
            page.page_index for page in decisions if page.ocr and page.mode == mode
        )
        if not pages:
            continue
        requested.append((mode, pages))
        with tempfile.TemporaryDirectory(dir=working_pdf.parent) as raw_tmp:
            temp_dir = Path(raw_tmp)
            output = temp_dir / "ocr.pdf"
            ocr_input = working_pdf
            if mode == "force":
                ocr_input = temp_dir / "recognition.pdf"
                shutil.copy2(working_pdf, ocr_input)
                _prerender_pages(ocr_input, pages)
            selection = "--force-ocr" if mode == "force" else "--redo-ocr"
            command = [
                "ocrmypdf",
                selection,
                "--pages",
                _page_spec(pages),
                "--tesseract-oem",
                "1",
                "--tesseract-pagesegmode",
                "3",
                "--continue-on-soft-render-error",
                "--rotate-pages",
            ]
            if mode == "force":
                command.append("--deskew")
            command.extend(
                [
                    "--oversample",
                    "300",
                    "-l",
                    "+".join(languages),
                    "--output-type",
                    "pdf",
                    "--optimize",
                    "1",
                    "--pdf-renderer",
                    "hocr",
                    str(ocr_input),
                    str(output),
                ]
            )
            completed = subprocess.run(command, capture_output=True, check=False)
            defect = _output_defect(completed.returncode, output)
            if defect is None and mode == "force":
                overlay = temp_dir / "overlay.pdf"
                defect = _overlay_force_text(working_pdf, output, pages, overlay)
                if defect is None:
                    output = overlay
            if defect is not None:
                failures.append(
                    OcrFailure(
                        mode=mode,
                        pages=pages,
                        returncode=completed.returncode,
                        reason=defect,
                        output_tail=_capture_tail(completed.stdout, completed.stderr),
                    )
                )
                continue
            output.replace(working_pdf)
        invocations.append((mode, pages))
    return OcrResult(
        working_pdf=working_pdf,
        page_count=len(decisions),
        flagged_pages=tuple(page.page_index for page in decisions if page.ocr),
        seconds=time.perf_counter() - started,
        invocations=tuple(invocations),
        requested=tuple(requested),
        failures=tuple(failures),
    )
