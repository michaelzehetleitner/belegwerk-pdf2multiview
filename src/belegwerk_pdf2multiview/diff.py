"""The differential test: one paper against the reference store's copy of it."""

from __future__ import annotations

import difflib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DiffReport:
    paper: str
    reference: str
    route: str
    reference_route: str
    text_similarity: float
    role_coverage: float
    reference_role_coverage: float
    role_coverage_delta_points: float
    heading_count: int
    reference_heading_count: int
    reference_heading_count_all_sources: int
    table_count: int
    reference_table_count: int
    page_count: int
    reference_page_count: int
    largest_differences: tuple[dict[str, Any], ...]
    breaches: tuple[str, ...]
    passed: bool


def _read_paper(path: Path) -> dict[str, Any]:
    database = path if path.name == "paper.sqlite" else path / "paper.sqlite"
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        text = bytes(connection.execute("SELECT utf8 FROM text").fetchone()[0]).decode(
            "utf-8"
        )
        ranges = [
            (row[0], row[1])
            for row in connection.execute(
                "SELECT text_start, text_end FROM structure "
                "WHERE kind='role' AND source='docling' AND text_start IS NOT NULL"
            )
        ]
        receipt = connection.execute("SELECT route FROM receipt").fetchone()
        return {
            "path": str(database.parent),
            "text": text,
            "ranges": ranges,
            "route": receipt[0] if receipt else "unknown",
            "headings": connection.execute(
                "SELECT count(*) FROM structure "
                "WHERE kind='heading' AND source='docling'"
            ).fetchone()[0],
            "headings_all": connection.execute(
                "SELECT count(*) FROM structure WHERE kind='heading'"
            ).fetchone()[0],
            "tables": connection.execute(
                "SELECT count(*) FROM structure WHERE kind='table_serialisation'"
            ).fetchone()[0],
            "pages": connection.execute(
                "SELECT count(*) FROM structure WHERE kind='page_frame'"
            ).fetchone()[0],
        }
    finally:
        connection.close()


def _coverage(text: str, ranges: list[tuple[int, int]]) -> float:
    if not text:
        return 0.0
    ordered = sorted((max(0, start), min(len(text), end)) for start, end in ranges)
    covered = 0
    cursor = 0
    for start, end in ordered:
        if end <= cursor:
            continue
        start = max(start, cursor)
        covered += max(0, end - start)
        cursor = end
    return covered / len(text)


def _excerpt(text: str, start: int, end: int) -> str:
    value = text[max(0, start) : min(len(text), end)].replace("\n", " ")
    return value[:120]


def _boundaries(values: list[str]) -> list[int]:
    positions = [0]
    for value in values:
        positions.append(positions[-1] + len(value))
    return positions


def _mapped_opcodes(
    matcher: difflib.SequenceMatcher[str],
    left_boundaries: list[int],
    right_boundaries: list[int],
    *,
    left_base: int = 0,
    right_base: int = 0,
) -> list[tuple[str, int, int, int, int]]:
    return [
        (
            tag,
            left_base + left_boundaries[left_start],
            left_base + left_boundaries[left_end],
            right_base + right_boundaries[right_start],
            right_base + right_boundaries[right_end],
        )
        for tag, left_start, left_end, right_start, right_end in matcher.get_opcodes()
    ]


