"""Unicode for characters drawn in fonts whose glyph names exist only in the embedded font program.

TeX (pdfTeX) embeds its Computer Modern math fonts (CMSY, CMMI, CMEX, ...) as Type 1 fonts with no /Encoding and no
/ToUnicode: the code-to-glyph-name table is the font program's own built-in encoding (``dup 48 /prime put``).
PDFium does not read those names and reports the raw codes, so a prime (code 48) reads as "0" and a transpose sign
(latticetop, code 62) as ">".

``add_unicode_maps`` gives each such font dictionary its own /ToUnicode, derived from its program's built-in encoding
(glyph names through TeX names, the Adobe Glyph List and uniXXXX), in an incremental update appended to the PDF. PDFium
then maps every character natively, per font dictionary: a dictionary that already has /ToUnicode or /Encoding is
never changed, and a "0" or ">" in any other font is untouched, even where several dictionaries share one program.
Runs inside the PDF worker processes, on untrusted PDFs: every failure leaves the PDF unchanged.
"""

from __future__ import annotations

import io
import logging
import re

logger = logging.getLogger("bioaf.pdf_font_encodings")

MAX_FORM_DEPTH = 8
MAX_FONTS = 2000
_NAME_SAFE = set(range(0x21, 0x7F)) - set(b"#()<>[]{}/%")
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
    """code -> Unicode for every code of a Type 1 program's clear-text built-in encoding with a known glyph name."""
    mapping = {}
    for code_text, name in _BUILTIN_ENTRY.findall(clear_text):
        code = int(code_text)
        text = glyph_unicode(name.decode("latin-1"))
        if code < 256 and text:
            mapping[code] = text
    return mapping


def _font_references(document, max_pages: int):
    """(object number or None, font dictionary) for every font reachable from the first ``max_pages`` pages'
    resources, including Form XObjects' own /Resources (to MAX_FORM_DEPTH levels, each resource dictionary once),
    at most MAX_FONTS."""
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdftypes import PDFObjRef, resolve1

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
                yield (ref.objid if isinstance(ref, PDFObjRef) else None), font
        for ref in (resolve1(resources.get("XObject")) or {}).values():
            xobject = resolve1(ref)
            attrs = getattr(xobject, "attrs", None)
            if isinstance(attrs, dict) and getattr(attrs.get("Subtype"), "name", None) == "Form":
                yield from walk(attrs.get("Resources"), depth + 1)

    for number, page in enumerate(PDFPage.create_pages(document)):
        if number >= max_pages:
            break
        yield from walk(page.resources or {}, 0)


def _needs_unicode_map(font: dict) -> dict[int, str] | None:
    """The built-in encoding to map for a simple Type 1 font with an embedded program and neither /Encoding nor
    /ToUnicode, when some code's glyph is not the character of its raw code; otherwise None."""
    from pdfminer.pdftypes import PDFStream, resolve1

    if getattr(resolve1(font.get("Subtype")), "name", None) not in ("Type1", "MMType1"):
        return None
    if "Encoding" in font or "ToUnicode" in font:
        return None
    descriptor = resolve1(font.get("FontDescriptor"))
    program = resolve1(descriptor.get("FontFile")) if isinstance(descriptor, dict) else None
    if not isinstance(program, PDFStream):
        return None
    data = program.get_data()
    clear_length = resolve1(program.attrs.get("Length1"))
    mapping = _program_encoding(data[:clear_length] if isinstance(clear_length, int) and clear_length > 0 else data)
    return mapping if any(text != chr(code) for code, text in mapping.items()) else None


def _generation(document, objid: int) -> int:
    for xref in document.xrefs:
        try:
            _, _, generation = xref.get_pos(objid)
            return int(generation or 0)
        except KeyError:
            continue
    return 0


def _pdf_value(document, value, encrypt_string=None) -> bytes:
    """PDF syntax for a value of a parsed (unresolved) pdfminer object. ``encrypt_string`` re-encrypts strings
    (pdfminer decrypts them on load) for the object being written."""
    from pdfminer.pdftypes import PDFObjRef
    from pdfminer.psparser import LIT, PSKeyword, PSLiteral

    if isinstance(value, bool):
        return b"true" if value else b"false"
    if value is None:
        return b"null"
    if isinstance(value, int):
        return b"%d" % value
    if isinstance(value, float):
        return (b"%.6f" % value).rstrip(b"0").rstrip(b".") or b"0"
    if isinstance(value, PSLiteral):
        name = value.name if isinstance(value.name, bytes) else str(value.name).encode("latin-1")
        return b"/" + b"".join(bytes([c]) if c in _NAME_SAFE else b"#%02X" % c for c in name)
    if isinstance(value, PSKeyword):
        raise ValueError("keyword in a font dictionary")
    if isinstance(value, (bytes, str)):
        raw = value if isinstance(value, bytes) else value.encode("latin-1")
        return b"<" + (encrypt_string(raw) if encrypt_string else raw).hex().encode() + b">"
    if isinstance(value, PDFObjRef):
        return b"%d %d R" % (value.objid, _generation(document, value.objid))
    if isinstance(value, list):
        return b"[" + b" ".join(_pdf_value(document, v, encrypt_string) for v in value) + b"]"
    if isinstance(value, dict):
        return (
            b"<<"
            + b"".join(
                _pdf_value(document, LIT(k)) + b" " + _pdf_value(document, v, encrypt_string) for k, v in value.items()
            )
            + b">>"
        )
    raise ValueError(f"unsupported value {type(value).__name__}")


