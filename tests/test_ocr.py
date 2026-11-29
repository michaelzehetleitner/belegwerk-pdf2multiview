import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from belegwerk_pdf2multiview import ocr
from belegwerk_pdf2multiview.batch import _ocr_warning
from belegwerk_pdf2multiview.cli import _page_verdicts
from belegwerk_pdf2multiview.ocr import build_working_pdf
from belegwerk_pdf2multiview.pretells import PageAssessment, PageDecision

SOURCE_BYTES = b"%PDF-1.7 the publisher's own text layer"


def _decision(page_index: int, *, ocr_wanted: bool, mode: str | None) -> PageDecision:
    assessment = PageAssessment(
        page_index=page_index,
        label="born_digital",
        native_text="native text",
        native_decision_tells=0,
        structurally_ambiguous=False,
        scan_sandwich=False,
        image_only=False,
        broken_character_map=False,
        unmapped_glyphs=0,
        char_count=500,
        token_count=80,
        letter_share=0.9,
        text_density=0.5,
        font_types=("Type1",),
        full_page_image_count=0,
    )
    reasons = ("native_decision_tells",) if ocr_wanted else ()
    return PageDecision(page_index, ocr_wanted, mode, reasons, assessment)


def _stub_run(
    outcomes: dict[str, tuple[int, bytes | None]],
    calls: list[list[str]],
    *,
    stderr: bytes = b"ocrmypdf: the generated PDF is INVALID",
) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        mode = "force" if "--force-ocr" in command else "redo"
        returncode, payload = outcomes[mode]
        if payload is not None:
            Path(command[-1]).write_bytes(payload)
        return subprocess.CompletedProcess(
            command, returncode, stdout=b"ocrmypdf stdout\n", stderr=stderr
        )

    return run


def _stub_overlay(
    _working_pdf: Path, ocr_pdf: Path, _pages: tuple[int, ...], output: Path
) -> None:
    shutil.copy2(ocr_pdf, output)
    return None


@pytest.fixture
def source_pdf(tmp_path: Path) -> Path:
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(SOURCE_BYTES)
    return pdf


def test_all_invocations_succeed_unchanged(
    tmp_path: Path, source_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        ocr.subprocess,
        "run",
        _stub_run({"force": (0, b"%PDF-forced"), "redo": (0, b"%PDF-redone")}, calls),
    )
    monkeypatch.setattr(ocr, "_overlay_force_text", _stub_overlay)
    decisions = (
        _decision(0, ocr_wanted=True, mode="force"),
        _decision(1, ocr_wanted=True, mode="redo"),
        _decision(2, ocr_wanted=False, mode=None),
    )

    result = build_working_pdf(
        source_pdf, tmp_path / "work" / "working.pdf", decisions, languages=("eng",)
    )

    assert result.working_pdf.read_bytes() == b"%PDF-redone"
    assert result.invocations == (("force", (0,)), ("redo", (1,)))
    assert result.requested == result.invocations
    assert result.failures == ()
    assert result.failed_pages == ()
    assert result.enhanced_pages == (0, 1)
    assert result.flagged_pages == (0, 1)
    assert result.page_count == 3
    assert [call[call.index("--pages") + 1] for call in calls] == ["1", "2"]


@pytest.mark.parametrize(
    ("languages", "argument"),
    [(("eng", "deu"), "eng+deu"), (("fra",), "fra"), (("ita", "spa"), "ita+spa")],
)
def test_tesseract_is_given_the_profiles_languages(
    tmp_path: Path,
    source_pdf: Path,
    monkeypatch: pytest.MonkeyPatch,
    languages: tuple[str, ...],
    argument: str,
) -> None:
    """English and German language settings preserve the established OCR invocation."""
    calls: list[list[str]] = []
    monkeypatch.setattr(ocr.subprocess, "run", _stub_run({"redo": (0, None)}, calls))
    decisions = (_decision(0, ocr_wanted=True, mode="redo"),)

    build_working_pdf(source_pdf, tmp_path / "w.pdf", decisions, languages=languages)

    assert calls[0][calls[0].index("-l") + 1] == argument


