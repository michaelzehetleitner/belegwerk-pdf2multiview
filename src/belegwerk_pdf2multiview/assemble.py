"""Measured reading-order assembly into Contract A text and structure rows."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .words import EncodedToken, PageFrames, Rect, Word

_FURNITURE_LAYER = "furniture"
_HEADING_LABELS = frozenset({"section_header", "title"})
_PROSE_FRAGMENT_CHARACTERS = 60
_PROSE_SENTENCE_CHARACTERS = 90
_PROSE_CLOSING_CHARACTERS = 70
_ABBREVIATION = re.compile(
    r"\b(?:Dipl|Prof|Dr|vgl|bzw|etc|z\.\s?B|e\.\s?g|i\.\s?e|St|Nr|Bd|Hrsg|ed|eds"
    r"|Vol|No|pp|Inc|Ltd|U\.\s?S|Mr|Mrs|Ms)\.",
    re.IGNORECASE,
)
_INTERIOR_SENTENCE = re.compile(r"[a-zäöüß][.!]\s+[A-ZÄÖÜ»„]")
_CLOSES_A_SENTENCE = re.compile(r"[a-zäöüß]\.$")
_WORD_PART = re.compile(r"[^\W\d_]+", re.UNICODE)
_HYPHENATED = re.compile(r"(?<!\w)([^\W\d_]+)-([^\W\d_]+)(?!\w)", re.UNICODE)


@dataclass(frozen=True)
class ProjectedWord:
    source: Word
    text: str
    offset: int

    @property
    def end(self) -> int:
        return self.offset + len(self.text)


@dataclass(frozen=True)
class StructureRow:
    record_id: str
    kind: str
    text_start: int | None = None
    text_end: int | None = None
    parent_id: str | None = None
    role: str | None = None
    source: str | None = None
    payload: bytes = b""
    page_index: int | None = None
    source_rotate: int | None = None
    source_media_box: Rect | None = None
    source_crop_box: Rect | None = None
    parsed_rotate: int | None = None
    parsed_media_box: Rect | None = None
    parsed_crop_box: Rect | None = None


@dataclass(frozen=True)
class AssemblyResult:
    text: str
    tokens: tuple[EncodedToken, ...]
    structure: tuple[StructureRow, ...]
    dehyphenated_line_breaks: int
    line_break_hyphens_retained: int
    furniture_tokens_excluded: int


def _json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _normalise(value: Any, default: str) -> str:
    return str(value or default).casefold().replace("-", "_").rsplit(".", 1)[-1]


def _items(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for collection in ("texts", "tables", "pictures", "groups"):
        rows = document.get(collection) or []
        if not isinstance(rows, list):
            raise ValueError(f"Docling {collection} must be a list")
        for ordinal, item in enumerate(rows):
            if not isinstance(item, dict):
                raise ValueError(f"Docling {collection} entries must be objects")
            ref = str(item.get("self_ref") or f"#/{collection}/{ordinal}")
            result[ref] = item
    return result


def _tree_order(root: Any, items: Mapping[str, Mapping[str, Any]]) -> tuple[str, ...]:
    ordered: list[str] = []
    found: set[str] = set()

    def visit(node: Any) -> None:
        if not isinstance(node, Mapping):
            return
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref in found:
                return
            found.add(ref)
            ordered.append(ref)
            item = items.get(ref)
            if item is not None:
                for child in item.get("children") or []:
                    visit(child)
            return
        for child in node.get("children") or []:
            visit(child)

    visit(root)
    return tuple(ordered)


def _page_heights(document: Mapping[str, Any]) -> dict[int, float]:
    pages = document.get("pages") or {}
    if not isinstance(pages, Mapping):
        raise ValueError("Docling pages must be an object")
    result: dict[int, float] = {}
    for raw_number, page in pages.items():
        if not isinstance(page, Mapping):
            continue
        size = page.get("size") or {}
        if isinstance(size, Mapping) and size.get("height") is not None:
            result[int(raw_number) - 1] = float(size["height"])
    return result


def _bbox(
    provenance: Mapping[str, Any], heights: Mapping[int, float]
) -> tuple[int, Rect]:
    page_index = int(provenance["page_no"]) - 1
    raw = provenance.get("bbox")
    if not isinstance(raw, Mapping):
        raise ValueError("Docling provenance bbox must be an object")
    left, top, right, bottom = (float(raw[name]) for name in ("l", "t", "r", "b"))
    if str(raw.get("coord_origin") or "TOPLEFT").upper() == "BOTTOMLEFT":
        height = heights[page_index]
        top, bottom = height - top, height - bottom
    return page_index, (
        min(left, right),
        min(top, bottom),
        max(left, right),
        max(top, bottom),
    )


def _regions(
    item: Mapping[str, Any], heights: Mapping[int, float]
) -> list[tuple[int, Rect]]:
    provenance = item.get("prov") or []
    if not isinstance(provenance, list):
        raise ValueError("Docling item prov must be a list")
    return [_bbox(row, heights) for row in provenance if isinstance(row, Mapping)]


def _inside(word: Word, page_index: int, rect: Rect) -> bool:
    centre_x = (word.bbox[0] + word.bbox[2]) / 2
    centre_y = (word.bbox[1] + word.bbox[3]) / 2
    return (
        word.page_index == page_index
        and rect[0] <= centre_x <= rect[2]
        and rect[1] <= centre_y <= rect[3]
    )


def _furniture_indexes(document: Mapping[str, Any], words: Sequence[Word]) -> set[int]:
    items = _items(document)
    furniture_refs = set(_tree_order(document.get("furniture"), items))
    heights = _page_heights(document)
    excluded: set[int] = set()
    for ref, item in items.items():
        layer = _normalise(item.get("content_layer"), "body")
        if ref not in furniture_refs and layer != _FURNITURE_LAYER:
            continue
        regions = _regions(item, heights)
        matches = {
            index
            for index, word in enumerate(words)
            if any(_inside(word, page, rect) for page, rect in regions)
        }
        if matches:
            excluded.update(matches)
            continue
        item_words = str(item.get("text") or item.get("orig") or "").split()
        if not item_words:
            continue
        pages = {page for page, _rect in regions}
        candidates: list[tuple[int, ...]] = []
        for start in range(len(words) - len(item_words) + 1):
            window = words[start : start + len(item_words)]
            if [word.text for word in window] != item_words:
                continue
            if len({word.page_index for word in window}) != 1:
                continue
            if pages and window[0].page_index not in pages:
                continue
            candidates.append(tuple(range(start, start + len(item_words))))
        if len(candidates) == 1:
            excluded.update(candidates[0])
    return excluded


def _reading_units(
    document: Mapping[str, Any], words: Sequence[Word], excluded: set[int]
) -> tuple[tuple[int, ...], ...]:
    items = _items(document)
    heights = _page_heights(document)
    kept = [index for index in range(len(words)) if index not in excluded]
    claimed: set[int] = set()
    item_units: list[tuple[int, ...]] = []
    for ref in _tree_order(document.get("body"), items):
        if ref.startswith("#/groups/"):
            continue
        item = items.get(ref)
        if item is None:
            continue
        regions = _regions(item, heights)
        unit = tuple(
            index
            for index in kept
            if index not in claimed
            and any(_inside(words[index], page, rect) for page, rect in regions)
        )
        if unit:
            claimed.update(unit)
            item_units.append(unit)

    residual: list[tuple[int, ...]] = []
    current: list[int] = []
    for index in kept:
        if index in claimed:
            if current:
                residual.append(tuple(current))
                current = []
            continue
        if current and (
            index != current[-1] + 1
            or words[index].page_index != words[current[-1]].page_index
        ):
            residual.append(tuple(current))
            current = []
        current.append(index)
    if current:
        residual.append(tuple(current))
    if not item_units:
        return tuple(residual)

    slots: list[list[tuple[int, ...]]] = [[] for _ in range(len(item_units) + 1)]
    for run in residual:
        preceding = [
            (max(unit), unit_index)
            for unit_index, unit in enumerate(item_units)
            if max(unit) < run[0]
        ]
        if preceding:
            _last, unit_index = max(preceding)
            slots[unit_index + 1].append(run)
            continue
        following = [
            (min(unit), unit_index)
            for unit_index, unit in enumerate(item_units)
            if min(unit) > run[-1]
        ]
        if following:
            _first, unit_index = min(following)
            slots[unit_index].append(run)
        else:
            slots[-1].append(run)

    ordered: list[tuple[int, ...]] = []
    for unit_index, unit in enumerate(item_units):
        ordered.extend(sorted(slots[unit_index], key=lambda row: row[0]))
        ordered.append(unit)
    ordered.extend(sorted(slots[-1], key=lambda row: row[0]))
    return tuple(ordered)


def _attested_pairs(words: Sequence[Word]) -> frozenset[tuple[str, str]]:
    return frozenset(
        (match.group(1).casefold(), match.group(2).casefold())
        for word in words
        for match in _HYPHENATED.finditer(word.text)
    )


def _line_break_pair(left: str, right: str) -> tuple[str, str] | None:
    if not left.endswith("-"):
        return None
    left_words = _WORD_PART.findall(left[:-1])
    right_words = _WORD_PART.findall(right)
    if not left_words or not right_words or not right[0].isalpha():
        return None
    return left_words[-1].casefold(), right_words[0].casefold()


def _assemble_text(
    document: Mapping[str, Any], words: Sequence[Word], excluded: set[int]
) -> tuple[str, tuple[EncodedToken, ...], tuple[ProjectedWord, ...], int, int]:
    units = _reading_units(document, words, excluded)
    if not units:
        return "", (), (), 0, 0
    attestations = _attested_pairs(words)
    parts: list[str] = []
    packed: list[EncodedToken] = []
    projected: list[ProjectedWord] = []
    offset = 0
    dropped = 0
    retained = 0
    for unit_index, indexes in enumerate(units):
        if unit_index:
            parts.append("\n\n")
            offset += 2
        emitted = [words[index].text for index in indexes]
        separators = [""]
        for position in range(1, len(indexes)):
            left = words[indexes[position - 1]]
            right = words[indexes[position]]
            separator = " "
            if left.page_index != right.page_index or left.line != right.line:
                pair = _line_break_pair(emitted[position - 1], right.text)
                if pair is not None:
                    if pair in attestations:
                        retained += 1
                    else:
                        emitted[position - 1] = emitted[position - 1][:-1]
                        dropped += 1
                    separator = ""
            separators.append(separator)
        for source_index, token_text, separator in zip(
            indexes, emitted, separators, strict=True
        ):
            parts.append(separator)
            offset += len(separator)
            word = words[source_index]
            projected.append(ProjectedWord(word, token_text, offset))
            packed.append(
                EncodedToken(word.page_index, word.bbox, offset, len(token_text))
            )
            parts.append(token_text)
            offset += len(token_text)
    return "".join(parts), tuple(packed), tuple(projected), dropped, retained


def _range_for(
    regions: Sequence[tuple[int, Rect]], projected: Sequence[ProjectedWord]
) -> tuple[int, int] | None:
    matched = [
        token
        for token in projected
        if any(_inside(token.source, page, rect) for page, rect in regions)
    ]
    if not matched:
        return None
    return min(token.offset for token in matched), max(token.end for token in matched)


def _table_serialisation(
    table: Mapping[str, Any], ordinal: int
) -> tuple[str, list[dict[str, Any]]]:
    data = table.get("data") or {}
    cells = data.get("table_cells") or data.get("grid") or []
    statements: list[dict[str, Any]] = []
    lines: list[str] = []
    caption = ""
    for relation in table.get("captions") or []:
        if isinstance(relation, Mapping) and relation.get("text"):
            caption = str(relation["text"])
    if isinstance(cells, list):
        for cell in cells:
            if not isinstance(cell, Mapping):
                continue
            text = str(cell.get("text") or "").strip()
            if not text:
                continue
            row = int(cell.get("start_row_offset_idx", cell.get("row", 0)))
            column = int(cell.get("start_col_offset_idx", cell.get("col", 0)))
            statement = f"Table {ordinal}. Row {row + 1}, column {column + 1}: {text}"
            lines.append(statement)
            statements.append({"row": row, "column": column, "text": statement})
    if not lines:
        fallback = str(table.get("text") or "").strip()
        if fallback:
            lines.append(f"Table {ordinal}. {fallback}")
    if caption:
        lines.insert(0, f"Table {ordinal}. Caption: {caption}")
    return "\n".join(lines), statements


def _reads_as_prose(text: str) -> bool:
    """True when a line Docling labelled a heading is really a sentence.

    A prose row promoted to level 1 can incorrectly root later heading paths. Only
    the specialised heading row is withheld; the model's role row and original text
    remain. Keep ambiguous short labels, questions and colon endings so genuine
    headings survive. The trade-off deliberately favours precision over recall."""

    line = " ".join(text.split())
    if not line:
        return False
    # A fragment that begins mid-sentence — long enough that a lowercase short label
    # ("historische Bildung", "setting", "authority, loyalty") is not swept up.
    if line[0].islower() and len(line) > _PROSE_FRAGMENT_CHARACTERS:
        return True
    probe = _ABBREVIATION.sub("", line)
    # Two sentences inside one heading. The stop must close a word, so a numbering
    # prefix ("3.3.2.", "§ 5.") and a year ("1996.") are not boundaries, and the line
    # must be long enough that a title with an interior question mark survives.
    if len(probe) > _PROSE_SENTENCE_CHARACTERS and _INTERIOR_SENTENCE.search(probe):
        return True
    # Closes a sentence, and is far too long to be a heading ending in an abbreviation.
    return bool(
        len(probe) > _PROSE_CLOSING_CHARACTERS and _CLOSES_A_SENTENCE.search(probe)
    )


def _structure(
    document: Mapping[str, Any],
    projected: Sequence[ProjectedWord],
    page_texts: Sequence[str],
    frames: Sequence[PageFrames],
) -> list[StructureRow]:
    records: list[StructureRow] = []
    items = _items(document)
    heights = _page_heights(document)
    furniture_refs = set(_tree_order(document.get("furniture"), items))
    for ref, item in items.items():
        if ref.startswith(("#/tables/", "#/pictures/", "#/groups/")):
            continue
        layer = (
            _FURNITURE_LAYER
            if ref in furniture_refs
            else _normalise(item.get("content_layer"), "body")
        )
        label = _normalise(item.get("label"), "text")
        text_range = (
            None
            if layer == _FURNITURE_LAYER
            else _range_for(_regions(item, heights), projected)
        )
        start, end = text_range or (None, None)
        kind = "furniture_role" if layer == _FURNITURE_LAYER else "role"
        records.append(
            StructureRow(
                record_id=f"docling:{kind}:{ref}",
                kind=kind,
                text_start=start,
                text_end=end,
                role=label,
                source="docling",
                payload=_json(
                    {"content_layer": layer, "item": item, "source_ref": ref}
                ),
            )
        )
        specialised = (
            "heading"
            if label in _HEADING_LABELS
            else "caption"
            if label == "caption"
            else None
        )
        if specialised == "heading" and _reads_as_prose(
            str(item.get("text") or item.get("orig") or "")
        ):
            specialised = None
        if specialised and layer != _FURNITURE_LAYER:
            records.append(
                StructureRow(
                    record_id=f"docling:{specialised}:{ref}",
                    kind=specialised,
                    text_start=start,
                    text_end=end,
                    role=label,
                    source="docling",
                    payload=_json(
                        {
                            "caption": str(item.get("text") or item.get("orig") or "")
                            if specialised == "caption"
                            else None,
                            "item": item,
                            "level": int(item.get("level") or 1)
                            if specialised == "heading"
                            else None,
                            "source_ref": ref,
                        }
                    ),
                )
            )

    for ordinal, table in enumerate(document.get("tables") or [], start=1):
        if not isinstance(table, Mapping):
            continue
        regions = _regions(table, heights)
        text_range = _range_for(regions, projected)
        start, end = text_range or (None, None)
        serialisation, statements = _table_serialisation(table, ordinal)
        first_region = regions[0] if regions else (None, None)
        records.append(
            StructureRow(
                record_id=f"docling:table_serialisation:{ordinal}",
                kind="table_serialisation",
                text_start=start,
                text_end=end,
                role="table",
                source="docling",
                payload=_json(
                    {
                        "caption": None,
                        "label": "table",
                        "page_index": first_region[0],
                        "serialisation": serialisation,
                        "statements": statements,
                        "table_bbox": first_region[1],
                    }
                ),
            )
        )

    for ordinal, picture in enumerate(document.get("pictures") or [], start=1):
        if not isinstance(picture, Mapping):
            continue
        ref = str(picture.get("self_ref") or f"#/pictures/{ordinal - 1}")
        text_range = _range_for(_regions(picture, heights), projected)
        start, end = text_range or (None, None)
        records.append(
            StructureRow(
                record_id=f"docling:figure:{ref}",
                kind="figure",
                text_start=start,
                text_end=end,
                role="picture",
                source="docling",
                payload=_json({"item": picture, "source_ref": ref}),
            )
        )

    for page_index, text in enumerate(page_texts):
        records.append(
            StructureRow(
                record_id=f"docling:page_text:{page_index}",
                kind="page_text",
                source="docling",
                payload=text.encode("utf-8"),
                page_index=page_index,
            )
        )
    for frame in frames:
        records.append(
            StructureRow(
                record_id=f"page-frame:{frame.page_index:06d}",
                kind="page_frame",
                source="pdf-page-dictionaries",
                payload=_json(
                    {
                        "page_index": frame.page_index,
                        "rule": "resolve inherited Rotate, MediaBox and CropBox",
                        "schema": "pdf-page-frame-provenance-v1",
                    }
                ),
                page_index=frame.page_index,
                source_rotate=frame.source.rotate,
                source_media_box=frame.source.media_box,
                source_crop_box=frame.source.crop_box,
                parsed_rotate=frame.parsed.rotate,
                parsed_media_box=frame.parsed.media_box,
                parsed_crop_box=frame.parsed.crop_box,
            )
        )
    return records


def assemble(
    document: Mapping[str, Any],
    words: tuple[Word, ...],
    page_texts: tuple[str, ...],
    frames: tuple[PageFrames, ...],
) -> AssemblyResult:
    excluded = _furniture_indexes(document, words)
    text, tokens, projected, dropped, retained = _assemble_text(
        document, words, excluded
    )
    return AssemblyResult(
        text=text,
        tokens=tokens,
        structure=tuple(_structure(document, projected, page_texts, frames)),
        dehyphenated_line_breaks=dropped,
        line_break_hyphens_retained=retained,
        furniture_tokens_excluded=len(excluded),
    )
