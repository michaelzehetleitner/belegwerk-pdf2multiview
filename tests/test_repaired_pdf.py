"""Retain repaired PDFs and select suitable transport files for GROBID.

Tests use invented PDFs, archives, accounts and profiles."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pymupdf

from belegwerk_pdf2multiview.grobid import StageResult, check_batch, stage_batch
from belegwerk_pdf2multiview.grobid_finish import GROBID_RECIPE, finish_batch
from belegwerk_pdf2multiview.grobid_transport import SOURCE_TEXT_FLOOR
from belegwerk_pdf2multiview.validate import validate_paper_dir
from belegwerk_pdf2multiview.writer import publish_paper, sha256_file

from .helpers import INVENTED_LRZ, assembly, quality, synthetic_pdf

TEI = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <text><body><div><head>Introduction</head><p>Shared text.</p></div></body>
  <back><div type="references"><listBibl>
    <biblStruct xml:id="b0"><analytic><title>A useful paper</title></analytic>
      <note type="raw_reference">A useful paper.</note></biblStruct>
  </listBibl></div></back></text>
</TEI>
"""


def _blank_scan(path: Path) -> bytes:
    """A PDF with no extractable text at all — the population the archive rescues."""
    document = pymupdf.open()
    document.new_page(width=300, height=400)
    document.save(path)
    document.close()
    return path.read_bytes()


def _text_pdf(path: Path) -> bytes:
    """A PDF whose own text layer is far above the tier-2 floor."""
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    for line in range(40):
        page.insert_text(
            (30, 40 + line * 18), "the quick brown fox jumps over the lazy dog"
        )
    document.save(path)
    document.close()
    with pymupdf.open(path) as check:
        assert sum(len(page.get_text("text")) for page in check) >= SOURCE_TEXT_FLOOR
    return path.read_bytes()


def _paper(
    store: Path, source: bytes, *, route: str, parsed: str | None = None
) -> Path:
    digest = hashlib.sha256(source).hexdigest()
    paper = store / "documents" / f"zot_{digest[:16]}"
    paper.mkdir(parents=True)
    (paper / "source.pdf").write_bytes(source)
    connection = sqlite3.connect(paper / "paper.sqlite")
    connection.execute(
        "CREATE TABLE receipt(source_sha256 TEXT, parsed_pdf_sha256 TEXT, route TEXT)"
    )
    connection.execute(
        "INSERT INTO receipt VALUES (?, ?, ?)", (digest, parsed or digest, route)
    )
    connection.commit()
    connection.close()
    return paper


def _sandwich(archive: Path, paper: Path, content: bytes) -> bytes:
    target = archive / paper.name / "ocrmypdf" / "ocr.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    return content


def _stage(store: Path, tmp_path: Path, archive: Path, batch_id: str) -> StageResult:
    return stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id=batch_id,
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(),  # these fixtures have no pool: stage everything
        sandwich_archive=archive,
    )


