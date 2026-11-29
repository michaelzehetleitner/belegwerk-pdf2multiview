from pathlib import Path

import pymupdf

from belegwerk_pdf2multiview.pretells import (
    CONTROLLED_OCR_KEYWORD,
    _parse_controlled_pages,
    _tokenize_keywords,
    assess_and_decide,
)


def test_corruption_tell_selects_page_and_neighbour(tmp_path: Path) -> None:
    pdf = tmp_path / "tell.pdf"
    document = pymupdf.open()
    first = document.new_page()
    first.insert_textbox(
        pymupdf.Rect(72, 72, 500, 500),
        "tbe tlie " + "healthy words " * 40,
        fontsize=10,
    )
    second = document.new_page()
    second.insert_textbox(
        pymupdf.Rect(72, 72, 500, 500), "healthy native words " * 40, fontsize=10
    )
    document.save(pdf)
    document.close()

    decisions = assess_and_decide(pdf)

    assert decisions[0].ocr
    assert "native_decision_tells" in decisions[0].reasons
    assert decisions[1].ocr
    assert decisions[1].reasons == ("neighbour_of_challenged_page",)


def test_healthy_native_page_is_not_selected(tmp_path: Path) -> None:
    pdf = tmp_path / "native.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_textbox(
        pymupdf.Rect(72, 72, 500, 500),
        "A healthy born digital paragraph " * 40,
        fontsize=10,
    )
    document.save(pdf)
    document.close()

    (decision,) = assess_and_decide(pdf)

    assert not decision.ocr
    assert decision.assessment.label == "born_digital"


def _grey_pixmap() -> pymupdf.Pixmap:
    pixmap = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 300, 400), False)
    pixmap.clear_with(200)
    return pixmap


def _scan_sandwich(path: Path, *, controlled: bool, corrupt: bool = False) -> None:
    document = pymupdf.open()
    page = document.new_page(width=300, height=400)
    page.insert_image(page.rect, pixmap=_grey_pixmap())
    text = ("A healthy checked OCR sandwich paragraph " * 20).strip()
    if corrupt:
        text = ("tbe tlie " * 60).strip()
    page.insert_textbox(pymupdf.Rect(20, 20, 280, 380), text, fontsize=9)
    if controlled:
        metadata = document.metadata
        metadata["keywords"] = f"book scan, {CONTROLLED_OCR_KEYWORD}"
        document.set_metadata(metadata)
    document.save(path)
    document.close()


def test_unmarked_scan_sandwich_is_selected(tmp_path: Path) -> None:
    pdf = tmp_path / "unmarked.pdf"
    _scan_sandwich(pdf, controlled=False)

    (decision,) = assess_and_decide(pdf)

    assert decision.assessment.scan_sandwich
    assert not decision.assessment.controlled_ocr_sandwich
    assert decision.ocr
    assert decision.mode == "redo"
    assert "scan_sandwich" in decision.reasons


def test_controlled_scan_sandwich_keeps_its_text_layer(tmp_path: Path) -> None:
    pdf = tmp_path / "controlled.pdf"
    _scan_sandwich(pdf, controlled=True)

    (decision,) = assess_and_decide(pdf)

    assert decision.assessment.scan_sandwich
    assert decision.assessment.controlled_ocr_sandwich
    assert not decision.ocr
    assert decision.mode is None
    assert decision.reasons == ()


def test_controlled_marker_does_not_hide_independent_corruption(
    tmp_path: Path,
) -> None:
    pdf = tmp_path / "controlled-but-corrupt.pdf"
    _scan_sandwich(pdf, controlled=True, corrupt=True)

    (decision,) = assess_and_decide(pdf)

    assert decision.assessment.controlled_ocr_sandwich
    assert decision.ocr
    assert "native_decision_tells" in decision.reasons
    assert "scan_sandwich" not in decision.reasons


