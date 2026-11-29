import json
import sqlite3
from pathlib import Path

import pytest

from belegwerk_pdf2multiview.tei import _anchor_text, attach_tei_file, diff_references
from belegwerk_pdf2multiview.validate import validate_paper_dir
from belegwerk_pdf2multiview.writer import publish_paper

from .helpers import assembly, quality, synthetic_pdf


def test_anchor_cursor_stays_in_normalised_coordinates() -> None:
    text = "Intro" + "\n" * 100 + "[1] x [1]"
    anchor = _anchor_text(text)

    first = anchor.find("[1]", fallback=False)
    assert first is not None
    second = anchor.find("[1]", start=first.next_position, fallback=False)

    assert second is not None
    assert text[first.text_start : first.text_end] == "[1]"
    assert text[second.text_start : second.text_end] == "[1]"
    assert second.text_start > first.text_end


def test_attach_tei_is_additive_anchored_and_idempotent(tmp_path: Path) -> None:
    pdf = tmp_path / "source.pdf"
    synthetic_pdf(pdf)
    text = (
        "Introduction\n\nAs shown [1] and Smith, 2020.\n\n"
        "References\n\nSmith A. Study title. 2020."
    )
    published = publish_paper(
        tmp_path / "store",
        pdf,
        pdf,
        assembly(text),
        route="native",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
    )
    tei = tmp_path / "paper.tei.xml"
    tei.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <text><body><div><head>Introduction</head>
    <p>As shown <ref type="bibr" target="#b0">[1]</ref>
      and <ref type="bibr">Smith, , 2020</ref>.</p>
  </div></body><back><div type="references"><listBibl>
    <biblStruct xml:id="b0" coords="1,2,3,4,5">
      <analytic><title>Study title</title><author><persName>
        <forename>A</forename><surname>Smith</surname>
      </persName></author></analytic>
      <monogr><imprint><date when="2020"/></imprint></monogr>
      <idno type="DOI">10.1/example</idno>
      <note type="raw_reference">Smith A. Study title. 2020.</note>
    </biblStruct>
    <biblStruct xml:id="b0">
      <note type="raw_reference">Duplicate identifier.</note>
    </biblStruct>
  </listBibl></div></back></text>
</TEI>""",
        encoding="utf-8",
    )

    result = attach_tei_file(published.paper_dir, tei)
    second = attach_tei_file(published.paper_dir, tei)

    assert result["references_inserted"] == 4
    assert result["references_anchored"] == 3
    assert second["references_inserted"] == 0
    assert second["structures_inserted"] == 0
    connection = sqlite3.connect(published.paper_dir / "paper.sqlite")
    try:
        kinds = dict(
            connection.execute(
                'SELECT kind, count(*) FROM "references" GROUP BY kind'
            ).fetchall()
        )
        tei_structures = connection.execute(
            "SELECT count(*) FROM structure WHERE source='tei'"
        ).fetchone()[0]
        bibliography_payload = json.loads(
            bytes(
                connection.execute(
                    'SELECT payload FROM "references" WHERE record_id=?',
                    ("tei:bibliography_entry:b0",),
                ).fetchone()[0]
            ).decode()
        )
    finally:
        connection.close()
    assert kinds == {"bibliography_entry": 2, "citation_marker": 2}
    assert tei_structures >= 2
    assert bibliography_payload["fields"]["identifiers"] == {"doi": ["10.1/example"]}
    comparison = diff_references(published.paper_dir, published.paper_dir)
    assert comparison["paper_only_payloads"] == 0
    assert comparison["reference_only_payloads"] == 0

    connection = sqlite3.connect(published.paper_dir / "paper.sqlite")
    try:
        connection.execute(
            'UPDATE "references" SET payload=? WHERE ordinal='
            '(SELECT min(ordinal) FROM "references" WHERE kind="bibliography_entry")',
            (b"{}",),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ValueError, match="requires fields"):
        validate_paper_dir(published.paper_dir)


def test_attach_replace_swaps_a_stale_projection_whole(tmp_path: Path) -> None:
    """Replace the whole old projection when a new extraction reuses TEI IDs."""

    pdf = tmp_path / "source.pdf"
    synthetic_pdf(pdf)
    text = (
        "Introduction\n\nAs shown [1] and Smith, 2020.\n\n"
        "References\n\nSmith A. Study title. 2020."
    )
    published = publish_paper(
        tmp_path / "store",
        pdf,
        pdf,
        assembly(text),
        route="native",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
    )
    old = tmp_path / "old.tei.xml"
    old.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <text><body><div><head>Introduction</head><p>stale</p></div></body>
  <back><div type="references"><listBibl>
    <biblStruct xml:id="b0">
      <note type="raw_reference">Stale entry one.</note>
    </biblStruct>
    <biblStruct xml:id="b1">
      <note type="raw_reference">Stale entry two.</note>
    </biblStruct>
  </listBibl></div></back></text>
</TEI>""",
        encoding="utf-8",
    )
    fresh = tmp_path / "fresh.tei.xml"
    fresh.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <text><body><div><head>Introduction</head><p>fresh</p></div></body>
  <back><div type="references"><listBibl>
    <biblStruct xml:id="b0">
      <note type="raw_reference">Smith A. Study title. 2020.</note>
    </biblStruct>
  </listBibl></div></back></text>
</TEI>""",
        encoding="utf-8",
    )

    attach_tei_file(published.paper_dir, old)
    skipped = attach_tei_file(published.paper_dir, fresh)
    assert skipped["references_inserted"] == 0  # the defect this test pins

    replaced = attach_tei_file(published.paper_dir, fresh, replace=True)
    assert replaced["references_inserted"] == 1
    connection = sqlite3.connect(published.paper_dir / "paper.sqlite")
    try:
        raw_texts = [
            json.loads(bytes(row[0]).decode())["fields"]["raw_text"]
            for row in connection.execute(
                "SELECT payload FROM \"references\" WHERE kind='bibliography_entry'"
            )
        ]
    finally:
        connection.close()
    assert raw_texts == ["Smith A. Study title. 2020."]
