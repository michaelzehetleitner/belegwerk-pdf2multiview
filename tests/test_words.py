from pathlib import Path

import pymupdf

from belegwerk_pdf2multiview.words import (
    EncodedToken,
    extract_words,
    pack_tokens,
    page_frames,
    unpack_tokens,
)


def test_words_round_trip_contract_encoding(tmp_path: Path) -> None:
    pdf = tmp_path / "words.pdf"
    document = pymupdf.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((30, 50), "Hello world")
    document.save(pdf)
    document.close()

    words = extract_words(pdf)
    assert [word.text for word in words] == ["Hello", "world"]
    tokens = tuple(
        EncodedToken(word.page_index, word.bbox, index * 6, len(word.text))
        for index, word in enumerate(words)
    )
    assert unpack_tokens(pack_tokens(tokens)) == tokens

    (frame,) = page_frames(pdf, pdf)
    assert frame.page_index == 0
    assert frame.source.media_box == frame.parsed.media_box
