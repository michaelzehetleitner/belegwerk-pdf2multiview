import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from belegwerk_pdf2multiview.grobid_finish import GROBID_RECIPE, finish_batch
from belegwerk_pdf2multiview.writer import publish_paper

from .helpers import assembly, quality, synthetic_pdf

TEI = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <text><body><div><head>Introduction</head><p>Shared text.</p></div></body>
  <back><div type="references"><listBibl>
    <biblStruct xml:id="b0"><analytic><title>A useful paper</title></analytic>
      <note type="raw_reference">A useful paper.</note></biblStruct>
  </listBibl></div></back></text>
</TEI>
"""


def test_finish_imports_and_attaches_every_matching_paper_idempotently(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    source_one = tmp_path / "one.pdf"
    source_two = tmp_path / "two.pdf"
    synthetic_pdf(source_one)
    source_two.write_bytes(source_one.read_bytes() + b"\n")
    parsed_files = [tmp_path / "parsed-one.pdf", tmp_path / "parsed-two.pdf"]
    for index, parsed in enumerate(parsed_files):
        parsed.write_bytes(f"parsed PDF bytes {index}".encode())
    parsed_digests = [
        hashlib.sha256(parsed.read_bytes()).hexdigest() for parsed in parsed_files
    ]
    batch_digests = [
        hashlib.sha256(source_one.read_bytes()).hexdigest(),
        parsed_digests[1],
    ]
    assert batch_digests[0] != parsed_digests[0]
    papers = [
        publish_paper(
            store,
            source,
            parsed,
            assembly("Introduction\n\nShared text.\n\nA useful paper."),
            route="ocr",
            recipe_config={"test": True},
            engine_versions={"test": "1"},
            quality_verdicts=quality(),
            docling_document=None,
            update_grobid_input=False,
        ).paper_dir
        for source, parsed in zip((source_one, source_two), parsed_files, strict=True)
    ]

    batch = tmp_path / "batch"
    (batch / "output").mkdir(parents=True)
    (batch / "batch_manifest.json").write_text(
        json.dumps({"parsed_pdf_sha256": batch_digests}),
        encoding="utf-8",
    )
    output_teis = [
        batch / "output" / f"{batch_digests[0]}.tei.xml",
        batch / "output" / "shard-001" / f"{batch_digests[1]}.tei.xml",
    ]
    for output_tei in output_teis:
        output_tei.parent.mkdir(parents=True, exist_ok=True)
        output_tei.write_text(TEI, encoding="utf-8")
    pool = tmp_path / "pool"

    first = finish_batch(batch, store, pool=pool)
    snapshots = {paper.name: (paper / "paper.sqlite").read_bytes() for paper in papers}
    second = finish_batch(batch, store, pool=pool)

    assert sorted(result.doc_id for result in first) == sorted(
        paper.name for paper in papers
    )
    assert {result.pool_status for result in first} == {"imported"}
    assert {result.attachment_status for result in first} == {"attached"}
    assert {result.pool_status for result in second} == {"present"}
    assert {result.attachment_status for result in second} == {"unchanged"}
    for digest, output_tei in zip(batch_digests, output_teis, strict=True):
        assert (
            pool / digest / GROBID_RECIPE / "document.tei.xml"
        ).read_bytes() == output_tei.read_bytes()
    for paper in papers:
        assert (paper / "paper.sqlite").read_bytes() == snapshots[paper.name]


def test_finish_skips_only_the_shortfall_the_errand_recorded(tmp_path: Path) -> None:
    """Skip only missing output explicitly recorded by the errand."""
    store = tmp_path / "store"
    source = tmp_path / "one.pdf"
    synthetic_pdf(source)
    parsed = tmp_path / "parsed-one.pdf"
    parsed.write_bytes(b"parsed PDF bytes")
    digest = hashlib.sha256(parsed.read_bytes()).hexdigest()
    publish_paper(
        store,
        source,
        parsed,
        assembly("Introduction\n\nShared text.\n\nA useful paper."),
        route="ocr",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
        update_grobid_input=False,
    )
    batch = tmp_path / "batch"
    (batch / "output").mkdir(parents=True)
    (batch / "batch_manifest.json").write_text(
        json.dumps({"parsed_pdf_sha256": [digest]}), encoding="utf-8"
    )
    pool = tmp_path / "pool"

    # No output and nothing recorded: a batch we do not understand, so it stays fatal.
    with pytest.raises(ValueError, match="missing GROBID output"):
        finish_batch(batch, store, pool=pool)

    (batch / "errand_receipt.json").write_text(
        json.dumps({"state": "digests_verified", "missing_tei": [f"{digest}.tei.xml"]}),
        encoding="utf-8",
    )
    results = finish_batch(batch, store, pool=pool)

    assert [result.attachment_status for result in results] == ["no_grobid_output"]
    assert [result.pool_status for result in results] == ["absent"]
    assert not (pool / digest).exists()


def test_one_unattachable_paper_does_not_abort_the_batch(tmp_path: Path) -> None:
    """Report a paper's attachment failure while processing other papers."""
    store = tmp_path / "store"
    papers = []
    digests = []
    for index in range(2):
        source = tmp_path / f"src-{index}.pdf"
        synthetic_pdf(source)
        source.write_bytes(source.read_bytes() + bytes([index]))
        parsed = tmp_path / f"parsed-{index}.pdf"
        parsed.write_bytes(f"parsed {index}".encode())
        digests.append(hashlib.sha256(parsed.read_bytes()).hexdigest())
        papers.append(
            publish_paper(
                store,
                source,
                parsed,
                assembly("Introduction\n\nShared text.\n\nA useful paper."),
                route="ocr",
                recipe_config={"test": True},
                engine_versions={"test": "1"},
                quality_verdicts=quality(),
                docling_document=None,
                update_grobid_input=False,
            ).paper_dir
        )
    # Break the first paper the way the real one is broken: no text at all.
    connection = sqlite3.connect(papers[0] / "paper.sqlite")
    connection.execute("UPDATE text SET utf8 = ?", (b"",))
    connection.commit()
    connection.close()

    batch = tmp_path / "batch"
    (batch / "output").mkdir(parents=True)
    (batch / "batch_manifest.json").write_text(
        json.dumps({"parsed_pdf_sha256": digests}), encoding="utf-8"
    )
    for digest in digests:
        (batch / "output" / f"{digest}.tei.xml").write_text(TEI, encoding="utf-8")

    results = finish_batch(batch, store, pool=tmp_path / "pool")

    statuses = {result.doc_id: result.attachment_status for result in results}
    assert len(statuses) == 2
    assert any(status.startswith("failed") for status in statuses.values())
    assert "attached" in statuses.values()  # the healthy paper still got its references