def _refined_opcodes(
    left: str,
    right: str,
    *,
    left_base: int,
    right_base: int,
) -> list[tuple[str, int, int, int, int]]:
    shared_limit = min(len(left), len(right))
    prefix = 0
    while prefix < shared_limit and left[prefix] == right[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < shared_limit - prefix
        and left[len(left) - suffix - 1] == right[len(right) - suffix - 1]
    ):
        suffix += 1
    if prefix or suffix:
        opcodes: list[tuple[str, int, int, int, int]] = []
        if prefix:
            opcodes.append(
                (
                    "equal",
                    left_base,
                    left_base + prefix,
                    right_base,
                    right_base + prefix,
                )
            )
        left_middle_end = len(left) - suffix
        right_middle_end = len(right) - suffix
        if prefix < left_middle_end or prefix < right_middle_end:
            opcodes.extend(
                _refined_opcodes(
                    left[prefix:left_middle_end],
                    right[prefix:right_middle_end],
                    left_base=left_base + prefix,
                    right_base=right_base + prefix,
                )
            )
        if suffix:
            opcodes.append(
                (
                    "equal",
                    left_base + left_middle_end,
                    left_base + len(left),
                    right_base + right_middle_end,
                    right_base + len(right),
                )
            )
        return opcodes
    if max(len(left), len(right)) <= 5_000:
        matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
        return [
            (
                tag,
                left_base + left_start,
                left_base + left_end,
                right_base + right_start,
                right_base + right_end,
            )
            for (
                tag,
                left_start,
                left_end,
                right_start,
                right_end,
            ) in matcher.get_opcodes()
        ]
    token_pattern = re.compile(r"\s+|\w+|[^\w\s]+")
    left_tokens = token_pattern.findall(left)
    right_tokens = token_pattern.findall(right)
    matcher = difflib.SequenceMatcher(
        lambda token: token.isspace(),
        left_tokens,
        right_tokens,
        autojunk=False,
    )
    return _mapped_opcodes(
        matcher,
        _boundaries(left_tokens),
        _boundaries(right_tokens),
        left_base=left_base,
        right_base=right_base,
    )


def _text_opcodes(left: str, right: str) -> list[tuple[str, int, int, int, int]]:
    return _refined_opcodes(left, right, left_base=0, right_base=0)


def _opcode_ratio(
    opcodes: list[tuple[str, int, int, int, int]],
    left_length: int,
    right_length: int,
) -> float:
    denominator = left_length + right_length
    if denominator == 0:
        return 1.0
    matches = sum(
        left_end - left_start
        for tag, left_start, left_end, _right_start, _right_end in opcodes
        if tag == "equal"
    )
    return 2 * matches / denominator


def diff_papers(paper_dir: Path, reference_dir: Path) -> DiffReport:
    current = _read_paper(paper_dir)
    reference = _read_paper(reference_dir)
    opcodes = _text_opcodes(reference["text"], current["text"])
    differences = sorted(
        (opcode for opcode in opcodes if opcode[0] != "equal"),
        key=lambda row: max(row[2] - row[1], row[4] - row[3]),
        reverse=True,
    )[:8]
    largest = tuple(
        {
            "kind": tag,
            "reference_range": [left_start, left_end],
            "paper_range": [right_start, right_end],
            "reference_excerpt": _excerpt(reference["text"], left_start, left_end),
            "paper_excerpt": _excerpt(current["text"], right_start, right_end),
        }
        for tag, left_start, left_end, right_start, right_end in differences
    )
    current_coverage = _coverage(current["text"], current["ranges"])
    reference_coverage = _coverage(reference["text"], reference["ranges"])
    coverage_delta = (current_coverage - reference_coverage) * 100
    breaches: list[str] = []
    similarity = _opcode_ratio(
        opcodes,
        len(reference["text"]),
        len(current["text"]),
    )
    if reference["route"] == "native" and similarity < 0.98:
        breaches.append("native text similarity below 0.98")
    if abs(coverage_delta) > 5:
        breaches.append("docling role coverage differs by more than 5 points")
    allowed_heading_delta = max(1, round(reference["headings"] * 0.20))
    if abs(current["headings"] - reference["headings"]) > allowed_heading_delta:
        breaches.append("heading count differs by more than 20 percent")
    if current["tables"] != reference["tables"]:
        breaches.append("table count differs")
    if current["pages"] != reference["pages"]:
        breaches.append("page count differs")
    return DiffReport(
        paper=current["path"],
        reference=reference["path"],
        route=current["route"],
        reference_route=reference["route"],
        text_similarity=round(similarity, 6),
        role_coverage=round(current_coverage, 6),
        reference_role_coverage=round(reference_coverage, 6),
        role_coverage_delta_points=round(coverage_delta, 3),
        heading_count=current["headings"],
        reference_heading_count=reference["headings"],
        reference_heading_count_all_sources=reference["headings_all"],
        table_count=current["tables"],
        reference_table_count=reference["tables"],
        page_count=current["pages"],
        reference_page_count=reference["pages"],
        largest_differences=largest,
        breaches=tuple(breaches),
        passed=not breaches,
    )
