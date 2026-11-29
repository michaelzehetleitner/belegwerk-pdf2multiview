"""Cheap per-page evidence and deterministic OCR routing."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import pymupdf

FULL_PAGE_COVERAGE = 0.8
MIN_FULL_PAGE_PIXELS = 40_000
MEANINGFUL_TEXT_CHARS = 100
REAL_FONT_TYPES = frozenset(
    {"Type1", "MMType1", "TrueType", "Type0", "CIDFontType0", "CIDFontType2"}
)
MIN_LETTER_SHARE = 0.10
MIN_TEXT_FORM_CHARS = 500
# An inset image beneath running heads can carry too little substantive text while
# still clearing the minimum character count. Route substantial images with little
# text to OCR, but leave blank pages with no image alone.
TEXT_STARVED_CHARS = 700
UNMAPPED_GLYPH_CHAR_FLAG = 128
CONTROLLED_OCR_KEYWORD = "belegwerk-controlled-ocr-v1"
# Sits next to the v1 marker and narrows it to specific 1-based pages of the
# assembled PDF, e.g. "belegwerk-controlled-pages=1-3,5,8-12". No internal
# whitespace, so it survives the coarse whitespace/semicolon split below as
# one piece; its own commas separate ranges, not keyword tokens.
CONTROLLED_PAGES_PREFIX = "belegwerk-controlled-pages="

_LETTER = "A-Za-zÄÖÜäöüßÀ-ÿ"
_LETTER_CHAR = re.compile(rf"[{_LETTER}]")
_LETTER_SPACING = re.compile(rf"\b(?:[{_LETTER}] ){{3,}}[{_LETTER}]\b")
_SUBSTITUTIONS = (
    re.compile(r"\btbe\b"),
    re.compile(r"\btlie\b"),
    re.compile(r"\brnay\b"),
    re.compile(r"\bIhe\b"),
    re.compile(r"\bol\s+[a-zäöü]"),
    re.compile(r"bshav"),
)
_SYMBOL_IN_WORD = re.compile(rf"[{_LETTER}][\^~|][{_LETTER}]")


@dataclass(frozen=True)
class PageAssessment:
    """All page-local evidence used by the routing decision."""

    page_index: int
    label: str
    native_text: str
    native_decision_tells: int
    structurally_ambiguous: bool
    scan_sandwich: bool
    image_only: bool
    broken_character_map: bool
    unmapped_glyphs: int
    char_count: int
    token_count: int
    letter_share: float
    text_density: float
    font_types: tuple[str, ...]
    full_page_image_count: int
    # A page carrying a substantial image and almost no text: its content is in
    # the image and the text layer holds only furniture. Defaulted so that a
    # PageAssessment built by hand in a test stays valid.
    text_starved_with_image: bool = False
    # An explicit document marker says that this OCR sandwich was produced and
    # checked by the operator. It suppresses only the generic scan-sandwich
    # challenge; independent corruption evidence still selects the page.
    controlled_ocr_sandwich: bool = False
    # Set on every page of a document whose belegwerk-controlled-pages=
    # token could not be parsed (bad syntax, a reversed range, page 0, or a
    # page beyond the document). Names the fault; the route can report it.
    # The document then fails closed: no page is treated as controlled.
    controlled_pages_error: str | None = None

    def as_receipt(self) -> dict[str, Any]:
        result = asdict(self)
        result.pop("native_text")
        return result


@dataclass(frozen=True)
class PageDecision:
    """Whether and how OCRmyPDF must challenge one physical page."""

    page_index: int
    ocr: bool
    mode: str | None
    reasons: tuple[str, ...]
    assessment: PageAssessment

    def as_receipt(self) -> dict[str, Any]:
        return {
            "page_index": self.page_index,
            "ocr": self.ocr,
            "mode": self.mode,
            "reasons": list(self.reasons),
            "text_layer": self.assessment.as_receipt(),
        }


def _unmapped_glyphs(raw: dict[str, Any]) -> int:
    count = 0
    for block in raw.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    if int(char.get("char_flags", 0)) & UNMAPPED_GLYPH_CHAR_FLAG:
                        count += 1
    return count


def _full_page_images(page: pymupdf.Page) -> int:
    area = float(page.rect.width * page.rect.height)
    if area <= 0:
        return 0
    count = 0
    for image in page.get_image_info(xrefs=True):
        bbox = image.get("bbox")
        if not bbox:
            continue
        placed = float((bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
        pixels = int(image.get("width", 0) or 0) * int(image.get("height", 0) or 0)
        if placed / area >= FULL_PAGE_COVERAGE and pixels >= MIN_FULL_PAGE_PIXELS:
            count += 1
    return count


def _decision_tells(text: str) -> int:
    substitutions = sum(len(pattern.findall(text)) for pattern in _SUBSTITUTIONS)
    symbol_runs = len(_SYMBOL_IN_WORD.findall(text)) if substitutions else 0
    spaced = 0
    for match in _LETTER_SPACING.finditer(text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        line = text[line_start : len(text) if line_end < 0 else line_end]
        letters = len(_LETTER_CHAR.findall(line))
        joined = match.group().replace(" ", "")
        vowel = any(char.casefold() in "aeiouyäöü" for char in joined)
        repeated = len(set(joined.casefold())) == 1
        if vowel and not repeated and (not letters or len(joined) / letters < 0.5):
            spaced += 1
    return substitutions + symbol_runs + spaced


_PAGE_NUM = re.compile(r"^[0-9]+$")
# Locates the pages token directly in the raw keywords string, independent of
# any split on the generic separators — the PDF keywords convention joins
# entries with bare commas, e.g. "belegwerk-controlled-ocr-v1,belegwerk-
# controlled-pages=1-3,5", and a bare-comma pages token does not survive a
# split on ',' intact. The value runs through the first character that is
# not a digit, comma or hyphen; a trailing comma that is really the list
# separator is stripped back off by the caller, not counted as part of it.
_PAGES_TOKEN_RE = re.compile(
    re.escape(CONTROLLED_PAGES_PREFIX) + r"([0-9,-]*)", re.IGNORECASE
)


def _tokenize_keywords(keywords: str) -> tuple[set[str], str | None, str | None]:
    """Split a PDF keywords string, keeping the pages token's ranges intact.

    A regex locates every `belegwerk-controlled-pages=` occurrence directly
    in the raw string, so a bare-comma keywords string (the PDF convention)
    is handled the same as one with generous whitespace. Each match is then
    cut out of the string before the remainder is split on ';' and
    whitespace, then ',', and folded to lower case, exactly as before, to
    recover the generic tokens (including the v1 marker).

    Returns (tokens, pages_value, error). `pages_value` is None when no
    pages token is present anywhere in the string, `""` when it is present
    with an empty value (names no page — not an error), or its raw value
    otherwise. `error` is set, with `pages_value` forced to None, when the
    prefix occurs more than once with different values — a malformed
    document that must fail closed.
    """
    matches = list(_PAGES_TOKEN_RE.finditer(keywords))
    pages_value: str | None = None
    error: str | None = None
    if matches:
        values = {match.group(1).rstrip(",") for match in matches}
        if len(values) > 1:
            error = "conflicting belegwerk-controlled-pages tokens: " + ", ".join(
                repr(value) for value in sorted(values)
            )
        else:
            pages_value = next(iter(values))
        keywords = _PAGES_TOKEN_RE.sub("", keywords)
    tokens: set[str] = set()
    for piece in re.split(r"[\s;]+", keywords):
        if not piece:
            continue
        for sub in piece.split(","):
            sub = sub.strip()
            if sub:
                tokens.add(sub.casefold())
    return tokens, pages_value, error


def _parse_controlled_pages(
    value: str, page_count: int
) -> tuple[frozenset[int] | None, str | None]:
    """Parse comma-separated 1-based pages/ranges, e.g. "1-3,5,8-12".

    Returns (pages, None) on success, with `pages` the 1-based page numbers
    named. Returns (None, error) for any malformed entry: non-digits, a
    reversed range, page 0, or a page beyond `page_count` — the caller must
    fail closed on an error, not fall back to controlling every page.
    """
    pages: set[int] = set()
    for part in value.split(","):
        if "-" in part:
            start_text, _, end_text = part.partition("-")
            if not (_PAGE_NUM.match(start_text) and _PAGE_NUM.match(end_text)):
                return None, f"malformed controlled-pages range {part!r}"
            start, end = int(start_text), int(end_text)
            if start < 1:
                return None, f"controlled-pages range {part!r} starts below page 1"
            if end < start:
                return None, f"controlled-pages range {part!r} is reversed"
            if end > page_count:
                return None, (
                    f"controlled-pages range {part!r} exceeds the document's "
                    f"{page_count} pages"
                )
            pages.update(range(start, end + 1))
        else:
            if not _PAGE_NUM.match(part):
                return None, f"malformed controlled-pages entry {part!r}"
            page = int(part)
            if page < 1:
                return None, f"controlled-pages entry {part!r} is below page 1"
            if page > page_count:
                return None, (
                    f"controlled-pages entry {part!r} exceeds the document's "
                    f"{page_count} pages"
                )
            pages.add(page)
    return frozenset(pages), None


def _controlled_ocr_state(
    document: pymupdf.Document,
) -> tuple[bool, frozenset[int] | None, str | None]:
    """Resolve the operator-controlled marker and its optional page scope.

    `pages` is None when every scan-sandwich page is controlled (the v1
    token is absent, or present with no scope token — unchanged behaviour).
    Otherwise `pages` is the 1-based page numbers the scope token names,
    checked against every scan-sandwich page. An empty scope value (the
    token is present but names no page) is not an error: `pages` is the
    empty set and `error` is None — the book simply has no trusted page. A
    malformed scope token, or the token repeated with conflicting values,
    fails closed the same way but with `error` naming the fault, to be
    recorded on every page's receipt.
    """
    keywords = str(document.metadata.get("keywords", ""))
    tokens, pages_value, pages_error = _tokenize_keywords(keywords)
    controlled = CONTROLLED_OCR_KEYWORD in tokens
    if not controlled:
        return controlled, None, None
    if pages_error is not None:
        return controlled, frozenset(), pages_error
    if pages_value is None:
        return controlled, None, None
    if pages_value == "":
        return controlled, frozenset(), None
    pages, error = _parse_controlled_pages(pages_value, document.page_count)
    return controlled, (pages if pages is not None else frozenset()), error


def assess_pdf(pdf_path: Path) -> tuple[PageAssessment, ...]:
    """Assess a PDF without OCR, model loading, or external commands."""

    document = pymupdf.open(pdf_path)
    pages: list[PageAssessment] = []
    try:
        controlled_ocr, controlled_pages, controlled_pages_error = (
            _controlled_ocr_state(document)
        )
        for page in document:
            text = page.get_text("text")
            dense = re.sub(r"\s+", "", text)
            char_count = len(dense)
            letters = len(_LETTER_CHAR.findall(dense))
            letter_share = letters / char_count if char_count else 0.0
            full_images = _full_page_images(page)
            largest_image = max(
                (image[2] * image[3] for image in page.get_images(full=True)), default=0
            )
            fonts = tuple(sorted({str(font[2]) for font in page.get_fonts(full=True)}))
            has_text = char_count >= MEANINGFUL_TEXT_CHARS
            real_font = any(font in REAL_FONT_TYPES for font in fonts)
            if full_images and has_text:
                label = "scan_sandwich"
            elif full_images:
                label = "image_only"
            elif has_text and real_font:
                label = "born_digital"
            elif has_text:
                label = "mixed"
            else:
                label = "empty"
            raw = page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_RAWDICT)
            unmapped = _unmapped_glyphs(raw)
            broken = (
                char_count >= MIN_TEXT_FORM_CHARS and letter_share < MIN_LETTER_SHARE
            ) or unmapped >= 7
            page_area = float(page.rect.width * page.rect.height) or 1.0
            pages.append(
                PageAssessment(
                    page_index=page.number,
                    label=label,
                    native_text=text,
                    native_decision_tells=_decision_tells(text),
                    structurally_ambiguous=label in {"mixed", "empty"},
                    scan_sandwich=label == "scan_sandwich",
                    image_only=label == "image_only",
                    text_starved_with_image=(
                        largest_image >= MIN_FULL_PAGE_PIXELS
                        and char_count < TEXT_STARVED_CHARS
                    ),
                    broken_character_map=broken,
                    unmapped_glyphs=unmapped,
                    char_count=char_count,
                    token_count=len(text.split()),
                    letter_share=round(letter_share, 4),
                    text_density=round(char_count / page_area, 6),
                    font_types=fonts,
                    full_page_image_count=full_images,
                    controlled_ocr_sandwich=(
                        controlled_ocr
                        and label == "scan_sandwich"
                        and (
                            controlled_pages is None
                            or (page.number + 1) in controlled_pages
                        )
                    ),
                    controlled_pages_error=controlled_pages_error,
                )
            )
    finally:
        document.close()
    return tuple(pages)


def decide_pages(assessments: tuple[PageAssessment, ...]) -> tuple[PageDecision, ...]:
    """Apply the ruled liberal page gate, including immediate neighbours."""

    if tuple(page.page_index for page in assessments) != tuple(range(len(assessments))):
        raise ValueError("page assessments must be contiguous and ordered")
    selected: set[int] = set()
    for page in assessments:
        if page.native_decision_tells >= 1 or page.structurally_ambiguous:
            selected.add(page.page_index)
            selected.update(
                index
                for index in (page.page_index - 1, page.page_index + 1)
                if 0 <= index < len(assessments)
            )
        if (
            (page.scan_sandwich and not page.controlled_ocr_sandwich)
            or page.image_only
            or page.broken_character_map
            or page.text_starved_with_image
        ):
            selected.add(page.page_index)

    decisions: list[PageDecision] = []
    for page in assessments:
        reasons: list[str] = []
        if page.native_decision_tells:
            reasons.append("native_decision_tells")
        if page.structurally_ambiguous:
            reasons.append("structurally_ambiguous")
        if page.scan_sandwich and not page.controlled_ocr_sandwich:
            reasons.append("scan_sandwich")
        if page.image_only:
            reasons.append("image_only")
        if page.text_starved_with_image:
            reasons.append("text_starved_with_image")
        if page.broken_character_map:
            reasons.append("broken_character_map")
        if page.page_index in selected and not reasons:
            reasons.append("neighbour_of_challenged_page")
        mode = None
        if page.page_index in selected:
            mode = (
                "force"
                if page.image_only
                or page.broken_character_map
                or page.text_starved_with_image
                else "redo"
            )
        decisions.append(
            PageDecision(
                page.page_index, page.page_index in selected, mode, tuple(reasons), page
            )
        )
    return tuple(decisions)


def assess_and_decide(pdf_path: Path) -> tuple[PageDecision, ...]:
    return decide_pages(assess_pdf(pdf_path))