def test_failed_invocation_keeps_the_source_copy(
    tmp_path: Path, source_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ocr.subprocess,
        "run",
        _stub_run({"redo": (8, b"%PDF-broken")}, []),
    )
    decisions = (
        _decision(0, ocr_wanted=True, mode="redo"),
        _decision(1, ocr_wanted=False, mode=None),
    )

    result = build_working_pdf(
        source_pdf, tmp_path / "work" / "working.pdf", decisions, languages=("eng",)
    )

    assert result.working_pdf.read_bytes() == SOURCE_BYTES
    assert result.invocations == ()
    assert result.requested == (("redo", (0,)),)
    assert result.enhanced_pages == ()
    assert result.failed_pages == (0,)
    (failure,) = result.failures
    assert failure.mode == "redo"
    assert failure.pages == (0,)
    assert failure.returncode == 8
    assert failure.reason == "ocrmypdf_exit_status"
    assert "the generated PDF is INVALID" in failure.output_tail


def test_mixed_invocations_keep_the_successful_enhancement(
    tmp_path: Path, source_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ocr.subprocess,
        "run",
        _stub_run({"force": (0, b"%PDF-forced"), "redo": (2, None)}, []),
    )
    monkeypatch.setattr(ocr, "_overlay_force_text", _stub_overlay)
    decisions = (
        _decision(0, ocr_wanted=True, mode="force"),
        _decision(1, ocr_wanted=True, mode="redo"),
    )

    result = build_working_pdf(
        source_pdf, tmp_path / "work" / "working.pdf", decisions, languages=("eng",)
    )

    assert result.working_pdf.read_bytes() == b"%PDF-forced"
    assert result.invocations == (("force", (0,)),)
    assert result.requested == (("force", (0,)), ("redo", (1,)))
    assert result.enhanced_pages == (0,)
    assert result.failed_pages == (1,)
    assert [failure.mode for failure in result.failures] == ["redo"]


def test_force_overlay_preserves_the_visible_image_and_replaces_old_ocr(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    recognised = tmp_path / "recognised.pdf"
    output = tmp_path / "output.pdf"

    with pymupdf.open() as document:
        page = document.new_page(width=200, height=300)
        image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 30), False)
        image.clear_with(0xD02030)
        page.insert_image(page.rect, pixmap=image)
        page.insert_text((20, 40), "old OCR", render_mode=3)
        document.save(source)

    with pymupdf.open() as document:
        page = document.new_page(width=200, height=300)
        image = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 20, 30), False)
        image.clear_with(128)
        page.insert_image(page.rect, pixmap=image)
        page.insert_text((20, 40), "new OCR", render_mode=3)
        document.save(recognised)

    assert ocr._overlay_force_text(source, recognised, (0,), output) is None
    with pymupdf.open(source) as original, pymupdf.open(output) as result:
        original_image = original.extract_image(original[0].get_images()[0][0])["image"]
        result_images = [
            result.extract_image(item[0])["image"]
            for item in result[0].get_images(full=True)
            if item[2:4] == (20, 30)
        ]
        assert result_images == [original_image]
        assert original[0].get_pixmap().samples == result[0].get_pixmap().samples
        assert "new OCR" in result[0].get_text()
        assert "old OCR" not in result[0].get_text()


def test_force_overlay_keeps_links_on_pages_with_old_ocr(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    recognised = tmp_path / "recognised.pdf"
    output = tmp_path / "output.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((20, 40), "old OCR", render_mode=3)
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": pymupdf.Rect(10, 10, 100, 50),
                "uri": "https://example.org",
            }
        )
        document.save(source)
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((20, 40), "new OCR", render_mode=3)
        document.save(recognised)

    assert ocr._overlay_force_text(source, recognised, (0,), output) is None
    with pymupdf.open(output) as result:
        assert len(result[0].get_links()) == 1
        assert "new OCR" in result[0].get_text()
        assert "old OCR" in result[0].get_text()


