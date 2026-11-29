"""Additive GROBID TEI projection into an existing Contract A paper."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
from bisect import bisect_left
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .validate import validate_paper_dir
from .writer import canonical_json

XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
_IDENTIFIER_KEYS = frozenset({"doi", "pmid", "arxiv", "issn", "unknown"})


@dataclass(frozen=True)
class _AnchorMatch:
    text_start: int
    text_end: int
    next_position: int


@dataclass(frozen=True)
class _AnchorText:
    normalised: str
    positions: tuple[int, ...]

    def find(
        self, value: str, *, start: int = 0, fallback: bool = True
    ) -> _AnchorMatch | None:
        needle = " ".join(value.split())
        if not needle:
            return None
        position = self.normalised.find(needle, start)
        if position < 0 and fallback:
            position = self.normalised.find(needle)
        if position < 0:
            return None
        end = position + len(needle)
        return _AnchorMatch(
            text_start=self.positions[position],
            text_end=self.positions[end - 1] + 1,
            next_position=end,
        )


def _anchor_text(text: str) -> _AnchorText:
    characters: list[str] = []
    positions: list[int] = []
    whitespace = False
    whitespace_at = 0
    for index, character in enumerate(text):
        if character.isspace():
            if characters and not whitespace:
                whitespace = True
                whitespace_at = index
            continue
        if whitespace:
            characters.append(" ")
            positions.append(whitespace_at)
            whitespace = False
        characters.append(character)
        positions.append(index)
    return _AnchorText("".join(characters), tuple(positions))


def _text_unit_match(
    anchor: _AnchorText, text: str, match: _AnchorMatch
) -> _AnchorMatch:
    start_separator = text.rfind("\n\n", 0, match.text_start)
    start = start_separator + 2 if start_separator >= 0 else 0
    end_separator = text.find("\n\n", match.text_end)
    end = end_separator if end_separator >= 0 else len(text)
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return _AnchorMatch(start, end, bisect_left(anchor.positions, end))


def _bibliography_match(
    anchor: _AnchorText,
    text: str,
    fields: dict[str, Any],
    *,
    start: int,
) -> _AnchorMatch | None:
    candidates = [fields["raw_text"], *fields["titles"][:1]]
    for candidate in candidates:
        if found := anchor.find(candidate, start=start, fallback=False):
            return _text_unit_match(anchor, text, found)
    return None


def _citation_match(
    anchor: _AnchorText, text: str, value: str, *, start: int
) -> _AnchorMatch | None:
    if found := anchor.find(value, start=start, fallback=False):
        return found
    has_continuation_tell = bool(re.search(r",\s*,|\(\s*,|;;|\)\)", value))
    years = re.findall(r"\b(?:18|19|20)\d{2}\b", value)
    if not has_continuation_tell or not years:
        return None
    found = anchor.find(years[-1], start=start, fallback=False)
    if found is None:
        return None
    end = found.text_end
    while end < len(text) and text[end] in ",.;:)]":
        end += 1
    return _AnchorMatch(
        found.text_start,
        end,
        bisect_left(anchor.positions, end),
    )


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _text(element: ET.Element) -> str:
    return " ".join(" ".join(element.itertext()).split())


def _attributes(element: ET.Element) -> dict[str, str]:
    return {key.rsplit("}", 1)[-1]: value for key, value in element.attrib.items()}


def _descendants(element: ET.Element, name: str) -> list[ET.Element]:
    return [candidate for candidate in element.iter() if _tag(candidate) == name]


def _reference_fields(element: ET.Element) -> dict[str, Any]:
    authors: list[str] = []
    for author in _descendants(element, "author"):
        names = [
            _text(child)
            for child in author.iter()
            if _tag(child) in {"forename", "surname"} and _text(child)
        ]
        value = " ".join(names) or _text(author)
        if value:
            authors.append(value)
    dates = [
        candidate.get("when") or _text(candidate)
        for candidate in _descendants(element, "date")
        if candidate.get("when") or _text(candidate)
    ]
    titles = [
        value
        for candidate in _descendants(element, "title")
        if (value := _text(candidate))
    ]
    identifiers: dict[str, list[str]] = {}
    for identifier in _descendants(element, "idno"):
        value = _text(identifier)
        if not value:
            continue
        kind = (identifier.get("type") or "unknown").casefold()
        target = kind if kind in _IDENTIFIER_KEYS else "unknown"
        identifiers.setdefault(target, []).append(value)
    raw_candidates = [
        _text(note)
        for note in _descendants(element, "note")
        if (note.get("type") or "").casefold() == "raw_reference" and _text(note)
    ]
    return {
        "authors": authors,
        "dates": dates,
        "titles": titles,
        "identifiers": identifiers,
        "raw_text": raw_candidates[0] if raw_candidates else _text(element),
    }


def _parent_map(root: ET.Element) -> dict[ET.Element, ET.Element]:
    return {child: parent for parent in root.iter() for child in parent}


def _ancestor(
    element: ET.Element,
    parents: dict[ET.Element, ET.Element],
    name: str,
) -> ET.Element | None:
    parent = parents.get(element)
    while parent is not None:
        if _tag(parent) == name:
            return parent
        parent = parents.get(parent)
    return None


def _div_level(element: ET.Element, parents: dict[ET.Element, ET.Element]) -> int:
    level = 1
    parent = parents.get(element)
    while parent is not None:
        if _tag(parent) == "div":
            level += 1
        parent = parents.get(parent)
    return level


def _unique_record_id(base: str, used: set[str]) -> str:
    record_id = base
    suffix = 2
    while record_id in used:
        record_id = f"{base}:{suffix}"
        suffix += 1
    used.add(record_id)
    return record_id


def _project(
    root: ET.Element, text: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    anchor = _anchor_text(text)
    parents = _parent_map(root)
    references: list[dict[str, Any]] = []
    structures: list[dict[str, Any]] = []
    bibliography_ids: dict[str, str] = {}
    reference_record_ids: set[str] = set()
    structure_record_ids: set[str] = set()
    references_heading = text.casefold().rfind("\n\nreferences")
    bibliography_cursor = (
        bisect_left(anchor.positions, references_heading + 2)
        if references_heading >= 0
        else 0
    )

    bibliography = [
        element
        for container in root.iter()
        if _tag(container) == "listBibl"
        for element in container.iter()
        if _tag(element) in {"biblStruct", "bibl"}
    ]
    for ordinal, element in enumerate(bibliography):
        tei_id = element.get(XML_ID) or f"b{ordinal}"
        record_id = _unique_record_id(
            f"tei:bibliography_entry:{tei_id}", reference_record_ids
        )
        bibliography_ids.setdefault(tei_id, record_id)
        fields = _reference_fields(element)
        found = _bibliography_match(anchor, text, fields, start=bibliography_cursor)
        start = found.text_start if found else None
        end = found.text_end if found else None
        if found is not None:
            bibliography_cursor = found.next_position
        references.append(
            {
                "record_id": record_id,
                "kind": "bibliography_entry",
                "text_start": start,
                "text_end": end,
                "bibliography_entry_id": None,
                "payload": {
                    "fields": fields,
                    "source": "grobid-tei",
                    "tei_id": tei_id,
                    "coords": element.get("coords"),
                },
            }
        )

    citation_cursor = 0
    citations = [
        element
        for element in root.iter()
        if _tag(element) == "ref" and (element.get("type") or "").casefold() == "bibr"
    ]
    for ordinal, element in enumerate(citations):
        marker = _text(element)
        target_values = (element.get("target") or "").split()
        target = target_values[0] if target_values else ""
        target_id = target.removeprefix("#")
        found = _citation_match(
            anchor,
            text,
            marker,
            start=citation_cursor,
        )
        start = found.text_start if found else None
        end = found.text_end if found else None
        if found is not None:
            citation_cursor = found.next_position
        references.append(
            {
                "record_id": _unique_record_id(
                    f"tei:citation_marker:{ordinal}", reference_record_ids
                ),
                "kind": "citation_marker",
                "text_start": start,
                "text_end": end,
                "bibliography_entry_id": bibliography_ids.get(target_id),
                "payload": {
                    "text": marker,
                    "target": target,
                    "attributes": _attributes(element),
                },
            }
        )

    div_ids: dict[ET.Element, str] = {}
    for ordinal, element in enumerate(
        candidate for candidate in root.iter() if _tag(candidate) == "div"
    ):
        record_id = _unique_record_id(
            f"tei:section:{element.get(XML_ID) or ordinal}", structure_record_ids
        )
        div_ids[element] = record_id
        parent_div = _ancestor(element, parents, "div")
        structures.append(
            {
                "record_id": record_id,
                "kind": "section",
                "text_start": None,
                "text_end": None,
                "parent_id": div_ids.get(parent_div),
                "role": "section",
                "payload": {
                    "attributes": _attributes(element),
                    "level": _div_level(element, parents),
                    "tag": "div",
                    "text": _text(element),
                },
            }
        )

    heading_ordinal = 0
    caption_ordinal = 0
    for element in root.iter():
        name = _tag(element)
        if name not in {"head", "figDesc"}:
            continue
        value = _text(element)
        if not value:
            continue
        figure = _ancestor(element, parents, "figure")
        kind = "caption" if figure is not None or name == "figDesc" else "heading"
        ordinal = caption_ordinal if kind == "caption" else heading_ordinal
        if kind == "caption":
            caption_ordinal += 1
        else:
            heading_ordinal += 1
        found = anchor.find(value)
        start = found.text_start if found else None
        end = found.text_end if found else None
        div = _ancestor(element, parents, "div")
        level = _div_level(div, parents) if div is not None else 1
        structures.append(
            {
                "record_id": _unique_record_id(
                    f"tei:{kind}:{ordinal}", structure_record_ids
                ),
                "kind": kind,
                "text_start": start,
                "text_end": end,
                "parent_id": div_ids.get(div),
                "role": "heading" if kind == "heading" else "caption",
                "payload": {
                    "attributes": _attributes(element),
                    "level": level,
                    "tag": name,
                    "text": value,
                },
            }
        )

    for ordinal, element in enumerate(
        candidate for candidate in root.iter() if _tag(candidate) == "figure"
    ):
        div = _ancestor(element, parents, "div")
        structures.append(
            {
                "record_id": _unique_record_id(
                    f"tei:figure:{element.get(XML_ID) or ordinal}",
                    structure_record_ids,
                ),
                "kind": "figure",
                "text_start": None,
                "text_end": None,
                "parent_id": div_ids.get(div),
                "role": "figure",
                "payload": {
                    "attributes": _attributes(element),
                    "level": _div_level(div, parents) if div is not None else 1,
                    "tag": "figure",
                    "text": _text(element),
                },
            }
        )
    return references, structures


def _insert_projection(
    database: Path,
    references: list[dict[str, Any]],
    structures: list[dict[str, Any]],
    *,
    replace: bool = False,
) -> dict[str, int]:
    connection = sqlite3.connect(database)
    try:
        text = bytes(connection.execute("SELECT utf8 FROM text").fetchone()[0]).decode()
        if replace:
            # GROBID numbers TEI ids b0, b1, ... afresh in every run, so a re-extraction
            # collides with the projection already attached and the skip-if-present rule
            # below keeps the stale rows. Every row in
            # "references" and every source='tei' structure row came from an attach, so
            # replacing them wholesale is exact, and the swap is atomic at file level.
            connection.execute('DELETE FROM "references"')
            connection.execute("DELETE FROM structure WHERE source='tei'")
        existing_references = {
            row[0] for row in connection.execute('SELECT record_id FROM "references"')
        }
        existing_structures = {
            row[0] for row in connection.execute("SELECT record_id FROM structure")
        }
        reference_ordinal = connection.execute(
            'SELECT coalesce(max(ordinal), -1) + 1 FROM "references"'
        ).fetchone()[0]
        structure_ordinal = connection.execute(
            "SELECT coalesce(max(ordinal), -1) + 1 FROM structure"
        ).fetchone()[0]
        inserted_references = 0
        inserted_structures = 0
        anchored_references = 0
        for row in references:
            if row["record_id"] in existing_references:
                continue
            connection.execute(
                'INSERT INTO "references"(ordinal, record_id, kind, text_start, '
                "text_end, bibliography_entry_id, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    reference_ordinal,
                    row["record_id"],
                    row["kind"],
                    row["text_start"],
                    row["text_end"],
                    row["bibliography_entry_id"],
                    canonical_json(row["payload"]).encode(),
                ),
            )
            if row["text_start"] is not None:
                anchored_references += 1
            reference_ordinal += 1
            inserted_references += 1
        for row in structures:
            if row["record_id"] in existing_structures:
                continue
            connection.execute(
                "INSERT INTO structure(ordinal, record_id, kind, text_start, text_end, "
                "parent_id, role, source, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'tei', ?)",
                (
                    structure_ordinal,
                    row["record_id"],
                    row["kind"],
                    row["text_start"],
                    row["text_end"],
                    row["parent_id"],
                    row["role"],
                    canonical_json(row["payload"]).encode(),
                ),
            )
            structure_ordinal += 1
            inserted_structures += 1
        for row in connection.execute(
            'SELECT text_start, text_end FROM "references" WHERE text_start IS NOT NULL'
        ):
            if not 0 <= row[0] <= row[1] <= len(text):
                raise ValueError("TEI reference offset is outside quotable text")
        connection.commit()
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("TEI-attached SQLite failed integrity_check")
        return {
            "references_inserted": inserted_references,
            "references_anchored": anchored_references,
            "structures_inserted": inserted_structures,
        }
    finally:
        connection.close()


def attach_tei_file(
    paper_dir: Path, tei_xml: Path, *, replace: bool = False
) -> dict[str, Any]:
    """Project one TEI file and atomically replace only the complete SQLite file.

    `replace` first drops the previously attached projection (all reference rows and
    the source='tei' structure rows) so a re-extraction lands whole instead of being
    skipped row by row on colliding TEI ids.
    """

    paper = paper_dir.resolve()
    tei = tei_xml.resolve()
    if not tei.is_file():
        raise FileNotFoundError(tei)
    root = ET.parse(tei).getroot()
    database = paper / "paper.sqlite"
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        text = bytes(connection.execute("SELECT utf8 FROM text").fetchone()[0]).decode()
    finally:
        connection.close()
    references, structures = _project(root, text)
    staging_root = paper.parent / ".staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    descriptor, raw_staged = tempfile.mkstemp(
        prefix=f".{paper.name}.attach-", suffix=".sqlite", dir=staging_root
    )
    os.close(descriptor)
    staged = Path(raw_staged)
    try:
        shutil.copy2(database, staged)
        result = _insert_projection(staged, references, structures, replace=replace)
        validate_paper_dir(paper, database_path=staged)
        with staged.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(staged, database)
    finally:
        with suppress(FileNotFoundError):
            staged.unlink()
    validate_paper_dir(paper)
    return {
        "paper_dir": str(paper),
        "tei_xml": str(tei),
        **result,
    }


def _reference_summary(path: Path) -> dict[str, Any]:
    database = path if path.name == "paper.sqlite" else path / "paper.sqlite"
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            'SELECT kind, text_start, payload FROM "references" ORDER BY ordinal'
        ).fetchall()
    finally:
        connection.close()
    payloads: Counter[tuple[str, str]] = Counter()
    kinds: Counter[str] = Counter()
    anchored: Counter[str] = Counter()
    for kind, start, raw_payload in rows:
        payload = json.loads(bytes(raw_payload).decode())
        comparable = (
            payload.get("fields")
            if kind == "bibliography_entry"
            else {
                "text": payload.get("text"),
                "target": payload.get("target"),
            }
        )
        payloads[(kind, canonical_json(comparable))] += 1
        kinds[kind] += 1
        if start is not None:
            anchored[kind] += 1
    return {"kinds": kinds, "anchored": anchored, "payloads": payloads}


def diff_references(paper_dir: Path, reference_dir: Path) -> dict[str, Any]:
    current = _reference_summary(paper_dir)
    reference = _reference_summary(reference_dir)
    common = current["payloads"] & reference["payloads"]
    only_current = current["payloads"] - reference["payloads"]
    only_reference = reference["payloads"] - current["payloads"]
    return {
        "paper_counts": dict(current["kinds"]),
        "reference_counts": dict(reference["kinds"]),
        "paper_anchored": dict(current["anchored"]),
        "reference_anchored": dict(reference["anchored"]),
        "matching_payloads": sum(common.values()),
        "paper_only_payloads": sum(only_current.values()),
        "reference_only_payloads": sum(only_reference.values()),
    }