def _rows(batch_dir: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in (batch_dir / "input_manifest.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line
    ]


def test_ocr_ingestion_retains_the_repaired_pdf(tmp_path: Path) -> None:
    """The OCR route's working PDF survives publication; the native route keeps none."""
    source = tmp_path / "source.pdf"
    synthetic_pdf(source)
    repaired = tmp_path / "working.pdf"
    repaired.write_bytes(source.read_bytes() + b"\n%% repaired\n")
    store = tmp_path / "store"

    result = publish_paper(
        store,
        source,
        repaired,
        assembly(),
        route="ocr",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
        update_grobid_input=False,
    )

    retained = result.paper_dir / "repaired.pdf"
    assert retained.is_file()
    assert retained.read_bytes() == repaired.read_bytes()
    assert validate_paper_dir(result.paper_dir)["repaired_pdf_retained"] is True


def test_a_paper_without_a_repaired_pdf_stays_valid(tmp_path: Path) -> None:
    """A legacy paper without a retained repaired PDF remains valid."""
    source = tmp_path / "source.pdf"
    synthetic_pdf(source)
    store = tmp_path / "store"

    result = publish_paper(
        store,
        source,
        source,
        assembly(),
        route="native",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
        update_grobid_input=False,
    )

    assert not (result.paper_dir / "repaired.pdf").exists()
    report = validate_paper_dir(result.paper_dir)
    assert report["route"] == "native"
    assert report["repaired_pdf_retained"] is False


def test_transport_prefers_a_retained_repaired_pdf(tmp_path: Path) -> None:
    store = tmp_path / "store"
    paper = _paper(
        store, _blank_scan(tmp_path / "scan.pdf"), route="ocr", parsed="a" * 64
    )
    repaired = b"%PDF page-scoped repair"
    (paper / "repaired.pdf").write_bytes(repaired)
    archive = tmp_path / "archive"
    _sandwich(archive, paper, b"%PDF whole-document sandwich")

    result = _stage(store, tmp_path, archive, "grobid-lrz-repaired")

    assert result.sent_from["repaired"] == 1
    assert result.ocr_route_sent_from_source == 0
    staged = next((result.batch_dir / "input").glob("*/*.pdf"))
    assert staged.read_bytes() == repaired
    assert _rows(result.batch_dir)[0]["transport"]["sent_from"] == "repaired"


def test_a_textless_scan_is_rescued_from_the_archive(tmp_path: Path) -> None:
    store = tmp_path / "store"
    paper = _paper(
        store, _blank_scan(tmp_path / "scan.pdf"), route="ocr", parsed="b" * 64
    )
    archive = tmp_path / "archive"
    sandwich = _sandwich(archive, paper, b"%PDF whole-document sandwich")

    result = _stage(store, tmp_path, archive, "grobid-lrz-archive")

    assert result.sent_from["archive_sandwich"] == 1
    assert result.archive_declined_source_has_text == 0
    staged = next((result.batch_dir / "input").glob("*/*.pdf"))
    assert staged.read_bytes() == sandwich
    transport = _rows(result.batch_dir)[0]["transport"]
    assert transport["sent_from"] == "archive_sandwich"
    assert transport["archive_sandwich_declined"] is False


def test_a_source_with_its_own_text_keeps_it(tmp_path: Path) -> None:
    """Keep usable source text instead of substituting archived OCR."""
    store = tmp_path / "store"
    paper = _paper(
        store, _text_pdf(tmp_path / "readable.pdf"), route="ocr", parsed="c" * 64
    )
    archive = tmp_path / "archive"
    _sandwich(archive, paper, b"%PDF whole-document sandwich")

    result = _stage(store, tmp_path, archive, "grobid-lrz-declined")

    assert result.sent_from["source"] == 1
    assert result.archive_declined_source_has_text == 1
    assert result.ocr_route_sent_from_source == 1
    transport = _rows(result.batch_dir)[0]["transport"]
    assert transport["sent_from"] == "source"
    assert transport["archive_sandwich_declined"] is True


def test_an_ocr_paper_with_neither_is_counted(tmp_path: Path) -> None:
    store = tmp_path / "store"
    source = _blank_scan(tmp_path / "scan.pdf")
    _paper(store, source, route="ocr", parsed="d" * 64)
    archive = tmp_path / "archive"
    archive.mkdir()

    result = _stage(store, tmp_path, archive, "grobid-lrz-stuck")

    assert result.sent_from["source"] == 1
    assert result.ocr_route_sent_from_source == 1
    assert result.archive_declined_source_has_text == 0
    assert next((result.batch_dir / "input").glob("*/*.pdf")).read_bytes() == source


def test_a_native_paper_never_takes_a_stray_sandwich(tmp_path: Path) -> None:
    store = tmp_path / "store"
    source = _text_pdf(tmp_path / "native.pdf")
    paper = _paper(store, source, route="native")
    archive = tmp_path / "archive"
    _sandwich(archive, paper, b"%PDF stray sandwich")

    result = _stage(store, tmp_path, archive, "grobid-lrz-native")

    assert result.sent_from == {"repaired": 0, "archive_sandwich": 0, "source": 1}
    assert result.ocr_route_sent_from_source == 0
    assert result.archive_declined_source_has_text == 0
    assert next((result.batch_dir / "input").glob("*/*.pdf")).read_bytes() == source


def test_an_absent_archive_is_skipped_silently(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _paper(store, _blank_scan(tmp_path / "scan.pdf"), route="ocr", parsed="e" * 64)

    result = _stage(store, tmp_path, tmp_path / "no-archive", "grobid-lrz-noarchive")

    assert result.sent_from["source"] == 1
    assert result.ocr_route_sent_from_source == 1


def test_every_staged_file_is_named_by_its_own_digest(tmp_path: Path) -> None:
    """The invariant `check` enforces, over all three tiers in one batch."""
    store = tmp_path / "store"
    archive = tmp_path / "archive"
    repaired = _paper(
        store, _blank_scan(tmp_path / "one.pdf"), route="ocr", parsed="1" * 64
    )
    (repaired / "repaired.pdf").write_bytes(b"%PDF repaired one")
    rescued = _paper(
        store, _blank_scan(tmp_path / "two.pdf"), route="ocr", parsed="2" * 64
    )
    _sandwich(archive, rescued, b"%PDF sandwich two")
    _paper(store, _text_pdf(tmp_path / "three.pdf"), route="native")

    result = _stage(store, tmp_path, archive, "grobid-lrz-digests")

    assert result.input_count == 3
    assert result.sent_from == {"repaired": 1, "archive_sandwich": 1, "source": 1}
    staged = sorted((result.batch_dir / "input").glob("*/*.pdf"))
    assert len(staged) == 3
    checksums = (result.batch_dir / "input_checksums.sha256").read_text(
        encoding="ascii"
    )
    for path in staged:
        digest = sha256_file(path)
        assert path.name == f"{digest}.pdf"
        assert f"{digest}  input/" in checksums
    assert check_batch(result.batch_dir, INVENTED_LRZ).input_count == 3


def test_the_slurm_script_raises_the_pdfalto_ceilings(tmp_path: Path) -> None:
    """Runtime limits, not a recipe change: the pool key must not move."""
    store = tmp_path / "store"
    _paper(store, _text_pdf(tmp_path / "long.pdf"), route="native")

    result = _stage(store, tmp_path, tmp_path / "no-archive", "grobid-lrz-limits")

    slurm = (result.batch_dir / "grobid_fulltext.slurm").read_text(encoding="utf-8")
    assert "-Dgrobid.pdf.pdfalto.timeoutSec=300" in slurm
    assert "-Dgrobid.pdf.pdfalto.memoryLimitMb=8192" in slurm
    assert "-Dgrobid.pdf.blocks.max=500000" in slurm
    assert "-Dgrobid.pdf.tokens.max=5000000" in slurm
    assert "#SBATCH --mem=16G" in slurm
    assert "-Xmx6G" in slurm
    manifest = json.loads((result.batch_dir / "batch_manifest.json").read_text())
    assert manifest["grobid_config"]["version"] == "0.9.0"
    assert manifest["grobid_config"]["runtime_limits"]["pdfalto_timeout_seconds"] == 300


def test_finish_attaches_a_sandwich_tei_the_receipts_cannot_name(
    tmp_path: Path,
) -> None:
    """The batch manifest associates an archive digest with its source paper."""
    store = tmp_path / "store"
    source = tmp_path / "one.pdf"
    synthetic_pdf(source)
    parsed = tmp_path / "parsed-one.pdf"
    parsed.write_bytes(b"the working PDF ingestion parsed")
    paper = publish_paper(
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
    sandwich = b"%PDF the archived whole-document sandwich"
    digest = hashlib.sha256(sandwich).hexdigest()
    assert digest != sha256_file(source)
    assert digest != sha256_file(parsed)

    batch = tmp_path / "batch"
    (batch / "output").mkdir(parents=True)
    (batch / "batch_manifest.json").write_text(
        json.dumps({"parsed_pdf_sha256": [digest]}), encoding="utf-8"
    )
    (batch / "input_manifest.jsonl").write_text(
        json.dumps(
            {
                "paper_ref": {"paper_id": paper.name},
                "parsed_pdf": {"sha256": digest},
                "transport": {"sent_from": "archive_sandwich"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (batch / "output" / f"{digest}.tei.xml").write_text(TEI, encoding="utf-8")

    results = finish_batch(batch, store, pool=tmp_path / "pool")

    assert [result.doc_id for result in results] == [paper.name]
    assert results[0].attachment_status == "attached"
    assert (tmp_path / "pool" / digest / GROBID_RECIPE / "document.tei.xml").is_file()


def test_a_paper_whose_sandwich_tei_is_pooled_is_not_sent_again(tmp_path: Path) -> None:
    """Recognise already pooled archive TEI when neither receipt digest names it."""
    store = tmp_path / "store"
    archive = tmp_path / "archive"
    paper = _paper(store, _blank_scan(tmp_path / "scan.pdf"), route="ocr")
    sandwich = _sandwich(archive, paper, _text_pdf(tmp_path / "repaired.pdf"))
    pool = tmp_path / "pool"

    before = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="before",
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(pool,),
        sandwich_archive=archive,
    )
    assert before.input_count == 1
    assert before.sent_from["archive_sandwich"] == 1

    # Pool the TEI under the digest of the file that actually travelled.
    pooled = (
        pool / hashlib.sha256(sandwich).hexdigest() / GROBID_RECIPE / "document.tei.xml"
    )
    pooled.parent.mkdir(parents=True)
    pooled.write_text("<TEI/>", encoding="utf-8")

    after = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="after",
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(pool,),
        sandwich_archive=archive,
    )
    assert after.input_count == 0
    assert after.skipped_existing == 1


def test_a_regenerated_tei_differing_only_in_ids_is_not_a_conflict(
    tmp_path: Path,
) -> None:
    """GROBID mints fresh random xml:ids per run.

    Identical documents therefore differ in raw bytes, which read as a conflict.
    """
    from belegwerk_pdf2multiview.grobid_finish import _without_generated_ids

    first = (
        b'<application when="2020-01-05T13:21+0000">'
        b'<title xml:id="_pBy7jPZ" coords="1,2">Culture</title>'
    )
    second = (
        b'<application when="2020-01-26T18:46+0000">'
        b'<title xml:id="_MxMnaZE" coords="1,2">Culture</title>'
    )
    other = (
        b'<application when="2020-01-05T13:21+0000">'
        b'<title xml:id="_pBy7jPZ" coords="1,2">Nature</title>'
    )

    assert first != second
    assert _without_generated_ids(first) == _without_generated_ids(second)
    assert _without_generated_ids(first) != _without_generated_ids(other)
    # A bibliographic date is not a run stamp and must survive.
    assert b'when="2019"' in _without_generated_ids(b'<date when="2019"/>')


def test_reordered_elements_are_run_noise_but_changed_content_is_not() -> None:
    """GROBID does not fix the order of some repeated elements between runs."""
    from belegwerk_pdf2multiview.grobid_finish import _same_run_output

    first = b"<funder>Cornell University</funder>\n<funder>NSF fellowship</funder>"
    reordered = b"<funder>NSF fellowship</funder>\n<funder>Cornell University</funder>"
    changed = b"<funder>Cornell University</funder>\n<funder>Wellcome Trust</funder>"
    dropped = b"<funder>Cornell University</funder>"

    assert _same_run_output(first, reordered)
    assert not _same_run_output(first, changed)
    assert not _same_run_output(first, dropped)


def test_redo_malformed_coords_selects_by_the_defect_not_by_absence(
    tmp_path: Path,
) -> None:
    """Select malformed pooled coordinates while leaving clean TEI alone."""
    store = tmp_path / "store"
    pool = tmp_path / "pool"
    broken = _paper(store, _text_pdf(tmp_path / "broken.pdf"), route="native")
    # a second distinct source, so the two papers get different doc_ids
    clean = _paper(
        store, _text_pdf(tmp_path / "clean.pdf") + b"\n% other", route="native"
    )

    for paper, coords in (
        (broken, b'coords="1,68,64,81,37,292,80,9,85"'),
        (clean, b'coords="1,68.64,81.37,292.80,9.85"'),
    ):
        tei = (
            pool
            / sha256_file(paper / "source.pdf")
            / GROBID_RECIPE
            / "document.tei.xml"
        )
        tei.parent.mkdir(parents=True)
        tei.write_bytes(b"<TEI><title " + coords + b">t</title></TEI>")

    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="redo",
        redo_malformed_coords=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(pool,),
    )

    assert result.input_count == 1, "only the paper with unparseable coordinates"
    assert result.skipped_existing == 1
    assert _rows(result.batch_dir)[0]["paper_ref"]["paper_id"] == broken.name


def test_a_repair_resends_the_file_that_produced_the_malformed_tei(
    tmp_path: Path,
) -> None:
    """Repair the same pool key by sending the PDF that produced its malformed TEI."""
    store = tmp_path / "store"
    archive = tmp_path / "archive"
    pool = tmp_path / "pool"
    scan = _blank_scan(tmp_path / "scan.pdf")
    paper = _paper(store, scan, route="ocr", parsed="placeholder")
    sandwich = _sandwich(archive, paper, _text_pdf(tmp_path / "repaired.pdf"))
    sandwich_digest = hashlib.sha256(sandwich).hexdigest()

    # the receipt's parsed digest IS the sandwich, and the malformed TEI sits under it
    connection = sqlite3.connect(paper / "paper.sqlite")
    connection.execute("UPDATE receipt SET parsed_pdf_sha256 = ?", (sandwich_digest,))
    connection.commit()
    connection.close()
    tei = pool / sandwich_digest / GROBID_RECIPE / "document.tei.xml"
    tei.parent.mkdir(parents=True)
    tei.write_bytes(b'<TEI><title coords="1,68,64,81,37,292,80,9,85">t</title></TEI>')

    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="repair",
        redo_malformed_coords=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(pool,),
        sandwich_archive=archive,
    )

    assert result.input_count == 1
    assert result.sent_from["archive_sandwich"] == 1, "not source.pdf"
    row = _rows(result.batch_dir)[0]
    assert row["parsed_pdf"]["sha256"] == sandwich_digest, (
        "same pool key, so it replaces"
    )