def test_tokeniser_keeps_the_pages_token_intact_despite_its_commas() -> None:
    tokens, pages_value, error = _tokenize_keywords(
        "foo, belegwerk-controlled-ocr-v1, belegwerk-controlled-pages=1-3,5, bar"
    )

    assert CONTROLLED_OCR_KEYWORD in tokens
    assert "foo" in tokens
    assert "bar" in tokens
    assert pages_value == "1-3,5"
    assert error is None

    pages, parse_error = _parse_controlled_pages(pages_value, page_count=12)

    assert parse_error is None
    assert pages == frozenset({1, 2, 3, 5})


def test_tokeniser_recovers_the_pages_token_despite_bare_commas() -> None:
    """The PDF keywords convention joins entries with bare commas.

    A split on ',' alone would tear "belegwerk-controlled-pages=1-3,5"
    apart into pieces that do not start with the prefix, losing the value
    (and over-trusting every page). The regex recovers it directly.
    """
    tokens, pages_value, error = _tokenize_keywords(
        f"{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages=1-3,5"
    )

    assert CONTROLLED_OCR_KEYWORD in tokens
    assert pages_value == "1-3,5"
    assert error is None


def test_tokeniser_recovers_the_pages_token_with_semicolons() -> None:
    tokens, pages_value, error = _tokenize_keywords(
        f"{CONTROLLED_OCR_KEYWORD};belegwerk-controlled-pages=1-3,5"
    )

    assert CONTROLLED_OCR_KEYWORD in tokens
    assert pages_value == "1-3,5"
    assert error is None


def test_tokeniser_recovers_the_pages_token_with_spaces() -> None:
    tokens, pages_value, error = _tokenize_keywords(
        f"{CONTROLLED_OCR_KEYWORD} belegwerk-controlled-pages=1-3,5"
    )

    assert CONTROLLED_OCR_KEYWORD in tokens
    assert pages_value == "1-3,5"
    assert error is None


def test_pages_token_recovered_at_start_middle_and_end_of_string() -> None:
    start = _tokenize_keywords(
        f"belegwerk-controlled-pages=1-3,{CONTROLLED_OCR_KEYWORD},bar"
    )
    middle = _tokenize_keywords(
        f"foo,belegwerk-controlled-pages=1-3,{CONTROLLED_OCR_KEYWORD},bar"
    )
    end = _tokenize_keywords(
        f"foo,{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages=1-3"
    )

    assert start[1] == middle[1] == end[1] == "1-3"
    assert start[2] is None and middle[2] is None and end[2] is None


def test_pages_token_value_stops_before_a_trailing_list_separator() -> None:
    tokens, pages_value, error = _tokenize_keywords(
        f"{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages=1-2,"
    )

    assert pages_value == "1-2"
    assert error is None


def test_empty_pages_value_names_no_page_and_is_not_an_error() -> None:
    tokens, pages_value, error = _tokenize_keywords(
        f"{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages="
    )

    assert CONTROLLED_OCR_KEYWORD in tokens
    assert pages_value == ""
    assert error is None


def test_tokeniser_flags_conflicting_pages_tokens() -> None:
    tokens, pages_value, error = _tokenize_keywords(
        f"{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages=1-2;"
        "belegwerk-controlled-pages=3-4"
    )

    assert pages_value is None
    assert error is not None


def test_malformed_controlled_pages_token_fails_closed() -> None:
    pages, error = _parse_controlled_pages("3-1", page_count=10)
    assert pages is None
    assert error is not None

    pages, error = _parse_controlled_pages("0", page_count=10)
    assert pages is None
    assert error is not None

    pages, error = _parse_controlled_pages("99", page_count=10)
    assert pages is None
    assert error is not None

    pages, error = _parse_controlled_pages("abc", page_count=10)
    assert pages is None
    assert error is not None


