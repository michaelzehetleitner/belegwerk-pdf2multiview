"""Folder intake and the receipt's source columns (Contracts A §A.3, D §D.1).

Every PDF here is invented; OCR, docling and word extraction are stubbed so that
`ingest_one` runs its real write, receipt and validation path in milliseconds.
"""

import json
import shutil
import sqlite3
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pymupdf
import pytest

from belegwerk_pdf2multiview import batch, cli
from belegwerk_pdf2multiview.batch import run_folder
from belegwerk_pdf2multiview.cli import ingest_one, ingest_recipe, main
from belegwerk_pdf2multiview.folder import (
    FolderError,
    find_folder_pdfs,
    read_source_location,
    source_location,
)
from belegwerk_pdf2multiview.validate import validate_paper_dir
from belegwerk_pdf2multiview.writer import (
    document_id,
    publish_paper,
    recipe_config_digest,
)

from .helpers import assembly, quality

# What main computed for ("deu",) without OCR before the amendment (head aa7bfc7).
RECIPE_DIGEST_DEU = "ed5111e8fce3272a7a4ab196a0895c134b3ce29730f23bb3190848146084dbef"


def _pdf(path: Path, text: str = "Invented document") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    document.new_page(width=300, height=400).insert_text((30, 50), text)
    document.save(path)
    document.close()
    return path


def _receipt(paper_dir: Path) -> dict[str, Any]:
    connection = sqlite3.connect(paper_dir / "paper.sqlite")
    connection.row_factory = sqlite3.Row
    try:
        return dict(connection.execute("SELECT * FROM receipt").fetchone())
    finally:
        connection.close()


@pytest.fixture
def stub_stages(monkeypatch: pytest.MonkeyPatch) -> None:
    page = SimpleNamespace(page_index=0, ocr=False, as_receipt=lambda: {"ocr": False})

    def working_pdf(pdf: Path, target: Path, *_args: Any, **_kwargs: Any) -> Any:
        shutil.copyfile(pdf, target)
        return SimpleNamespace(
            invocations=(), failed_pages=(), failures=(), seconds=0.0, as_receipt=dict
        )

    docling = SimpleNamespace(
        document={}, page_texts=(), model_load_seconds=0.0, conversion_seconds=0.0
    )
    monkeypatch.setattr(cli, "assess_and_decide", lambda _pdf: (page,))
    monkeypatch.setattr(cli, "build_working_pdf", working_pdf)
    monkeypatch.setattr(cli, "run_docling", lambda *_args: docling)
    monkeypatch.setattr(cli, "extract_words", lambda _pdf: ())
    monkeypatch.setattr(cli, "page_frames", lambda *_args: ())
    monkeypatch.setattr(cli, "assemble", lambda *_args: assembly())
    monkeypatch.setattr(cli, "_engine_versions", lambda: {"test": "1"})


def _ingest(pdf: Path, store: Path, **kwargs: Any) -> dict[str, Any]:
    return ingest_one(pdf, store, ocr_languages=("deu",), emit_report=False, **kwargs)


def test_receipt_keeps_name_and_folder_and_the_recipe_digest(
    tmp_path: Path, stub_stages: None
) -> None:
    root = tmp_path / "intake"
    # macOS may hand names over decomposed (NFD); the receipt stores them NFC.
    name = unicodedata.normalize("NFD", "Bescheid Prüfung.pdf")
    folder = unicodedata.normalize("NFD", "Akten Gebühren")
    in_folder = _ingest(
        _pdf(root / folder / "2025" / name), tmp_path / "a", source_root=root
    )
    at_root = _ingest(
        _pdf(root / "Brief.pdf", "other"), tmp_path / "a", source_root=root
    )
    single = _ingest(_pdf(tmp_path / "Einzeln.pdf", "third"), tmp_path / "b")

    folder_receipt = _receipt(Path(in_folder["paper_dir"]))
    assert folder_receipt["source_name"] == "Bescheid Prüfung.pdf"
    assert folder_receipt["source_folder"] == "Akten Gebühren/2025"
    assert folder_receipt["source_root"] == str(root.resolve())
    assert read_source_location(Path(at_root["paper_dir"])) == (
        "Brief.pdf",
        "",
        str(root.resolve()),
    )
    assert read_source_location(Path(single["paper_dir"])) == (
        "Einzeln.pdf",
        None,
        None,
    )
    for report in (in_folder, at_root, single):
        receipt = _receipt(Path(report["paper_dir"]))
        assert receipt["recipe_version"] == "ingest-v1"
        assert receipt["recipe_config_digest"] == RECIPE_DIGEST_DEU
    assert recipe_config_digest(ingest_recipe(("deu",), ())) == RECIPE_DIGEST_DEU


