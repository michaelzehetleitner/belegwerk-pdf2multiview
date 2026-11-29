from pathlib import Path

import pytest

from belegwerk_pdf2multiview.validate import validate_paper_dir
from belegwerk_pdf2multiview.writer import (
    document_id,
    publish_paper,
    write_grobid_input,
)

from .helpers import assembly, quality, synthetic_pdf


def test_writer_validates_and_publishes_atomically(tmp_path: Path) -> None:
    pdf = tmp_path / "source.pdf"
    synthetic_pdf(pdf)
    store = tmp_path / "store"

    def fail_before_publish(stage: str) -> None:
        assert stage == "before_publish"
        raise RuntimeError("injected failure")

    with pytest.raises(RuntimeError, match="injected failure"):
        publish_paper(
            store,
            pdf,
            pdf,
            assembly(),
            route="native",
            recipe_config={"test": True},
            engine_versions={"test": "1"},
            quality_verdicts=quality(),
            docling_document=None,
            fault_hook=fail_before_publish,
        )
    assert not (store / "documents" / document_id(pdf)).exists()
    assert not list((store / "documents" / ".staging").iterdir())

    result = publish_paper(
        store,
        pdf,
        pdf,
        assembly(),
        route="native",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document={"name": "synthetic"},
    )
    report = validate_paper_dir(result.paper_dir)
    assert report["route"] == "native"
    assert (result.paper_dir / "observations" / "docling.json.gz").is_file()
    grobid_input = write_grobid_input(store).read_text(encoding="utf-8").splitlines()
    assert grobid_input[0] == "doc_id\tsource_pdf"
    assert grobid_input[1].startswith(f"{result.paper_dir.name}\t")