def test_missing_output_after_a_clean_exit_is_a_failure(
    tmp_path: Path, source_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ocr.subprocess, "run", _stub_run({"redo": (0, None)}, []))
    decisions = (_decision(0, ocr_wanted=True, mode="redo"),)

    result = build_working_pdf(
        source_pdf, tmp_path / "work" / "working.pdf", decisions, languages=("eng",)
    )

    assert result.working_pdf.read_bytes() == SOURCE_BYTES
    assert [failure.reason for failure in result.failures] == ["output_missing"]


def test_output_that_is_not_a_pdf_is_a_failure(
    tmp_path: Path, source_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ocr.subprocess, "run", _stub_run({"redo": (0, b"not a pdf at all")}, [])
    )
    decisions = (_decision(0, ocr_wanted=True, mode="redo"),)

    result = build_working_pdf(
        source_pdf, tmp_path / "work" / "working.pdf", decisions, languages=("eng",)
    )

    assert result.working_pdf.read_bytes() == SOURCE_BYTES
    assert [failure.reason for failure in result.failures] == ["output_not_a_pdf"]


def test_captured_output_tail_is_bounded(
    tmp_path: Path, source_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ocr.subprocess,
        "run",
        _stub_run({"redo": (1, None)}, [], stderr=b"x" * 9_000),
    )
    decisions = (_decision(0, ocr_wanted=True, mode="redo"),)

    result = build_working_pdf(
        source_pdf, tmp_path / "work" / "working.pdf", decisions, languages=("eng",)
    )

    (failure,) = result.failures
    assert len(failure.output_tail) == ocr.OUTPUT_TAIL_CHARACTERS
    assert failure.output_tail == "x" * ocr.OUTPUT_TAIL_CHARACTERS


def test_receipt_names_the_failed_pages(
    tmp_path: Path, source_pdf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ocr.subprocess,
        "run",
        _stub_run({"force": (0, b"%PDF-forced"), "redo": (8, None)}, []),
    )
    monkeypatch.setattr(ocr, "_overlay_force_text", _stub_overlay)
    decisions = (
        _decision(0, ocr_wanted=True, mode="force"),
        _decision(1, ocr_wanted=True, mode="redo"),
        _decision(2, ocr_wanted=False, mode=None),
    )

    result = build_working_pdf(
        source_pdf, tmp_path / "work" / "working.pdf", decisions, languages=("eng",)
    )
    receipt = result.as_receipt()

    assert receipt["requested"] == [
        {"mode": "force", "pages": [0]},
        {"mode": "redo", "pages": [1]},
    ]
    assert receipt["applied"] == [{"mode": "force", "pages": [0]}]
    assert receipt["pages_enhanced"] == [0]
    assert receipt["pages_kept_source_text_layer"] == [1]
    assert receipt["failed"][0]["reason"] == "ocrmypdf_exit_status"
    assert receipt["failed"][0]["returncode"] == 8

    verdicts = _page_verdicts(decisions, result)
    assert verdicts[0]["ocr_applied"] is True
    assert verdicts[1]["ocr_applied"] is False
    assert "ocr_applied" not in verdicts[2]


def test_batch_warns_about_a_degraded_success() -> None:
    row = {
        "status": "success",
        "pdf_path": "/tmp/1950 - Gibson.pdf",
        "report": {
            "route": "native",
            "ocr_pages": [3, 4],
            "ocr_failed_pages": [3, 4],
            "ocr_failures": [
                {
                    "mode": "redo",
                    "pages": [3, 4],
                    "returncode": 8,
                    "reason": "ocrmypdf_exit_status",
                }
            ],
        },
    }

    warning = _ocr_warning(row)

    assert warning is not None
    assert "OCR failed on 2 of 2 selected pages [3, 4]" in warning
    assert "route=native" in warning
    assert _ocr_warning({**row, "status": "failure"}) is None
    assert _ocr_warning({"status": "success", "report": {"route": "ocr"}}) is None
