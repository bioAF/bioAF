"""Build small, deterministic PDFs for tests without a PDF library.

Tests need real PDF bytes (metadata, several pages, text, a drawn shape, encryption) to exercise the parser and the
thumbnail renderer. Writing the bytes directly keeps the fixtures independent of whichever PDF library the
application uses, so swapping that library cannot silently change or skip the fixtures.

Text uses the standard Helvetica font with WinAnsiEncoding, so any character in cp1252 (accents, en-dash, micro
sign) round-trips. Metadata strings outside Latin-1 are written as UTF-16BE with a byte-order mark, as the PDF
specification allows for text strings.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field

LETTER = (612.0, 792.0)

# Standard security handler padding string (PDF 1.7, 7.6.3.3).
_PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")
_FILE_ID = hashlib.md5(b"bioaf-test-pdf").digest()


@dataclass
class Page:
    """One page: lines of text from the top-left margin, plus optional raw drawing operators."""

    text: str = ""
    width: float = LETTER[0]
    height: float = LETTER[1]
    drawing: str = ""
    font_size: float = 11.0
    origin: tuple[float, float] = (72.0, 72.0)
    rotate: int = 0
    # Typeset spaces as 0.2 em kerning gaps (TJ offsets) instead of space characters, as tightly justified
    # journal layouts often do. A text extractor must infer the word breaks from the gaps.
    kerned_spaces: bool = False
    # One line of mixed runs below the text: ("text", s) in Helvetica, ("symbol", s) in an embedded Type1 symbol
    # font whose glyph names exist only in its built-in encoding (SYMBOL_FONT_ENCODING), with no /Encoding and no
    # ToUnicode, as TeX's Computer Modern math fonts are embedded. A symbol run's characters are its raw codes.
    # ("math_italic", s) draws each "A" as MATHEMATICAL ITALIC SMALL X (U+1D465, outside the BMP) via ToUnicode.
    runs: tuple[tuple[str, str], ...] = ()


# Built-in encoding of the test symbol font (a subset of TeX's CMSY layout): code -> glyph name.
SYMBOL_FONT_ENCODING = {0x30: "prime", 0x3E: "latticetop", 0x3F: "perpendicular", 0x00: "minus", 0x31: "infinity"}


@dataclass
class _Encryption:
    user_password: bytes
    owner_password: bytes
    key: bytes = b""
    owner_entry: bytes = b""
    user_entry: bytes = b""
    permissions: int = -4  # all permissions granted


@dataclass
class _Writer:
    objects: list[bytes] = field(default_factory=list)

    def reserve(self) -> int:
        self.objects.append(b"")
        return len(self.objects)

    def set(self, num: int, body: bytes) -> None:
        self.objects[num - 1] = body


def _rc4(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    out = bytearray()
    i = j = 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out.append(byte ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


def _padded(password: bytes) -> bytes:
    return (password + _PAD)[:32]


def _setup_encryption(user_password: str, owner_password: str) -> _Encryption:
    """Revision 2 (40-bit RC4) standard security handler."""
    enc = _Encryption(user_password.encode("latin-1"), (owner_password or user_password).encode("latin-1"))
    owner_key = hashlib.md5(_padded(enc.owner_password)).digest()[:5]
    enc.owner_entry = _rc4(owner_key, _padded(enc.user_password))
    digest = hashlib.md5(
        _padded(enc.user_password) + enc.owner_entry + struct.pack("<i", enc.permissions) + _FILE_ID
    ).digest()
    enc.key = digest[:5]
    enc.user_entry = _rc4(enc.key, _PAD)
    return enc


def _object_key(enc: _Encryption, num: int) -> bytes:
    return hashlib.md5(enc.key + struct.pack("<i", num)[:3] + b"\x00\x00").digest()[:10]


def _text_string(value: str, enc: _Encryption | None, num: int) -> bytes:
    try:
        raw = value.encode("latin-1")
    except UnicodeEncodeError:
        raw = b"\xfe\xff" + value.encode("utf-16-be")
    if enc is not None:
        raw = _rc4(_object_key(enc, num), raw)
    return b"<" + raw.hex().encode() + b">"


def _escape(line: str) -> bytes:
    raw = line.encode("cp1252")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _content(page: Page) -> bytes:
    parts: list[bytes] = []
    if page.drawing:
        parts.append(page.drawing.encode("ascii"))
    if page.text:
        x, top = page.origin
        leading = page.font_size * 1.2
        parts.append(
            b"BT /F1 %.2f Tf %.2f TL %.2f %.2f Td" % (page.font_size, leading, x, page.height - top - page.font_size)
        )
        for i, line in enumerate(page.text.split("\n")):
            if page.kerned_spaces:
                words = b" -200 ".join(b"(" + _escape(word) + b")" for word in line.split(" "))
                parts.append((b"T* " if i else b"") + b"[" + words + b"] TJ")
            else:
                parts.append((b"T* " if i else b"") + b"(" + _escape(line) + b") Tj")
        parts.append(b"ET")
    if page.runs:
        x, top = page.origin
        lines_above = page.text.count("\n") + 1 if page.text else 0
        y = page.height - top - page.font_size - lines_above * page.font_size * 1.2
        parts.append(b"BT %.2f %.2f Td" % (x, y))
        for font, run in page.runs:
            raw = run.encode("latin-1") if font == "symbol" else run.encode("cp1252")
            escaped = raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
            key = {"symbol": b"F2", "math_italic": b"F3"}.get(font, b"F1")
            parts.append(b"/%s %.2f Tf (%s) Tj" % (key, page.font_size, escaped))
        parts.append(b"ET")
    return b"\n".join(parts)


def _symbol_font_program() -> bytes:
    """A Type 1 font file whose clear-text part carries the built-in encoding; the encrypted part is a stub."""
    entries = "".join(f"dup {code} /{name} put\n" for code, name in sorted(SYMBOL_FONT_ENCODING.items()))
    clear = (
        "%!PS-AdobeFont-1.0: CMSY10 003.002\n12 dict begin\n/FontName /CMSY10 def\n/FontType 1 def\n"
        "/FontMatrix [0.001 0 0 0.001 0 0] readonly def\n/Encoding 256 array\n0 1 255 {1 index exch /.notdef put} for\n"
        f"{entries}readonly def\n/FontBBox {{0 0 1000 1000}} readonly def\ncurrentdict end\ncurrentfile eexec\n"
    ).encode("ascii")
    return clear + bytes(64)


def build_pdf(
    *pages: str | Page,
    metadata: dict[str, str] | None = None,
    user_password: str | None = None,
    owner_password: str | None = None,
) -> bytes:
    """Return the bytes of a PDF with the given pages.

    ``metadata`` keys are Info dictionary names without the slash (``Title``, ``Author``, ``CreationDate``).
    ``user_password`` / ``owner_password`` encrypt the document; an owner password alone (empty user password)
    yields a document anyone can open, as many published PDFs are.
    """
    enc = None
    if user_password is not None or owner_password is not None:
        enc = _setup_encryption(user_password or "", owner_password or "")

    w = _Writer()
    catalog = w.reserve()
    tree = w.reserve()
    font = w.reserve()
    w.set(font, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    page_objects = [item if isinstance(item, Page) else Page(text=item) for item in pages]
    fonts = b"/F1 %d 0 R" % font
    if any(page.runs for page in page_objects):
        program = _symbol_font_program()
        clear_len = program.index(b"eexec\n") + len(b"eexec\n")
        file_num = w.reserve()
        w.set(
            file_num,
            b"<< /Length %d /Length1 %d /Length2 %d /Length3 0 >>\nstream\n"
            % (len(program), clear_len, len(program) - clear_len)
            + program
            + b"\nendstream",
        )
        descriptor = w.reserve()
        w.set(
            descriptor,
            b"<< /Type /FontDescriptor /FontName /ABCDEF+CMSY10 /Flags 4 /FontBBox [0 0 1000 1000] /ItalicAngle 0 "
            b"/Ascent 750 /Descent -250 /CapHeight 700 /StemV 80 /FontFile %d 0 R >>" % file_num,
        )
        symbol = w.reserve()
        w.set(
            symbol,
            b"<< /Type /Font /Subtype /Type1 /BaseFont /ABCDEF+CMSY10 /FirstChar 0 /LastChar 63 "
            b"/Widths [" + b" ".join(b"500" for _ in range(64)) + b"] /FontDescriptor %d 0 R >>" % descriptor,
        )
        fonts += b" /F2 %d 0 R" % symbol
        cmap = (
            b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /Test def /CMapType 2 def\n"
            b"1 begincodespacerange <00> <FF> endcodespacerange\n1 beginbfchar <41> <D835DC65> endbfchar\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end"
        )
        to_unicode = w.reserve()
        w.set(to_unicode, b"<< /Length %d >>\nstream\n" % len(cmap) + cmap + b"\nendstream")
        italic = w.reserve()
        w.set(
            italic,
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding "
            b"/ToUnicode %d 0 R >>" % to_unicode,
        )
        fonts += b" /F3 %d 0 R" % italic

    kids: list[int] = []
    for page in page_objects:
        content_num = w.reserve()
        stream = _content(page)
        if enc is not None:
            stream = _rc4(_object_key(enc, content_num), stream)
        w.set(content_num, b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_num = w.reserve()
        w.set(
            page_num,
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.2f %.2f] /Resources << /Font << %s >> >> "
            b"/Rotate %d /Contents %d 0 R >>" % (tree, page.width, page.height, fonts, page.rotate, content_num),
        )
        kids.append(page_num)

    w.set(catalog, b"<< /Type /Catalog /Pages %d 0 R >>" % tree)
    w.set(
        tree,
        b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids),
    )

    info = None
    if metadata:
        info = w.reserve()
        entries = b" ".join(
            b"/" + key.encode("ascii") + b" " + _text_string(value, enc, info) for key, value in metadata.items()
        )
        w.set(info, b"<< " + entries + b" >>")

    encrypt = None
    if enc is not None:
        encrypt = w.reserve()
        w.set(
            encrypt,
            b"<< /Filter /Standard /V 1 /R 2 /Length 40 /O <%s> /U <%s> /P %d >>"
            % (enc.owner_entry.hex().encode(), enc.user_entry.hex().encode(), enc.permissions),
        )

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for num, body in enumerate(w.objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % num + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(w.objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    trailer = b"<< /Size %d /Root %d 0 R" % (len(w.objects) + 1, catalog)
    if info is not None:
        trailer += b" /Info %d 0 R" % info
    if encrypt is not None:
        trailer += b" /Encrypt %d 0 R" % encrypt
    trailer += b" /ID [<%s> <%s>] >>" % (_FILE_ID.hex().encode(), _FILE_ID.hex().encode())
    out += b"trailer\n" + trailer + b"\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


def black_square(x: float, y: float, size: float) -> str:
    """Drawing operators for a filled black square with its lower-left corner at (x, y) in PDF coordinates."""
    return f"0 0 0 rg {x:.2f} {y:.2f} {size:.2f} {size:.2f} re f"