def test_a_document_keeps_the_name_of_its_first_ingestion(
    tmp_path: Path, stub_stages: None
) -> None:
    root, store = tmp_path / "intake", tmp_path / "store"
    first = _pdf(root / "sub" / "first.pdf")
    renamed = root / "elsewhere" / "renamed.pdf"
    renamed.parent.mkdir()
    shutil.copyfile(first, renamed)

    paper = Path(_ingest(first, store, source_root=root)["paper_dir"])
    assert _ingest(renamed, store, source_root=root)["skipped"] is True
    assert _ingest(renamed, store, replace=True)["skipped"] is False

    assert read_source_location(paper) == ("first.pdf", "sub", str(root.resolve()))


def test_receipts_without_the_columns_still_validate(tmp_path: Path) -> None:
    def published(store: Path, **source: str) -> Path:
        pdf = _pdf(tmp_path / f"{store.name}.pdf", store.name)
        return publish_paper(
            store,
            pdf,
            pdf,
            assembly(),
            route="native",
            recipe_config={"test": True},
            engine_versions={"test": "1"},
            quality_verdicts=quality(),
            docling_document=None,
            **source,
        ).paper_dir

    old = published(tmp_path / "old")
    with sqlite3.connect(old / "paper.sqlite") as connection:
        connection.execute("ALTER TABLE receipt DROP COLUMN source_name")
        connection.execute("ALTER TABLE receipt DROP COLUMN source_folder")
        connection.execute("ALTER TABLE receipt DROP COLUMN source_root")
    connection.close()
    assert "source_name" not in _receipt(old)
    assert validate_paper_dir(old)["doc_id"] == old.name
    assert read_source_location(old) == (None, None, None)

    for number, (update, message) in enumerate(
        (
            ("source_name = x'00'", "source_name must be text or null"),
            ("source_folder = '/x'", "source_folder must be relative"),
            ("source_root = 'intake'", "source_root must be an absolute path"),
        )
    ):
        paper = published(tmp_path / f"bad{number}", source_name="a.pdf")
        with sqlite3.connect(paper / "paper.sqlite") as connection:
            connection.execute(f"UPDATE receipt SET {update}")
        connection.close()
        with pytest.raises(ValueError, match=message):
            validate_paper_dir(paper)


def test_the_folder_walk_order_and_what_it_skips(tmp_path: Path) -> None:
    root = tmp_path / "intake"
    for relative in (
        "b.PDF",
        "a.pdf",
        "sub/deeper/d.pdf",
        "sub/c.pdf",
        ".versteckt.pdf",
        ".git/e.pdf",
        "notiz.txt",
        "store/documents/zot_0000/source.pdf",
    ):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(b"%PDF-1.4\n")
    (root / "store" / "store-format.json").write_text("{}", encoding="utf-8")

    found = [path.relative_to(root).as_posix() for path in find_folder_pdfs(root)]

    assert found == ["a.pdf", "b.PDF", "sub/c.pdf", "sub/deeper/d.pdf"]
    assert source_location(root / "a.pdf", root) == ("a.pdf", "")
    assert source_location(root / "sub/deeper/d.pdf", root) == ("d.pdf", "sub/deeper")
    with pytest.raises(ValueError, match="not inside the intake root"):
        source_location(tmp_path / "outside.pdf", root)
    with pytest.raises(FolderError, match="is not a folder"):
        find_folder_pdfs(root / "a.pdf")


