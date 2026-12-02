"""Unicode for characters drawn in fonts whose glyph names exist only in the embedded font program.

TeX (pdfTeX) embeds its Computer Modern math fonts (CMSY, CMMI, CMEX, ...) as Type 1 fonts with no /Encoding and no
/ToUnicode: the code-to-glyph-name table is the font program's own built-in encoding (``dup 48 /prime put``).
PDFium does not read those names and reports the raw codes, so a prime (code 48) reads as "0" and a transpose sign
(latticetop, code 62) as ">". ``builtin_encodings`` reads the built-in encodings of such fonts and maps their glyph
names to Unicode, per font, so only characters actually drawn in those fonts are corrected; a "0" or ">" in any other
font is left alone. Runs inside the PDF worker processes, on untrusted PDFs: every failure yields no corrections.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re

logger = logging.getLogger("bioaf.pdf_font_encodings")

MAX_FORM_DEPTH = 8
MAX_FONTS = 2000
_BUILTIN_ENTRY = re.compile(rb"dup\s+(\d{1,3})\s*/([^\s/\[\]{}()<>%]+)\s+put")
_UNI_NAME = re.compile(r"^(?:uni([0-9A-F]{4})|u([0-9A-F]{4,6}))$")

# Glyph names used by TeX's Computer Modern and AMS fonts that the Adobe Glyph List does not define.
TEX_GLYPH_NAMES = {
    "prime": "\u2032",
    "latticetop": "\u22a4",
    "star": "\u22c6",
    "asteriskmath": "\u2217",
    "diamondmath": "\u22c4",
    "openbullet": "\u25e6",
    "minusplus": "\u2213",
    "circleminus": "\u2296",
    "circledivide": "\u2298",
    "circledot": "\u2299",
    "circlecopyrt": "\u25ef",
    "equivasymptotic": "\u224d",
    "reflexsubset": "\u2286",
    "reflexsuperset": "\u2287",
    "precedesequal": "\u2aaf",
    "followsequal": "\u2ab0",
    "similarequal": "\u2243",
    "lessmuch": "\u226a",
    "greatermuch": "\u226b",
    "precedes": "\u227a",
    "follows": "\u227b",
    "arrownortheast": "\u2197",
    "arrowsoutheast": "\u2198",
    "arrownorthwest": "\u2196",
    "arrowsouthwest": "\u2199",
    "arrowbothv": "\u2195",
    "arrowdblbothv": "\u21d5",
    "owner": "\u220b",
    "triangle": "\u25b3",
    "triangleinv": "\u25bd",
    "triangleright": "\u25b7",
    "triangleleft": "\u25c1",
    "negationslash": "\u0338",
    "mapstochar": "\u21a6",
    "mapsto": "\u21a6",
    "unionmulti": "\u228e",
    "unionsq": "\u2294",
    "intersectionsq": "\u2293",
    "subsetsqequal": "\u2291",
    "supersetsqequal": "\u2292",
    "turnstileleft": "\u22a2",
    "turnstileright": "\u22a3",
    "floorleft": "\u230a",
    "floorright": "\u230b",
    "ceilingleft": "\u2308",
    "ceilingright": "\u2309",
    "angbracketleft": "\u27e8",
    "angbracketright": "\u27e9",
    "bardbl": "\u2016",
    "wreathproduct": "\u2240",
    "coproduct": "\u2210",
    "epsilon1": "\u03f5",
    "theta1": "\u03d1",
    "pi1": "\u03d6",
    "rho1": "\u03f1",
    "sigma1": "\u03c2",
    "phi1": "\u03d5",
    "dotlessj": "\u0237",
    "flat": "\u266d",
    "natural": "\u266e",
    "sharp": "\u266f",
    "slurbelow": "\u2323",
    "slurabove": "\u2322",
    "harpoonleftup": "\u21bc",
    "harpoonleftdown": "\u21bd",
    "harpoonrightup": "\u21c0",
    "harpoonrightdown": "\u21c1",
    "summationtext": "\u2211",
    "summationdisplay": "\u2211",
    "producttext": "\u220f",
    "productdisplay": "\u220f",
    "integraltext": "\u222b",
    "integraldisplay": "\u222b",
    "contintegraltext": "\u222e",
    "contintegraldisplay": "\u222e",
    "uniontext": "\u22c3",
    "uniondisplay": "\u22c3",
    "intersectiontext": "\u22c2",
    "intersectiondisplay": "\u22c2",
    "logicalortext": "\u22c1",
    "logicalordisplay": "\u22c1",
    "logicalandtext": "\u22c0",
    "logicalanddisplay": "\u22c0",
    "circleplustext": "\u2a01",
    "circleplusdisplay": "\u2a01",
    "circlemultiplytext": "\u2a02",
    "circlemultiplydisplay": "\u2a02",
    "circledottext": "\u2a00",
    "circledotdisplay": "\u2a00",
    "coproducttext": "\u2210",
    "coproductdisplay": "\u2210",
}


def glyph_unicode(name: str) -> str | None:
    """Unicode for a glyph name: TeX names, then the Adobe Glyph List, then uniXXXX / uXXXX[XX]."""
    if name in TEX_GLYPH_NAMES:
        return TEX_GLYPH_NAMES[name]
    from pdfminer.glyphlist import glyphname2unicode

    if name in glyphname2unicode:
        return glyphname2unicode[name]
    match = _UNI_NAME.match(name)
    if match:
        value = int(match.group(1) or match.group(2), 16)
        if value <= 0x10FFFF and not 0xD800 <= value <= 0xDFFF:
            return chr(value)
    return None


def _program_encoding(clear_text: bytes) -> dict[int, str]:
    """code -> Unicode from a Type 1 program's clear-text built-in encoding, where it differs from the raw code."""
    mapping = {}
    for code_text, name in _BUILTIN_ENTRY.findall(clear_text):
        code = int(code_text)
        text = glyph_unicode(name.decode("latin-1"))
        if code < 256 and text and text != chr(code):
            mapping[code] = text
    return mapping


