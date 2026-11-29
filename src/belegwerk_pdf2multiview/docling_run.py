"""The single process-scoped Docling pass required by Contract D."""

from __future__ import annotations

import copy
import importlib.metadata
import os
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DOCLING_VERSION = "2.111.0"
DOCLING_DEVICE = "cpu"
DOCLING_NUM_THREADS = 4
HERON_REVISION = "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"
TESSERACT_PSM = 3

# The OCR languages are the person's (CONTRACT-F `features.ocr_languages`) and are
# passed in; everything else here is the fixed recipe. The recipe digest is taken over
# key-sorted JSON, so where `ocr_languages` sits in the dictionary does not matter.
_DOCLING_OPTIONS: dict[str, Any] = {
    "do_ocr": True,
    "force_full_page_ocr": False,
    "do_table_structure": True,
    "do_picture_description": False,
    "do_picture_classification": False,
    "do_formula_enrichment": False,
    "do_code_enrichment": False,
    "do_chart_extraction": False,
    "enable_remote_services": False,
    "allow_external_plugins": False,
    "generate_page_images": False,
    "generate_picture_images": False,
    "generate_table_images": False,
    "device": DOCLING_DEVICE,
    "num_threads": DOCLING_NUM_THREADS,
    "layout_model_revision": HERON_REVISION,
    "table_mode": "accurate",
    "table_cell_matching": True,
    "tesseract_psm": TESSERACT_PSM,
}


def docling_options(languages: Sequence[str]) -> dict[str, Any]:
    """The Docling options recorded in the recipe, for these OCR languages."""
    return {**_DOCLING_OPTIONS, "ocr_languages": list(languages)}


@dataclass(frozen=True)
class DoclingResult:
    document: dict[str, Any]
    page_texts: tuple[str, ...]
    model_load_seconds: float
    conversion_seconds: float
    first_load: bool


_PROCESS_CONVERTER: tuple[int, tuple[str, ...], Any] | None = None
_PROCESS_LOCK = threading.Lock()


def _build_converter(languages: tuple[str, ...]) -> Any:
    installed = importlib.metadata.version("docling")
    if installed != DOCLING_VERSION:
        raise RuntimeError(f"docling {DOCLING_VERSION} is required; found {installed}")

    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        DOCLING_LAYOUT_HERON,
        HeadingHierarchyOptions,
        LayoutOptions,
        PdfPipelineOptions,
        TableFormerMode,
        TableStructureOptions,
        TesseractCliOcrOptions,
    )
    from docling.document_converter import DocumentConverter, PdfFormatOption

    options = PdfPipelineOptions()
    options.accelerator_options = AcceleratorOptions(
        device=DOCLING_DEVICE, num_threads=DOCLING_NUM_THREADS
    )
    options.layout_options = LayoutOptions(
        model_spec=DOCLING_LAYOUT_HERON.model_copy(update={"revision": HERON_REVISION}),
        keep_empty_clusters=False,
        skip_cell_assignment=False,
        create_orphan_clusters=True,
    )
    options.heading_hierarchy_options = HeadingHierarchyOptions(
        enabled=True,
        use_bookmarks=True,
        use_numbering=True,
        use_style=True,
        max_level=6,
    )
    options.table_structure_options = TableStructureOptions(
        mode=TableFormerMode.ACCURATE,
        do_cell_matching=True,
    )
    options.ocr_options = TesseractCliOcrOptions(
        lang=list(languages),
        force_full_page_ocr=False,
        psm=TESSERACT_PSM,
    )
    for name, value in docling_options(languages).items():
        if name in {
            "force_full_page_ocr",
            "device",
            "num_threads",
            "layout_model_revision",
            "table_mode",
            "table_cell_matching",
            "ocr_languages",
            "tesseract_psm",
        }:
            continue
        if hasattr(options, name):
            setattr(options, name, value)
    options.document_timeout = None
    return DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)}
    )


def process_converter(languages: Sequence[str]) -> tuple[Any, float, bool]:
    """Return one converter per worker process and time its first construction."""

    global _PROCESS_CONVERTER
    pid = os.getpid()
    wanted = tuple(languages)
    with _PROCESS_LOCK:
        cached = _PROCESS_CONVERTER
        if cached is not None and cached[0] == pid and cached[1] == wanted:
            return cached[2], 0.0, False
        started = time.perf_counter()
        converter = _build_converter(wanted)
        elapsed = time.perf_counter() - started
        _PROCESS_CONVERTER = (pid, wanted, converter)
        return converter, elapsed, True


def reset_process_converter() -> None:
    global _PROCESS_CONVERTER
    with _PROCESS_LOCK:
        _PROCESS_CONVERTER = None


def run_docling(pdf_path: Path, languages: Sequence[str]) -> DoclingResult:
    converter, load_seconds, first_load = process_converter(languages)
    started = time.perf_counter()
    result = converter.convert(str(pdf_path))
    conversion_seconds = time.perf_counter() - started
    document = result.document
    page_count = len(document.pages)
    page_lines: dict[int, list[str]] = {index: [] for index in range(page_count)}
    for item, _level in document.iterate_items():
        text = getattr(item, "text", None)
        if not text:
            continue
        for provenance in getattr(item, "prov", None) or ():
            page_lines.setdefault(provenance.page_no - 1, []).append(text)
    exported = copy.deepcopy(document.export_to_dict())
    return DoclingResult(
        document=exported,
        page_texts=tuple("\n".join(page_lines[index]) for index in range(page_count)),
        model_load_seconds=load_seconds,
        conversion_seconds=conversion_seconds,
        first_load=first_load,
    )