def _encryptor(document):
    """(objid, generation, data) -> encrypted data for objects added to ``document``, using its own security
    handler (the inverse of pdfminer's decrypt); identity for unencrypted documents; None when the method is not
    supported (no update is made then)."""
    import os
    import struct
    from hashlib import md5

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from pdfminer.pdfdocument import PDFStandardSecurityHandlerV4, PDFStandardSecurityHandlerV5

    if not document.encryption:
        return lambda objid, generation, data: data
    handler = getattr(document.decipher, "__self__", None)
    if handler is None or handler.key is None:
        return None

    def aes(key: bytes, data: bytes) -> bytes:
        iv = os.urandom(16)
        pad = 16 - len(data) % 16
        encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        return iv + encryptor.update(data + bytes([pad]) * pad) + encryptor.finalize()

    if isinstance(handler, PDFStandardSecurityHandlerV4):
        method = handler.cfm.get(handler.strf)
        name = getattr(method, "__name__", "")
        if name == "decrypt_identity":
            return lambda objid, generation, data: data
        if name == "decrypt_rc4":  # RC4 is its own inverse
            return handler.decrypt_rc4
        if name == "decrypt_aes128":
            file_key: bytes = handler.key

            def aes128(objid: int, generation: int, data: bytes) -> bytes:
                extended = file_key + struct.pack("<L", objid)[:3] + struct.pack("<L", generation)[:2] + b"sAlT"
                return aes(md5(extended).digest()[: min(len(extended), 16)], data)

            return aes128
        if name == "decrypt_aes256" and isinstance(handler, PDFStandardSecurityHandlerV5):
            aes256_key: bytes = handler.key
            return lambda objid, generation, data: aes(aes256_key, data)
        return None
    if hasattr(handler, "decrypt_rc4"):  # revisions 2 and 3
        return handler.decrypt_rc4
    return None


def _to_unicode_cmap(mapping: dict[int, str]) -> bytes:
    entries = sorted(mapping.items())
    blocks = []
    for start in range(0, len(entries), 100):
        chunk = entries[start : start + 100]
        lines = b"\n".join(
            b"<%02X> <%s>" % (code, text.encode("utf-16-be").hex().upper().encode()) for code, text in chunk
        )
        blocks.append(b"%d beginbfchar\n" % len(chunk) + lines + b"\nendbfchar")
    return (
        b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CMapName /BioafBuiltin def\n/CMapType 2 def\n"
        b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        + b"\n".join(blocks)
        + b"\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    )


def add_unicode_maps(pdf_bytes: bytes, *, max_pages: int) -> bytes:
    """``pdf_bytes`` with an incremental update giving each eligible font dictionary (see module doc) reachable from
    the first ``max_pages`` pages its own /ToUnicode; the original bytes when there is none, or on any failure
    (including fonts that are not indirect objects and encryption methods it cannot write). In an encrypted document
    that opens without a password, the added objects are encrypted with the document's own key and method."""
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfparser import PDFParser

    try:
        document = PDFDocument(PDFParser(io.BytesIO(pdf_bytes)))
        encrypt = _encryptor(document)
        if encrypt is None:
            return pdf_bytes
        patches: dict[int, tuple[dict, dict[int, str]]] = {}
        for objid, font in _font_references(document, max_pages):
            mapping = _needs_unicode_map(font)
            if mapping and objid is not None:
                patches[objid] = (font, mapping)
        if not patches:
            return pdf_bytes
        trailer = document.xrefs[0].get_trailer() if document.xrefs else {}
        previous = re.findall(rb"startxref\s+(\d+)", pdf_bytes[-2048:])
        if not previous or "Root" not in trailer:
            return pdf_bytes
        next_id = max(
            [int(trailer.get("Size", 0))] + [objid + 1 for xref in document.xrefs for objid in xref.get_objids()]
        )
        out = bytearray(pdf_bytes if pdf_bytes.endswith(b"\n") else pdf_bytes + b"\n")
        offsets: dict[int, tuple[int, int]] = {}
        for objid, (font, mapping) in sorted(patches.items()):
            cmap_id, next_id = next_id, next_id + 1
            cmap = encrypt(cmap_id, 0, _to_unicode_cmap(mapping))
            offsets[cmap_id] = (len(out), 0)
            out += b"%d 0 obj\n<< /Length %d >>\nstream\n" % (cmap_id, len(cmap)) + cmap + b"\nendstream\nendobj\n"
            generation = _generation(document, objid)
            body = dict(font)
            offsets[objid] = (len(out), generation)
            out += (
                b"%d %d obj\n" % (objid, generation)
                + _pdf_value(document, body, lambda raw, o=objid, g=generation: encrypt(o, g, raw))[:-2]
                + b" /ToUnicode %d 0 R>>\nendobj\n" % cmap_id
            )
        xref_at = len(out)
        out += b"xref\n"
        for objid in sorted(offsets):
            offset, generation = offsets[objid]
            out += b"%d 1\n%010d %05d n \n" % (objid, offset, generation)
        extra = b"".join(
            b" /" + key.encode() + b" " + _pdf_value(document, trailer[key])
            for key in ("Root", "Info", "ID", "Encrypt")
            if key in trailer
        )
        out += b"trailer\n<< /Size %d /Prev %s%s >>\nstartxref\n%d\n%%%%EOF\n" % (next_id, previous[-1], extra, xref_at)
        return bytes(out)
    except Exception as exc:  # untrusted input: anything unexpected leaves the PDF as it was
        logger.info("Font Unicode maps not added: %s", exc)
        return pdf_bytes