def test_a_second_intake_reports_changed_and_missing_files(
    tmp_path: Path, stub_stages: None
) -> None:
    root, store = tmp_path / "intake", tmp_path / "store"
    changed = _pdf(root / "a.pdf", "first version")
    _pdf(root / "sub" / "b.pdf", "unchanged")
    gone = _pdf(root / "c.pdf", "to be removed")
    for pdf in find_folder_pdfs(root):  # the first intake, in this process
        _ingest(pdf, store, source_root=root)
    old_changed, old_gone = document_id(changed), document_id(gone)

    _pdf(changed, "second version")
    gone.unlink()
    # The new version is already in the store (from a single-file ingestion, which
    # takes no part in folder intakes), so the real worker pool below only hashes.
    copy = tmp_path / "copy.pdf"
    shutil.copyfile(changed, copy)
    _ingest(copy, store)

    summary = run_folder(root, store, ocr_languages=("deu",), workers=1, limit=1)

    assert summary["succeeded"] == 1
    assert summary["changed_since_intake"] == [
        {"path": "a.pdf", "old_doc_id": old_changed, "new_doc_id": document_id(changed)}
    ]
    # sub/b.pdf lies beyond --limit but is still in the folder, so it is not missing.
    assert summary["missing_from_folder"] == [{"path": "c.pdf", "old_doc_id": old_gone}]
    assert (store / "documents" / old_changed).is_dir()
    assert (store / "documents" / old_gone).is_dir()
    rows = [
        json.loads(line)
        for line in Path(summary["run_log"]).read_text(encoding="utf-8").splitlines()
    ]
    assert [row.get("kind") for row in rows] == [
        None,
        "changed_since_intake",
        "missing_from_folder",
    ]
    assert rows[0]["source_root"] == str(root)
    assert rows[0]["report"]["skipped"] is True
    assert rows[2] == {
        "kind": "missing_from_folder",
        **summary["missing_from_folder"][0],
    }


def test_several_roots_share_a_store_without_false_reports(
    tmp_path: Path, stub_stages: None
) -> None:
    store = tmp_path / "store"
    first, second = tmp_path / "Mandant A", tmp_path / "Mandant B"
    _pdf(first / "a.pdf", "first root")
    _pdf(second / "a.pdf", "second root, same relative path")
    _pdf(second / "nur-b.pdf", "only in the second root")
    for root in (first, second):  # both intakes, in this process
        for pdf in find_folder_pdfs(root):
            _ingest(pdf, store, source_root=root)

    # The real pool below only hashes: every file of the first root is in the store.
    summary = run_folder(first, store, ocr_languages=("deu",), workers=1)

    assert summary["succeeded"] == 1
    assert summary["changed_since_intake"] == []
    assert summary["missing_from_folder"] == []


def test_the_folder_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invented_profile: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, Any] = {}

    def record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs, args=args)
        return {}

    original = batch.run_folder
    monkeypatch.setattr(batch, "run_folder", record)
    assert main(["folder", "intake", "--limit", "3"]) == 0
    assert seen["args"] == (
        Path("intake"),
        invented_profile / "library/stores/invented-store",
    )
    assert (seen["limit"], seen["workers"], seen["ocr_languages"]) == (3, 1, ("eng",))
    with pytest.raises(SystemExit):
        main(["folder", "intake", "--limit", "0"])

    monkeypatch.setattr(batch, "run_folder", original)
    (tmp_path / "empty").mkdir()
    assert main(["folder", str(tmp_path / "empty"), "--out", str(tmp_path / "s")]) == 2
    assert "no PDF files under" in capsys.readouterr().err
