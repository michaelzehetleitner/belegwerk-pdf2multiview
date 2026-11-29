import json
from pathlib import Path

from belegwerk_pdf2multiview.batch import _worker, read_manifest, run_batch


def test_manifest_paths_and_failure_rows(tmp_path: Path) -> None:
    manifest = tmp_path / "papers.tsv"
    manifest.write_text(
        "pdf_path\titem_key\tattachment_key\n"
        "missing-one.pdf\tITEM1\tATT1\n"
        "missing-two.pdf\t\tATT2\n",
        encoding="utf-8",
    )

    items = read_manifest(manifest)
    assert items[0].pdf_path == tmp_path / "missing-one.pdf"
    assert items[0].item_key == "ITEM1"
    assert items[0].expected_doc_id is None
    assert items[1].item_key is None

    summary = run_batch(manifest, tmp_path / "store", ocr_languages=("eng",), workers=2)

    assert summary["failed"] == 2
    rows = [
        json.loads(line)
        for line in Path(summary["run_log"]).read_text(encoding="utf-8").splitlines()
    ]
    assert [row["status"] for row in rows] == ["failure", "failure"]
    assert {row["error_type"] for row in rows} == {"FileNotFoundError"}
    assert (tmp_path / "store" / "grobid-input.txt").read_text(
        encoding="utf-8"
    ) == "doc_id\tsource_pdf\n"


def test_four_column_manifest_and_document_id_check(
    tmp_path: Path, monkeypatch
) -> None:
    manifest = tmp_path / "papers.tsv"
    manifest.write_text(
        "pdf_path\titem_key\tattachment_key\tdoc_id\n"
        "source.pdf\tITEM1\tATT1\tzot_expected\n",
        encoding="utf-8",
    )

    item = read_manifest(manifest)[0]
    assert item.expected_doc_id == "zot_expected"

    received: dict[str, object] = {}

    def fake_ingest_one(*_args: object, **kwargs: object) -> dict[str, object]:
        received.update(kwargs)
        return {"doc_id": "zot_other"}

    monkeypatch.setattr("belegwerk_pdf2multiview.cli.ingest_one", fake_ingest_one)

    row = _worker(item, tmp_path / "store", ("eng",))

    assert received["expected_doc_id"] == "zot_expected"
    assert row["status"] == "failure"
    assert row["error_type"] == "ValueError"
    assert "zot_expected" in row["error"]


def test_four_column_note_manifest_is_accepted(tmp_path: Path) -> None:
    manifest = tmp_path / "papers.tsv"
    manifest.write_text(
        "pdf_path\titem_key\tattachment_key\tnote\n"
        "source.pdf\tITEM1\tATT1\tchapter-only source\n",
        encoding="utf-8",
    )

    item = read_manifest(manifest)[0]

    assert item.expected_doc_id is None
    assert item.pdf_path == tmp_path / "source.pdf"


def test_tripwire_stops_unscheduled_papers(tmp_path: Path) -> None:
    manifest = tmp_path / "papers.tsv"
    manifest.write_text(
        "pdf_path\titem_key\tattachment_key\n"
        "missing-one.pdf\tITEM1\tATT1\n"
        "missing-two.pdf\tITEM2\tATT2\n"
        "missing-three.pdf\tITEM3\tATT3\n",
        encoding="utf-8",
    )

    summary = run_batch(
        manifest,
        tmp_path / "store",
        ocr_languages=("eng",),
        workers=2,
        max_wall_seconds=0.0,
    )

    assert summary["tripwire_triggered"] is True
    assert summary["terminated"] is False
    rows = [
        json.loads(line)
        for line in Path(summary["run_log"]).read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 3
    assert rows[2]["error_type"] == "TripwireBeforeStart"
