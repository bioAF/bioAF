"""The PDF behavior contract that literature extraction and plot thumbnails keep, whatever library parses the PDF.

Every case runs the real parser or renderer on real PDF bytes built by ``tests.support.pdf_documents``; nothing is
mocked. Literature extraction must keep its result schema, metadata/DOI/date handling, the first-20-page text
boundary with ``[Page N]`` markers, and its safe fallback for empty, malformed, locked or text-less documents.
Thumbnails must be a first-page PNG at 150 DPI with the longest edge capped at 1280 pixels, or None when the
document cannot be rendered.
"""

from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from PIL import Image

from app.services.literature.extraction import extract_pdf_metadata
from app.services.thumbnail_service import ThumbnailService
from tests.support.pdf_documents import Page, black_square, build_pdf

_EMPTY_RESULT = {
    "title": None,
    "authors": [],
    "doi": None,
    "journal": None,
    "publication_date": None,
    "abstract": None,
    "full_text": None,
    "page_count": 0,
}

_ABSTRACT = (
    "Abstract: Single-cell profiling of 24 pancreatic tumours shows that subclonal populations differ in their "
    "response to TGF-beta signalling, which suggests therapeutic windows for combination targeting."
)


# -- literature extraction --


@pytest.mark.parametrize(
    "pdf_bytes",
    [b"", b"not a pdf", b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog", build_pdf()],
    ids=["empty-bytes", "not-a-pdf", "truncated", "zero-pages"],
)
def test_unreadable_or_empty_documents_return_the_empty_result(pdf_bytes):
    assert extract_pdf_metadata(pdf_bytes) == _EMPTY_RESULT


def test_a_password_locked_document_yields_no_text_or_metadata():
    result = extract_pdf_metadata(
        build_pdf(f"doi:10.5555/locked\n{_ABSTRACT}", metadata={"Title": "Locked"}, user_password="secret")
    )
    assert result["title"] is None
    assert result["authors"] == []
    assert result["doi"] is None
    assert result["abstract"] is None
    assert result["full_text"] is None


def test_an_owner_password_only_document_is_read_like_any_other():
    result = extract_pdf_metadata(
        build_pdf(
            f"doi:10.5555/Owner.Only\n{_ABSTRACT}\nIntroduction",
            metadata={"Title": "Restricted printing", "Author": "Chen, Sarah"},
            owner_password="owner",
        )
    )
    assert result["title"] == "Restricted printing"
    assert result["authors"] == [{"given": "Sarah", "family": "Chen"}]
    assert result["doi"] == "10.5555/owner.only"
    assert result["abstract"] is not None and "subclonal populations" in result["abstract"]
    assert result["full_text"].startswith("[Page 1]")
    assert result["page_count"] == 1


def test_a_document_without_metadata_still_yields_its_text():
    result = extract_pdf_metadata(build_pdf("Results without any document information."))
    assert result["title"] is None
    assert result["authors"] == []
    assert result["publication_date"] is None
    assert "Results without any document information." in result["full_text"]
    assert result["page_count"] == 1


def test_creation_date_becomes_the_publication_date():
    result = extract_pdf_metadata(build_pdf("text", metadata={"CreationDate": "D:20240512093000+02'00'"}))
    assert result["publication_date"] == date(2024, 5, 12)


@pytest.mark.parametrize("raw", ["D:20241345", "May 2024", "D:2024"])
def test_an_unusable_creation_date_is_ignored(raw):
    result = extract_pdf_metadata(build_pdf("text", metadata={"CreationDate": raw}))
    assert result["publication_date"] is None
    assert result["page_count"] == 1


def test_title_is_trimmed_and_unicode_metadata_survives():
    result = extract_pdf_metadata(
        build_pdf(
            "text", metadata={"Title": "  β-catenin signalling in µm-scale organoids  ", "Author": "Müller, Jörg"}
        )
    )
    assert result["title"] == "β-catenin signalling in µm-scale organoids"
    assert result["authors"] == [{"given": "Jörg", "family": "Müller"}]


def test_accented_and_symbol_text_survives_extraction():
    result = extract_pdf_metadata(build_pdf("Müller et al. measured 5 µg – 10 µg of café extract."))
    assert "Müller et al. measured 5 µg – 10 µg of café extract." in result["full_text"]


def test_words_typeset_with_kerning_gaps_keep_their_spaces():
    # Justified journal text often has no space characters, only gaps; the corpus paper that ruled out pdfplumber
    # (it returned "ifatrendisobserved") is this layout.
    text = "Upon completion of an experiment, if a trend is observed\nthat is not quite significant, it can tempt"
    result = extract_pdf_metadata(build_pdf(Page(text=text, kerned_spaces=True)))
    assert "Upon completion of an experiment, if a trend is observed" in result["full_text"]
    assert "that is not quite significant, it can tempt" in result["full_text"]


_MATH = Page(
    text="Genuine values: a > 0 and b = 10 > 9",
    runs=(("text", "p"), ("symbol", "0"), ("text", "x and d(z)"), ("symbol", ">"), ("text", "q(x) > 0")),
)


def test_math_symbols_from_a_font_built_in_encoding_keep_their_meaning():
    # TeX's math fonts carry glyph names (prime, latticetop) only in the embedded font's own encoding; the raw codes
    # are those of "0" and ">". Reading the codes as text would turn p′x into p0x and d(z)⊤q(x) into d(z)>q(x).
    text = extract_pdf_metadata(build_pdf(_MATH))["full_text"]
    assert "p\u2032x and d(z)\u22a4q(x) > 0" in text


def test_math_symbols_after_a_character_outside_the_bmp_keep_their_meaning():
    # U+1D465 is one Python character but two PDFium character slots; the correction must not lose its place.
    pdf = build_pdf(Page(runs=(("math_italic", "A"), ("text", " and p"), ("symbol", "0"), ("text", "x"))))
    text = extract_pdf_metadata(pdf)["full_text"]
    assert "\U0001d465 and p\u2032x" in text


_SAME_NAMED_SUBSETS = (
    ("text", "p"),
    ("symbol", "0"),
    ("text", " and genuine zero: "),
    ("symbol_mapped", "0"),
    ("text", " d(z)"),
    ("symbol", ">"),
    ("text", "q(x)"),
)


def test_a_same_named_subset_with_its_own_unicode_map_is_not_corrected():
    # Two embedded CMSY10 subsets: one has only a built-in encoding (code 48 = prime), the other maps code 48 to the
    # digit zero through /ToUnicode. Each keeps its own meaning.
    text = extract_pdf_metadata(build_pdf(Page(runs=_SAME_NAMED_SUBSETS)))["full_text"]
    assert "p\u2032 and genuine zero: 0 d(z)\u22a4q(x)" in text


def test_math_symbols_inside_a_form_xobject_keep_their_meaning():
    # The fonts are only in the Form XObject's own /Resources, not the page's.
    text = extract_pdf_metadata(build_pdf(Page(runs=_SAME_NAMED_SUBSETS, runs_in_form=True)))["full_text"]
    assert "p\u2032 and genuine zero: 0 d(z)\u22a4q(x)" in text


def test_an_unreadable_font_update_falls_back_to_the_original_pdf(monkeypatch):
    from app.services.literature import extraction

    monkeypatch.setattr(extraction, "add_unicode_maps", lambda pdf_bytes, max_pages: b"%PDF-1.4 broken")
    result = extract_pdf_metadata(build_pdf("Still readable text", metadata={"Title": "Fallback"}))
    assert result["title"] == "Fallback"
    assert "Still readable text" in result["full_text"]


def test_genuine_zeros_and_comparisons_beside_math_symbols_are_unchanged():
    text = extract_pdf_metadata(build_pdf(_MATH))["full_text"]
    assert "Genuine values: a > 0 and b = 10 > 9" in text


def test_lines_on_a_page_keep_their_order():
    result = extract_pdf_metadata(build_pdf("first line alpha\nsecond line beta\nthird line gamma"))
    text = result["full_text"]
    assert text.index("alpha") < text.index("beta") < text.index("gamma")


def test_a_hyphenated_line_break_keeps_its_hyphen_and_break():
    result = extract_pdf_metadata(build_pdf("an excess of false posi-\ntives which can\nreduce reproducibility"))
    assert "posi-\ntives which can\nreduce reproducibility" in result["full_text"]


def test_extracted_text_uses_plain_newlines_and_no_marker_characters():
    result = extract_pdf_metadata(build_pdf("line one\nline two-\nwrapped", "page two"))
    for unwanted in ("\r", "\ufffe", "\x02", "\x00"):
        assert unwanted not in result["full_text"]


def test_only_the_first_twenty_pages_are_kept_but_all_are_counted():
    pages = [f"Content unique to page number {n} here." for n in range(1, 26)]
    result = extract_pdf_metadata(build_pdf(*pages))
    text = result["full_text"]
    assert result["page_count"] == 25
    assert [f"[Page {n}]" in text for n in range(1, 21)] == [True] * 20
    assert "[Page 21]" not in text
    assert "page number 20 here" in text
    assert "page number 21 here" not in text


def test_each_page_marker_precedes_its_page_text():
    result = extract_pdf_metadata(build_pdf("alpha results", "beta results", "gamma results"))
    text = result["full_text"]
    assert text.startswith("[Page 1]")
    assert text.index("[Page 1]") < text.index("alpha") < text.index("[Page 2]") < text.index("beta")
    assert text.index("[Page 3]") < text.index("gamma")


def test_a_doi_beyond_the_first_page_is_found():
    result = extract_pdf_metadata(build_pdf("cover", "front matter", "Published as doi: 10.5555/Third.Page."))
    assert result["doi"] == "10.5555/third.page"


def test_the_first_doi_in_reading_order_wins():
    result = extract_pdf_metadata(build_pdf("doi:10.1111/first\nlater doi:10.2222/second", "doi:10.3333/third"))
    assert result["doi"] == "10.1111/first"


def test_an_abstract_spanning_lines_is_joined_into_one_paragraph():
    body = (
        "Abstract:\nSingle-cell profiling of 24 pancreatic tumours shows that subclonal\n"
        "populations differ in their response to TGF-beta signalling, which suggests\n"
        "therapeutic windows for combination targeting.\nIntroduction\nBody text."
    )
    result = extract_pdf_metadata(build_pdf(body))
    assert result["abstract"] == (
        "Single-cell profiling of 24 pancreatic tumours shows that subclonal populations differ in their "
        "response to TGF-beta signalling, which suggests therapeutic windows for combination targeting."
    )


@pytest.mark.parametrize("heading", ["1 Introduction", "1. Introduction", "2 Background", "Keywords: tumour"])
def test_an_abstract_ends_at_a_numbered_section_heading(heading):
    # LaTeX papers set the section number and title on one line ("1 Introduction").
    body = (
        "Abstract\nSingle-cell profiling of 24 pancreatic tumours shows that subclonal populations differ in\n"
        f"their response to TGF-beta signalling, suggesting therapeutic windows.\n{heading}\n"
        + "Body text continues for a long while. "
        * 100
    )
    result = extract_pdf_metadata(build_pdf(body))
    assert result["abstract"] == (
        "Single-cell profiling of 24 pancreatic tumours shows that subclonal populations differ in their response "
        "to TGF-beta signalling, suggesting therapeutic windows."
    )


def test_a_page_without_text_keeps_its_marker_and_counts():
    result = extract_pdf_metadata(build_pdf(Page(drawing=black_square(50, 50, 100)), "text on page two"))
    assert result["page_count"] == 2
    assert result["full_text"].startswith("[Page 1]")
    assert result["full_text"].index("[Page 2]") < result["full_text"].index("text on page two")


def test_an_image_only_document_has_only_its_page_marker():
    result = extract_pdf_metadata(build_pdf(Page(drawing=black_square(50, 50, 100))))
    assert result["page_count"] == 1
    assert result["full_text"] == "[Page 1]"
    assert result["doi"] is None
    assert result["abstract"] is None


def test_the_result_is_json_serializable_for_the_parse_worker():
    import json

    result = extract_pdf_metadata(build_pdf("text", metadata={"Title": "T", "CreationDate": "D:20240101"}))
    assert set(result) == set(_EMPTY_RESULT)
    json.dumps(result, default=str)


# -- plot thumbnails --


def _image(png: bytes) -> Image.Image:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    image = Image.open(io.BytesIO(png))
    image.load()
    return image


def _gray_at(image: Image.Image, xy: tuple[int, int]) -> int:
    value = image.convert("L").getpixel(xy)
    assert isinstance(value, int)
    return value


def test_a_small_page_renders_at_150_dpi():
    image = _image(ThumbnailService.render_pdf_thumbnail(build_pdf(Page(width=200, height=100))))
    # 200 x 100 points at 150/72 scale.
    assert abs(image.size[0] - 417) <= 1
    assert abs(image.size[1] - 208) <= 1


def test_a_letter_page_is_capped_at_1280_pixels_tall():
    image = _image(ThumbnailService.render_pdf_thumbnail(build_pdf("x")))
    assert abs(image.size[1] - 1280) <= 1
    assert abs(image.size[0] - 989) <= 1


def test_a_wide_page_is_capped_at_1280_pixels_wide_and_keeps_its_aspect():
    image = _image(ThumbnailService.render_pdf_thumbnail(build_pdf(Page(width=2000, height=1000))))
    assert abs(image.size[0] - 1280) <= 1
    assert abs(image.size[1] - 640) <= 1


def test_a_rotated_page_renders_in_its_displayed_orientation():
    image = _image(ThumbnailService.render_pdf_thumbnail(build_pdf(Page(width=200, height=100, rotate=90))))
    assert abs(image.size[0] - 208) <= 1
    assert abs(image.size[1] - 417) <= 1


def test_a_rotated_large_page_is_capped_on_its_displayed_long_edge():
    image = _image(ThumbnailService.render_pdf_thumbnail(build_pdf(Page(width=2000, height=1000, rotate=90))))
    assert abs(image.size[0] - 640) <= 1
    assert abs(image.size[1] - 1280) <= 1


def test_the_thumbnail_is_opaque_and_shows_the_first_page_drawing():
    pdf = build_pdf(Page(width=200, height=200, drawing=black_square(50, 50, 100)), Page(width=200, height=200))
    image = _image(ThumbnailService.render_pdf_thumbnail(pdf))
    assert image.mode in ("RGB", "L")
    width, height = image.size
    # The square covers the centre; the corners stay white.
    assert _gray_at(image, (width // 2, height // 2)) < 50
    assert _gray_at(image, (5, 5)) > 200
    assert _gray_at(image, (width - 5, height - 5)) > 200


def test_only_the_first_page_is_rendered():
    pdf = build_pdf(Page(width=200, height=200), Page(width=200, height=200, drawing=black_square(0, 0, 200)))
    darkest, _ = _image(ThumbnailService.render_pdf_thumbnail(pdf)).convert("L").getextrema()
    assert isinstance(darkest, int) and darkest > 200


def test_an_owner_password_only_document_renders():
    assert ThumbnailService.render_pdf_thumbnail(build_pdf("x", owner_password="owner")) is not None


@pytest.mark.parametrize(
    "pdf_bytes",
    [b"", b"not a pdf", b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog", build_pdf(), build_pdf("x", user_password="pw")],
    ids=["empty-bytes", "not-a-pdf", "truncated", "zero-pages", "password-locked"],
)
def test_unrenderable_documents_return_none(pdf_bytes):
    assert ThumbnailService.render_pdf_thumbnail(pdf_bytes) is None


def test_concurrent_renders_all_succeed():
    pdfs = [build_pdf(Page(width=100 + n, height=100, drawing=black_square(10, 10, 50))) for n in range(16)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(ThumbnailService.render_pdf_thumbnail, pdfs))
    for n, png in enumerate(results):
        image = _image(png)
        assert abs(image.size[0] - round((100 + n) * 150 / 72)) <= 1
