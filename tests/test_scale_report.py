import json
import sqlite3
from dataclasses import replace
from pathlib import Path

from belegwerk_pdf2multiview.cli import DiffReport
from belegwerk_pdf2multiview.scale_report import (
    build_scale_report,
    scale_report_json,
    write_scale_report,
)


def _reference_paper(path: Path, route: str) -> None:
    path.mkdir(parents=True)
    connection = sqlite3.connect(path / "paper.sqlite")
    try:
        connection.execute("CREATE TABLE receipt(route TEXT NOT NULL)")
        connection.execute("INSERT INTO receipt(route) VALUES (?)", (route,))
        connection.commit()
    finally:
        connection.close()


def _diff_report(paper: Path, reference: Path) -> DiffReport:
    return DiffReport(
        paper=str(paper),
        reference=str(reference),
        route="native",
        reference_route="native",
        text_similarity=0.99,
        role_coverage=0.9,
        reference_role_coverage=0.88,
        role_coverage_delta_points=2.0,
        heading_count=3,
        reference_heading_count=3,
        reference_heading_count_all_sources=3,
        table_count=1,
        reference_table_count=1,
        page_count=2,
        reference_page_count=2,
        largest_differences=(),
        breaches=(),
        passed=True,
    )


def test_scale_report_maps_gates_and_aggregates(tmp_path: Path, monkeypatch) -> None:
    reference_one = tmp_path / "references" / "zot_one"
    reference_two = tmp_path / "references" / "zot_two"
    _reference_paper(reference_one, "ocr")
    _reference_paper(reference_two, "native")
    (reference_one / "source.pdf").touch()
    (reference_two / "source.pdf").touch()
    manifest = tmp_path / "batch.tsv"
    manifest.write_text(
        "pdf_path\titem_key\tattachment_key\n"
        f"{reference_one / 'source.pdf'}\tITEM1\tATT1\n"
        f"{reference_two / 'source.pdf'}\tITEM2\tATT2\n",
        encoding="utf-8",
    )
    paper_one = tmp_path / "out" / "documents" / "zot_one"
    paper_two = tmp_path / "out" / "documents" / "zot_two"
    rows = [
        {
            "input_index": 0,
            "status": "success",
            "elapsed_seconds": 5.1,
            "report": {
                "doc_id": "zot_one",
                "paper_dir": str(paper_one),
                "route": "native",
                "page_count": 2,
                "ocr_pages": [],
                "timings_seconds": {"pretells": 0.1, "docling": 3.0, "total": 5.0},
            },
        },
        {
            "input_index": 1,
            "status": "success",
            "elapsed_seconds": 7.2,
            "report": {
                "doc_id": "zot_two",
                "paper_dir": str(paper_two),
                "route": "ocr",
                "page_count": 2,
                "ocr_pages": [2],
                "timings_seconds": {"pretells": 0.2, "docling": 4.0, "total": 7.0},
            },
        },
    ]
    run_log = tmp_path / "run.jsonl"
    run_log.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    reports = {
        paper_one: _diff_report(paper_one, reference_one),
        paper_two: replace(_diff_report(paper_two, reference_two), route="ocr"),
    }
    monkeypatch.setattr(
        "belegwerk_pdf2multiview.scale_report.diff_papers",
        lambda paper, _reference: reports[paper],
    )

    report = build_scale_report(manifest, run_log, wall_seconds=8.0)

    assert [paper["gate_decision"] for paper in report["papers"]] == [
        "released_to_native",
        "promoted_to_ocr",
    ]
    assert report["papers"][1]["ocr_pages"] == [2]
    assert report["papers"][0]["differential"]["text_similarity"] == 0.99
    assert report["aggregate"]["pages"] == 4
    assert report["aggregate"]["wall_seconds_per_page"] == 2.0
    assert report["aggregate"]["stage_totals_seconds"]["docling"] == 7.0
    assert report["aggregate"]["legacy_ocr_released_to_native"] == 1

    output = tmp_path / "reports" / "scale.json"
    write_scale_report(output, report)
    assert json.loads(output.read_text(encoding="utf-8")) == report
    assert json.loads(scale_report_json(report, pretty=False)) == report


def test_scale_report_keeps_failures_as_rows(tmp_path: Path) -> None:
    manifest = tmp_path / "batch.tsv"
    manifest.write_text(
        "pdf_path\titem_key\tattachment_key\nmissing.pdf\tITEM\tATT\n",
        encoding="utf-8",
    )
    run_log = tmp_path / "run.jsonl"
    run_log.write_text(
        json.dumps(
            {
                "input_index": 0,
                "status": "failure",
                "error_type": "FileNotFoundError",
                "error": "missing",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    report = build_scale_report(manifest, run_log)

    assert report["aggregate"]["failed"] == 1
    assert report["papers"][0]["error_type"] == "FileNotFoundError"