def _scan_sandwich_book(path: Path, *, keywords: str, page_count: int) -> None:
    document = pymupdf.open()
    for _ in range(page_count):
        page = document.new_page(width=300, height=400)
        page.insert_image(page.rect, pixmap=_grey_pixmap())
        text = ("A healthy checked OCR sandwich paragraph " * 20).strip()
        page.insert_textbox(pymupdf.Rect(20, 20, 280, 380), text, fontsize=9)
    metadata = document.metadata
    metadata["keywords"] = keywords
    document.set_metadata(metadata)
    document.save(path)
    document.close()


def test_pages_token_controls_only_the_listed_pages(tmp_path: Path) -> None:
    pdf = tmp_path / "book.pdf"
    _scan_sandwich_book(
        pdf,
        keywords=f"{CONTROLLED_OCR_KEYWORD}, belegwerk-controlled-pages=1-2,4",
        page_count=4,
    )

    decisions = assess_and_decide(pdf)

    assert decisions[0].assessment.controlled_ocr_sandwich
    assert not decisions[0].ocr
    assert decisions[1].assessment.controlled_ocr_sandwich
    assert not decisions[1].ocr
    assert not decisions[2].assessment.controlled_ocr_sandwich
    assert decisions[2].ocr
    assert "scan_sandwich" in decisions[2].reasons
    assert decisions[3].assessment.controlled_ocr_sandwich
    assert not decisions[3].ocr
    for decision in decisions:
        assert decision.assessment.controlled_pages_error is None


def test_malformed_pages_token_on_a_document_fails_closed_and_is_reported(
    tmp_path: Path,
) -> None:
    pdf = tmp_path / "malformed.pdf"
    _scan_sandwich_book(
        pdf,
        keywords=f"{CONTROLLED_OCR_KEYWORD}, belegwerk-controlled-pages=1-3,99",
        page_count=3,
    )

    decisions = assess_and_decide(pdf)

    for decision in decisions:
        assert not decision.assessment.controlled_ocr_sandwich
        assert decision.ocr
        assert "scan_sandwich" in decision.reasons
        assert decision.assessment.controlled_pages_error is not None


def test_bare_comma_keywords_string_still_recovers_the_pages_scope(
    tmp_path: Path,
) -> None:
    """Regression: the writer's ", " workaround must not be load-bearing.

    "belegwerk-controlled-ocr-v1,belegwerk-controlled-pages=1-3,5" is the
    bare PDF keywords convention. Before the fix, the whole string tokenised
    as one comma-separated run, the pages value was lost, and every page
    was silently treated as controlled.
    """
    pdf = tmp_path / "book.pdf"
    _scan_sandwich_book(
        pdf,
        keywords=f"{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages=1-3,5",
        page_count=6,
    )

    decisions = assess_and_decide(pdf)

    for index in (0, 1, 2, 4):  # pages 1, 2, 3, 5
        assert decisions[index].assessment.controlled_ocr_sandwich
        assert not decisions[index].ocr
    for index in (3, 5):  # pages 4, 6
        assert not decisions[index].assessment.controlled_ocr_sandwich
        assert decisions[index].ocr
        assert "scan_sandwich" in decisions[index].reasons
    for decision in decisions:
        assert decision.assessment.controlled_pages_error is None


def test_empty_pages_value_controls_no_page_without_being_malformed(
    tmp_path: Path,
) -> None:
    pdf = tmp_path / "book.pdf"
    _scan_sandwich_book(
        pdf,
        keywords=f"{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages=",
        page_count=2,
    )

    decisions = assess_and_decide(pdf)

    for decision in decisions:
        assert not decision.assessment.controlled_ocr_sandwich
        assert decision.ocr
        assert "scan_sandwich" in decision.reasons
        assert decision.assessment.controlled_pages_error is None


