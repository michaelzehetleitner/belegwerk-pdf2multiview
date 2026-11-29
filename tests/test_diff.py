from pathlib import Path

from belegwerk_pdf2multiview.cli import diff_papers
from belegwerk_pdf2multiview.writer import publish_paper

from .helpers import assembly, quality, synthetic_pdf


def test_diff_reports_tiny_synthetic_pdf(tmp_path: Path) -> None:
    pdf = tmp_path / "source.pdf"
    synthetic_pdf(pdf)
    long_text = "A measured synthetic paragraph. " * 200
    reference = publish_paper(
        tmp_path / "reference",
        pdf,
        pdf,
        assembly(long_text),
        route="native",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
    )
    current = publish_paper(
        tmp_path / "current",
        pdf,
        pdf,
        assembly(long_text.replace("measured", "observed", 1)),
        route="native",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
    )

    report = diff_papers(current.paper_dir, reference.paper_dir)

    assert report.passed
    assert report.text_similarity > 0.99
    assert report.page_count == report.reference_page_count == 1
