"""Unicode for characters drawn in fonts whose glyph names exist only in the embedded font program.

TeX (pdfTeX) embeds its Computer Modern math fonts (CMSY, CMMI, CMEX, ...) as Type 1 fonts with no /Encoding and no
/ToUnicode: the code-to-glyph-name table is the font program's own built-in encoding (``dup 48 /prime put``).
PDFium does not read those names and reports the raw codes, so a prime (code 48) reads as "0" and a transpose sign
(latticetop, code 62) as ">". ``builtin_encodings`` reads the built-in encodings of such fonts and maps their glyph
names to Unicode, per font, so only characters actually drawn in those fonts are corrected; a "0" or ">" in any other
font is left alone. Runs inside the PDF worker processes, on untrusted PDFs: every failure yields no corrections.
"""

from __future__ import annotations

import io
import logging
import re

logger = logging.getLogger("bioaf.pdf_font_encodings")

_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")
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


def builtin_encodings(pdf_bytes: bytes, *, max_pages: int) -> dict[str, dict[int, str]]:
    """Base font name (subset prefix removed) -> {code: Unicode} for the simple Type 1 fonts on the first
    ``max_pages`` pages that have an embedded program and neither /Encoding nor /ToUnicode."""
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser
    from pdfminer.pdftypes import PDFStream, resolve1

    found: dict[str, dict[int, str]] = {}
    try:
        document = PDFDocument(PDFParser(io.BytesIO(pdf_bytes)))
        seen: set[int] = set()
        for number, page in enumerate(PDFPage.create_pages(document)):
            if number >= max_pages:
                break
            fonts = resolve1(resolve1(page.resources or {}).get("Font")) or {}
            for ref in fonts.values():
                font = resolve1(ref)
                if not isinstance(font, dict) or id(font) in seen:
                    continue
                seen.add(id(font))
                subtype = getattr(font.get("Subtype"), "name", None)
                if subtype not in ("Type1", "MMType1") or "Encoding" in font or "ToUnicode" in font:
                    continue
                descriptor = resolve1(font.get("FontDescriptor")) or {}
                program = resolve1(descriptor.get("FontFile")) if isinstance(descriptor, dict) else None
                base = getattr(font.get("BaseFont"), "name", None)
                if not isinstance(program, PDFStream) or not base:
                    continue
                data = program.get_data()
                clear_length = resolve1(program.attrs.get("Length1"))
                clear = data[:clear_length] if isinstance(clear_length, int) and clear_length > 0 else data
                mapping = _program_encoding(clear)
                if mapping:
                    found.setdefault(_SUBSET_PREFIX.sub("", base), {}).update(mapping)
    except Exception as exc:  # untrusted input: an unreadable font table means no corrections
        logger.info("Font encodings not read: %s", exc)
        return {}
    return found