def test_conflicting_pages_tokens_fail_closed(tmp_path: Path) -> None:
    pdf = tmp_path / "book.pdf"
    _scan_sandwich_book(
        pdf,
        keywords=(
            f"{CONTROLLED_OCR_KEYWORD},belegwerk-controlled-pages=1-2;"
            "belegwerk-controlled-pages=3-4"
        ),
        page_count=4,
    )

    decisions = assess_and_decide(pdf)

    for decision in decisions:
        assert not decision.assessment.controlled_ocr_sandwich
        assert decision.ocr
        assert "scan_sandwich" in decision.reasons
        assert decision.assessment.controlled_pages_error is not None


def test_pages_token_selecting_a_page_does_not_hide_independent_corruption(
    tmp_path: Path,
) -> None:
    pdf = tmp_path / "listed-but-corrupt.pdf"
    document = pymupdf.open()
    for index in range(2):
        page = document.new_page(width=300, height=400)
        page.insert_image(page.rect, pixmap=_grey_pixmap())
        text = ("A healthy checked OCR sandwich paragraph " * 20).strip()
        if index == 0:
            text = ("tbe tlie " * 60).strip()
        page.insert_textbox(pymupdf.Rect(20, 20, 280, 380), text, fontsize=9)
    metadata = document.metadata
    metadata["keywords"] = f"{CONTROLLED_OCR_KEYWORD}, belegwerk-controlled-pages=1-2"
    document.set_metadata(metadata)
    document.save(pdf)
    document.close()

    decisions = assess_and_decide(pdf)

    assert decisions[0].assessment.controlled_ocr_sandwich
    assert decisions[0].ocr
    assert "native_decision_tells" in decisions[0].reasons
    assert "scan_sandwich" not in decisions[0].reasons


def test_a_page_whose_only_text_is_furniture_is_routed_to_ocr(tmp_path: Path) -> None:
    """Route an inset image to OCR when only page furniture supplies text.

    A page with no image is left alone so blank pages do not all become OCR jobs."""
    document = pymupdf.open()

    # Furniture only, but enough of it to clear MEANINGFUL_TEXT_CHARS and be labelled
    # born_digital — which covers the text-starved routing regression.
    starved = document.new_page(width=420, height=595)
    starved.insert_text((40, 30), "Sechster Teil: Erfundenes Experiment", fontsize=8)
    starved.insert_text((40, 566), "666", fontsize=8)
    starved.insert_text((40, 574), "https://example.test/fictional-demo", fontsize=6)
    starved.insert_text(
        (40, 582), "Generiert fuer eine erfundene Beispielbibliothek", fontsize=6
    )
    starved.insert_text(
        (40, 590),
        "Dies ist ein erfundener Hinweis fuer die Beispielbibliothek",
        fontsize=6,
    )
    starved.insert_image(pymupdf.Rect(50, 60, 370, 520), pixmap=_grey_pixmap())

    # An invented blank verso: a folio and a DOI watermark, no image. Its ~200
    # characters clear MEANINGFUL_TEXT_CHARS, so it is not "empty" either.
    blank = document.new_page(width=420, height=595)
    blank.insert_text((40, 570), "667", fontsize=8)
    blank.insert_text((40, 580), "https://example.test/fictional-demo " * 4, fontsize=6)
    blank.insert_text(
        (40, 588), "Generiert fuer eine Beispielbibliothek " * 3, fontsize=6
    )

    full = document.new_page(width=420, height=595)
    for line in range(40):
        full.insert_text((40, 40 + line * 13), "Sachtext " * 9, fontsize=9)
    full.insert_image(pymupdf.Rect(50, 60, 370, 200), pixmap=_grey_pixmap())

    path = tmp_path / "mixed.pdf"
    document.save(path)
    document.close()

    decisions = assess_and_decide(path)

    assert decisions[0].ocr, "an inset figure with only furniture must be OCR'd"
    assert decisions[0].mode == "force"
    assert "text_starved_with_image" in decisions[0].reasons
    assert not decisions[1].ocr, "a blank verso carries no image and must be left alone"
    assert "text_starved_with_image" not in decisions[1].reasons
    assert "text_starved_with_image" not in decisions[2].reasons
