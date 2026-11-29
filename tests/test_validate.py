"""Shape tolerance in Contract A validation.

Two generations of the pipeline wrote the store, and they disagree in small ways.
"""

import json
import sqlite3
from pathlib import Path

import pytest

from belegwerk_pdf2multiview.validate import _quality_pages, _validate_references


def test_legacy_receipts_carry_their_page_list_one_level_deeper() -> None:
    """Legacy receipts can nest the page list under page_quality."""
    decisions = [{"page_index": 0, "verdict": "keep"}]

    assert _quality_pages({"pages": decisions}) == decisions
    assert (
        _quality_pages(
            {
                "page_quality": {
                    "pages": decisions,
                    "schema": "pdf2multiview/distillate-page-quality.v1",
                }
            }
        )
        == decisions
    )
    # Neither shape present, and shapes that are present but wrong, stay rejected.
    assert _quality_pages({}) is None
    assert _quality_pages({"page_quality": {}}) is None
    assert _quality_pages({"pages": "not a list", "page_quality": None}) is None


def _citation(target: object) -> dict[str, object]:
    return {"text": "Example Author (2020)", "target": target, "source": "grobid-tei"}


def test_an_unresolved_citation_marker_may_carry_a_null_target(
    tmp_path: Path,
) -> None:
    """An unresolved citation can use either an empty string or a null target."""
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        'CREATE TABLE "references" (record_id TEXT, kind TEXT, text_start INT, '
        "text_end INT, bibliography_entry_id TEXT, payload BLOB, ordinal INT)"
    )

    def add(record_id: str, payload: dict[str, object]) -> None:
        connection.execute(
            'INSERT INTO "references" VALUES (?,?,?,?,?,?,?)',
            (
                record_id,
                "citation_marker",
                None,
                None,
                None,
                json.dumps(payload).encode("utf-8"),
                0,
            ),
        )

    add("c1", _citation(None))
    add("c2", _citation(""))
    add("c3", _citation("#b1"))
    _validate_references(connection, "some text")  # all three are legitimate

    add("c4", _citation(7))
    with pytest.raises(ValueError, match="target must be text or null"):
        _validate_references(connection, "some text")

    connection.execute('DELETE FROM "references" WHERE record_id = ?', ("c4",))
    connection.execute(
        'INSERT INTO "references" VALUES (?,?,?,?,?,?,?)',
        (
            "c5",
            "citation_marker",
            None,
            None,
            None,
            json.dumps({"target": "#b1"}).encode("utf-8"),
            0,
        ),
    )
    with pytest.raises(ValueError, match="requires text"):
        _validate_references(connection, "some text")
