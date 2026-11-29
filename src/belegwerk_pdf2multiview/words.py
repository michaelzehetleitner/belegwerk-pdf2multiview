"""PyMuPDF word extraction, token encoding, and PDF page frames."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from pathlib import Path

import pymupdf

TOKEN_ENCODING = "bwt1-le-f64-u32"
TOKEN_HEADER = struct.Struct("<4sI")
TOKEN_RECORD = struct.Struct("<I4dII")
RECT_RECORD = struct.Struct("<4d")
TOKEN_MAGIC = b"BWT1"
_PDF_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)")

Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class Word:
    page_index: int
    sequence: int
    text: str
    bbox: Rect
    block: int
    line: int


@dataclass(frozen=True)
class EncodedToken:
    page_index: int
    bbox: Rect
    text_offset: int
    text_length: int


@dataclass(frozen=True)
class Frame:
    rotate: int | None
    media_box: Rect | None
    crop_box: Rect | None


@dataclass(frozen=True)
class PageFrames:
    page_index: int
    source: Frame
    parsed: Frame


def extract_words(pdf_path: Path) -> tuple[Word, ...]:
    document = pymupdf.open(pdf_path)
    words: list[Word] = []
    try:
        for page in document:
            for sequence, raw in enumerate(page.get_text("words")):
                if len(raw) < 8 or not str(raw[4]):
                    continue
                x0, y0, x1, y1 = (float(value) for value in raw[:4])
                words.append(
                    Word(
                        page.number,
                        sequence,
                        str(raw[4]),
                        (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)),
                        int(raw[5]),
                        int(raw[6]),
                    )
                )
    finally:
        document.close()
    return tuple(words)


def pack_tokens(tokens: tuple[EncodedToken, ...]) -> bytes:
    payload = bytearray(TOKEN_HEADER.pack(TOKEN_MAGIC, len(tokens)))
    for token in tokens:
        payload.extend(
            TOKEN_RECORD.pack(
                token.page_index,
                *token.bbox,
                token.text_offset,
                token.text_length,
            )
        )
    return bytes(payload)


def unpack_tokens(payload: bytes) -> tuple[EncodedToken, ...]:
    if len(payload) < TOKEN_HEADER.size:
        raise ValueError("packed tokens are truncated")
    magic, count = TOKEN_HEADER.unpack_from(payload)
    if magic != TOKEN_MAGIC:
        raise ValueError("unknown packed token encoding")
    expected = TOKEN_HEADER.size + count * TOKEN_RECORD.size
    if len(payload) != expected:
        raise ValueError("packed token byte length does not match its count")
    return tuple(
        EncodedToken(values[0], values[1:5], values[5], values[6])
        for values in (
            TOKEN_RECORD.unpack_from(
                payload, TOKEN_HEADER.size + index * TOKEN_RECORD.size
            )
            for index in range(count)
        )
    )


def pack_rect(rect: Rect | None) -> bytes | None:
    return None if rect is None else RECT_RECORD.pack(*rect)


def _resolve_key(
    document: pymupdf.Document, page_xref: int, key: str
) -> tuple[str, str]:
    xref = page_xref
    visited: set[int] = set()
    while xref and xref not in visited:
        visited.add(xref)
        kind, value = document.xref_get_key(xref, key)
        if kind != "null":
            return kind, value
        parent_kind, parent_value = document.xref_get_key(xref, "Parent")
        if parent_kind != "xref":
            break
        match = re.match(r"\s*(\d+)", parent_value)
        if match is None:
            break
        xref = int(match.group(1))
    return "null", "null"


def _indirect_value(document: pymupdf.Document, kind: str, value: str) -> str:
    if kind != "xref":
        return value
    match = re.match(r"\s*(\d+)", value)
    if match is None:
        raise ValueError(f"invalid indirect PDF value: {value!r}")
    return document.xref_object(int(match.group(1)), compressed=True)


def _box(document: pymupdf.Document, page_xref: int, key: str) -> Rect | None:
    kind, value = _resolve_key(document, page_xref, key)
    if kind == "null":
        return None
    numbers = [
        float(match.group())
        for match in _PDF_NUMBER.finditer(_indirect_value(document, kind, value))
    ]
    if len(numbers) != 4:
        raise ValueError(f"PDF /{key} must resolve to four numbers")
    x0, y0, x1, y1 = numbers
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _rotate(document: pymupdf.Document, page_xref: int) -> int | None:
    kind, value = _resolve_key(document, page_xref, "Rotate")
    if kind == "null":
        return None
    match = _PDF_NUMBER.search(_indirect_value(document, kind, value))
    if match is None or float(match.group()) != int(float(match.group())):
        raise ValueError("PDF /Rotate must resolve to an integer")
    return int(float(match.group()))


def _frames(pdf_path: Path) -> tuple[Frame, ...]:
    document = pymupdf.open(pdf_path)
    try:
        return tuple(
            Frame(
                rotate=_rotate(document, page.xref),
                media_box=_box(document, page.xref, "MediaBox"),
                crop_box=_box(document, page.xref, "CropBox"),
            )
            for page in document
        )
    finally:
        document.close()


def page_frames(source_pdf: Path, parsed_pdf: Path) -> tuple[PageFrames, ...]:
    source = _frames(source_pdf)
    parsed = _frames(parsed_pdf)
    if len(source) != len(parsed):
        raise ValueError("source and parsed PDFs have different page counts")
    return tuple(
        PageFrames(index, source_frame, parsed_frame)
        for index, (source_frame, parsed_frame) in enumerate(
            zip(source, parsed, strict=True)
        )
    )