def program_digest(program: bytes) -> str:
    """The identity of an embedded font program: SHA-256 of its decoded bytes (PDFium's FPDFFont_GetFontData and
    pdfminer's FontFile stream data are the same bytes)."""
    return hashlib.sha256(program).hexdigest()


def _font_dictionaries(document, max_pages: int, resolve1):
    """Every font dictionary reachable from the first ``max_pages`` pages' resources, including Form XObjects'
    own /Resources (to MAX_FORM_DEPTH levels, each resource dictionary once), at most MAX_FONTS."""
    from pdfminer.pdfpage import PDFPage

    visited: set[int] = set()
    fonts_seen: set[int] = set()

    def walk(resources, depth):
        resources = resolve1(resources)
        if not isinstance(resources, dict) or id(resources) in visited or depth > MAX_FORM_DEPTH:
            return
        visited.add(id(resources))
        for ref in (resolve1(resources.get("Font")) or {}).values():
            font = resolve1(ref)
            if isinstance(font, dict) and id(font) not in fonts_seen:
                fonts_seen.add(id(font))
                if len(fonts_seen) > MAX_FONTS:
                    raise ValueError(f"more than {MAX_FONTS} fonts")
                yield font
        for ref in (resolve1(resources.get("XObject")) or {}).values():
            xobject = resolve1(ref)
            attrs = getattr(xobject, "attrs", None)
            if isinstance(attrs, dict) and getattr(attrs.get("Subtype"), "name", None) == "Form":
                yield from walk(attrs.get("Resources"), depth + 1)

    for number, page in enumerate(PDFPage.create_pages(document)):
        if number >= max_pages:
            break
        yield from walk(page.resources or {}, 0)


def builtin_encodings(pdf_bytes: bytes, *, max_pages: int) -> dict[str, dict[int, str]]:
    """Font program digest (program_digest) -> {code: Unicode} for the simple Type 1 fonts reachable from the first
    ``max_pages`` pages that have an embedded program and neither /Encoding nor /ToUnicode.

    Keyed by the program itself, not the font name: separate subsets can share a name with different encodings. A
    program that any other font dictionary uses with its own /Encoding or /ToUnicode gets no corrections."""
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfparser import PDFParser
    from pdfminer.pdftypes import PDFStream, resolve1

    found: dict[str, dict[int, str]] = {}
    mapped_elsewhere: set[str] = set()
    try:
        document = PDFDocument(PDFParser(io.BytesIO(pdf_bytes)))
        for font in _font_dictionaries(document, max_pages, resolve1):
            subtype = getattr(font.get("Subtype"), "name", None)
            descriptor = resolve1(font.get("FontDescriptor")) or {}
            program = resolve1(descriptor.get("FontFile")) if isinstance(descriptor, dict) else None
            if subtype not in ("Type1", "MMType1") or not isinstance(program, PDFStream):
                continue
            data = program.get_data()
            digest = program_digest(data)
            if "Encoding" in font or "ToUnicode" in font:
                mapped_elsewhere.add(digest)
                continue
            clear_length = resolve1(program.attrs.get("Length1"))
            clear = data[:clear_length] if isinstance(clear_length, int) and clear_length > 0 else data
            mapping = _program_encoding(clear)
            if mapping:
                found[digest] = mapping
    except Exception as exc:  # untrusted input: an unreadable font table means no corrections
        logger.info("Font encodings not read: %s", exc)
        return {}
    return {digest: mapping for digest, mapping in found.items() if digest not in mapped_elsewhere}
