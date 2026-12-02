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
    # ("symbol_mapped", s) uses a different subset with the same name (GHIJKL+CMSY10) whose /ToUnicode maps its
    # codes to themselves, so "0" there is a genuine zero.
    runs: tuple[tuple[str, str], ...] = ()
    # Draw the runs inside a Form XObject whose own /Resources hold the fonts (the page's /Font has only F1).
    runs_in_form: bool = False


# Built-in encoding of the test symbol font (a subset of TeX's CMSY layout): code -> glyph name.
SYMBOL_FONT_ENCODING = {0x30: "prime", 0x3E: "latticetop", 0x3F: "perpendicular", 0x00: "minus", 0x31: "infinity"}
# The second CMSY10 subset: a different program (different glyph set) that also carries its own /ToUnicode.
MAPPED_SYMBOL_FONT_ENCODING = {0x30: "prime", 0x31: "infinity"}
# "symbol_shared_prime" / "symbol_shared_zero": two more font dictionaries sharing the "symbol" font's embedded program
# (same FontFile stream), whose own /ToUnicode maps code 48 to the prime (F5) or to the digit zero (F6).
_RUN_FONTS = {
    "symbol": b"F2",
    "math_italic": b"F3",
    "symbol_mapped": b"F4",
    "symbol_shared_prime": b"F5",
    "symbol_shared_zero": b"F6",
}


@dataclass
class _Encryption:
    user_password: bytes
    owner_password: bytes
    method: str = "rc4"  # "rc4" (V1 R2), "aes128" (V4 R4 AESV2) or "aes256" (V5 R6 AESV3)
    identity_strings: bool = False  # /StrF /Identity with /StmF /StdCF: strings stay plain, streams are encrypted
    key: bytes = b""
    owner_entry: bytes = b""
    user_entry: bytes = b""
    extra: bytes = b""  # further /Encrypt entries (OE, UE, Perms, CF, ...)
    permissions: int = -4  # all permissions granted

    def encrypt(self, num: int, data: bytes) -> bytes:
        """``data`` encrypted for object ``num`` (generation 0)."""
        if self.method == "rc4":
            return _rc4(_object_key(self, num), data)
        if self.method == "aes128":
            key = hashlib.md5(self.key + struct.pack("<i", num)[:3] + b"\x00\x00" + b"sAlT").digest()[:16]
        else:
            key = self.key
        iv = hashlib.md5(b"iv" + struct.pack("<i", num) + data).digest()  # deterministic fixtures
        return iv + _aes_cbc(key, iv, _pkcs7(data))

    def dictionary(self) -> bytes:
        version = {
            "rc4": b"/V 1 /R 2 /Length 40",
            "aes128": b"/V 4 /R 4 /Length 128",
            "aes256": b"/V 5 /R 6 /Length 256",
        }
        return b"<< /Filter /Standard %s /O <%s> /U <%s> /P %d%s >>" % (
            version[self.method],
            self.owner_entry.hex().encode(),
            self.user_entry.hex().encode(),
            self.permissions,
            self.extra,
        )


def _pkcs7(data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    return data + bytes([pad]) * pad


def _aes_cbc(key: bytes, iv: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def _aes_ecb(key: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def _hash_2b(password: bytes, salt: bytes, udata: bytes) -> bytes:
    """ISO 32000-2 algorithm 2.B (revision 6 password hash)."""
    k = hashlib.sha256(password + salt + udata).digest()
    i = 0
    while True:
        e = _aes_cbc(k[:16], k[16:32], (password + k + udata) * 64)
        k = (hashlib.sha256, hashlib.sha384, hashlib.sha512)[int.from_bytes(e[:16], "big") % 3](e).digest()
        i += 1
        if i >= 64 and e[-1] <= i - 32:
            return k[:32]


def _setup_aes(user_password: str, owner_password: str, method: str) -> _Encryption:
    user, owner = user_password.encode("latin-1"), (owner_password or user_password).encode("latin-1")
    enc = _Encryption(user, owner, method)
    perms = struct.pack("<i", enc.permissions)
    if method == "aes128":  # revision 4: the revision 3 key and password entries
        owner_key = hashlib.md5(_padded(owner)).digest()
        for _ in range(50):
            owner_key = hashlib.md5(owner_key).digest()
        entry = _rc4(owner_key, _padded(user))
        for i in range(1, 20):
            entry = _rc4(bytes(b ^ i for b in owner_key), entry)
        enc.owner_entry = entry
        key = hashlib.md5(_padded(user) + enc.owner_entry + perms + _FILE_ID).digest()
        for _ in range(50):
            key = hashlib.md5(key).digest()
        enc.key = key
        check = _rc4(key, hashlib.md5(_PAD + _FILE_ID).digest())
        for i in range(1, 20):
            check = _rc4(bytes(b ^ i for b in key), check)
        enc.user_entry = check + bytes(16)
        enc.extra = b" /CF << /StdCF << /AuthEvent /DocOpen /CFM /AESV2 /Length 16 >> >> /StmF /StdCF /StrF /StdCF"
        return enc
    # revision 6
    enc.key = hashlib.sha256(b"bioaf-file-key").digest()
    uvs, uks, ovs, oks = b"uvsaltuv", b"uksaltuk", b"ovsaltov", b"oksaltok"
    enc.user_entry = _hash_2b(user, uvs, b"") + uvs + uks
    ue = _aes_cbc(_hash_2b(user, uks, b""), bytes(16), enc.key)
    enc.owner_entry = _hash_2b(owner, ovs, enc.user_entry) + ovs + oks
    oe = _aes_cbc(_hash_2b(owner, oks, enc.user_entry), bytes(16), enc.key)
    perms_block = _aes_ecb(enc.key, perms + b"\xff\xff\xff\xffTadb" + b"perm")
    enc.extra = (
        b" /CF << /StdCF << /AuthEvent /DocOpen /CFM /AESV3 /Length 32 >> >> /StmF /StdCF /StrF /StdCF"
        b" /OE <%s> /UE <%s> /Perms <%s>" % (oe.hex().encode(), ue.hex().encode(), perms_block.hex().encode())
    )
    return enc


@dataclass
class _Writer:
    objects: list[bytes] = field(default_factory=list)
    enc: "_Encryption | None" = None

    def stream(self, num: int, data: bytes, extra: bytes = b"") -> None:
        """Set object ``num`` to a stream of ``data``, encrypted when the document is."""
        if self.enc is not None:
            data = self.enc.encrypt(num, data)
        self.set(num, b"<< /Length %d%s >>\nstream\n" % (len(data), extra) + data + b"\nendstream")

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
    if enc is not None and not enc.identity_strings:
        raw = enc.encrypt(num, raw)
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
    if page.runs and not page.runs_in_form:
        parts.append(_runs_content(page))
    if page.runs and page.runs_in_form:
        parts.append(b"/Fm1 Do")
    return b"\n".join(parts)


def _runs_content(page: Page) -> bytes:
    x, top = page.origin
    lines_above = page.text.count("\n") + 1 if page.text else 0
    y = page.height - top - page.font_size - lines_above * page.font_size * 1.2
    parts = [b"BT %.2f %.2f Td" % (x, y)]
    for font, run in page.runs:
        raw = run.encode("latin-1") if font.startswith("symbol") else run.encode("cp1252")
        escaped = raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        parts.append(b"/%s %.2f Tf (%s) Tj" % (_RUN_FONTS.get(font, b"F1"), page.font_size, escaped))
    parts.append(b"ET")
    return b"\n".join(parts)


# A minimal but valid Type 1 font (Adobe Type 1 Font Format): FreeType and PDFium load it, so the embedded program
# is the font PDFium uses. Each glyph is a small square.
def _t1_encrypt(data: bytes, key: int) -> bytes:
    out = bytearray()
    for byte in data:
        cipher = byte ^ (key >> 8)
        out.append(cipher)
        key = ((cipher + key) * 52845 + 22719) & 0xFFFF
    return bytes(out)


def _t1_number(value: int) -> bytes:
    if -107 <= value <= 107:
        return bytes([value + 139])
    if 108 <= value <= 1131:
        value -= 108
        return bytes([(value >> 8) + 247, value & 0xFF])
    value = -value - 108
    return bytes([(value >> 8) + 251, value & 0xFF])


def _t1_charstring(draw: bool) -> bytes:
    n = _t1_number
    commands = n(0) + n(500) + bytes([13])  # hsbw
    if draw:
        commands += n(100) + n(100) + bytes([21])  # rmoveto
        for dx, dy in ((300, 0), (0, 300), (-300, 0)):
            commands += n(dx) + n(dy) + bytes([5])  # rlineto
        commands += bytes([9])  # closepath
    return _t1_encrypt(b"\0\0\0\0" + commands + bytes([14]), 4330)  # endchar


def _type1_program(name: str, encoding: dict[int, str]) -> tuple[bytes, bytes, bytes]:
    """(clear text, eexec-encrypted part, trailer) of a Type 1 font whose built-in encoding is ``encoding``."""
    entries = "".join(f"dup {code} /{glyph} put\n" for code, glyph in sorted(encoding.items()))
    clear = (
        f"%!PS-AdobeFont-1.0: {name} 001.000\n11 dict begin\n/FontName /{name} def\n/PaintType 0 def\n"
        "/FontType 1 def\n/FontMatrix [0.001 0 0 0.001 0 0] readonly def\n/Encoding 256 array\n"
        "0 1 255 {1 index exch /.notdef put} for\n"
        f"{entries}readonly def\n/FontBBox {{0 0 500 500}} readonly def\ncurrentdict end\ncurrentfile eexec\n"
    ).encode("ascii")
    glyphs = {".notdef": _t1_charstring(False), **{g: _t1_charstring(True) for g in sorted(set(encoding.values()))}}
    charstrings = b"".join(b"/%s %d RD " % (g.encode(), len(s)) + s + b" ND\n" for g, s in glyphs.items())
    private = (
        b"dup /Private 8 dict dup begin\n/RD{string currentfile exch readstring pop}executeonly def\n"
        b"/ND{noaccess def}executeonly def\n/NP{noaccess put}executeonly def\n/BlueValues [] ND\n"
        b"/MinFeature{16 16} ND\n/password 5839 def\n/lenIV 4 def\n/Subrs 0 array ND\n"
        b"2 index /CharStrings %d dict dup begin\n"
        % len(glyphs)
        + charstrings
        + b"end\nend\nreadonly put\nnoaccess put\ndup/FontName get exch definefont pop\nmark currentfile closefile\n"
    )
    return clear, _t1_encrypt(b"\0\0\0\0" + private, 55665), (b"0" * 64 + b"\n") * 8 + b"cleartomark\n"


def _embedded_type1(
    w: "_Writer", subset_name: bytes, encoding: dict[int, str], extra: bytes = b"", file_num: int | None = None
) -> tuple[int, int]:
    """(font dictionary, FontFile stream) objects; ``file_num`` shares an existing program instead of embedding one."""
    if file_num is None:
        clear, binary, trailer = _type1_program("CMSY10", encoding)
        program = clear + binary + trailer
        file_num = w.reserve()
        w.stream(file_num, program, b" /Length1 %d /Length2 %d /Length3 %d" % (len(clear), len(binary), len(trailer)))
    descriptor = w.reserve()
    w.set(
        descriptor,
        b"<< /Type /FontDescriptor /FontName /%s /Flags 4 /FontBBox [0 0 500 500] /ItalicAngle 0 "
        b"/Ascent 750 /Descent -250 /CapHeight 700 /StemV 80 /FontFile %d 0 R >>" % (subset_name, file_num),
    )
    font = w.reserve()
    w.set(
        font,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /%s /FirstChar 0 /LastChar 63 /Widths [" % subset_name
        + b" ".join(b"500" for _ in range(64))
        + b"] /FontDescriptor %d 0 R%s >>" % (descriptor, extra),
    )
    return font, file_num


def _stream(w: "_Writer", data: bytes, extra: bytes = b"") -> int:
    num = w.reserve()
    w.stream(num, data, extra)
    return num


def build_pdf(
    *pages: str | Page,
    metadata: dict[str, str] | None = None,
    user_password: str | None = None,
    owner_password: str | None = None,
    encryption: str = "rc4",
) -> bytes:
    """Return the bytes of a PDF with the given pages.

    ``metadata`` keys are Info dictionary names without the slash (``Title``, ``Author``, ``CreationDate``).
    ``user_password`` / ``owner_password`` encrypt the document; an owner password alone (empty user password)
    yields a document anyone can open, as many published PDFs are. ``encryption`` is "rc4" (40-bit, revision 2),
    "aes128" (revision 4) or "aes256" (revision 6); a "-identity-strings" suffix on an AES method leaves strings
    unencrypted (/StrF /Identity) while streams stay encrypted (/StmF /StdCF).
    """
    enc = None
    if user_password is not None or owner_password is not None:
        if encryption == "rc4":
            enc = _setup_encryption(user_password or "", owner_password or "")
        else:
            enc = _setup_aes(user_password or "", owner_password or "", encryption.removesuffix("-identity-strings"))
            if encryption.endswith("-identity-strings"):
                enc.identity_strings = True
                enc.extra = enc.extra.replace(b"/StrF /StdCF", b"/StrF /Identity")

    w = _Writer(enc=enc)
    catalog = w.reserve()
    tree = w.reserve()
    font = w.reserve()
    w.set(font, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    page_objects = [item if isinstance(item, Page) else Page(text=item) for item in pages]
    fonts = b"/F1 %d 0 R" % font
    run_fonts = fonts
    if any(page.runs for page in page_objects):
        symbol, symbol_program = _embedded_type1(w, b"ABCDEF+CMSY10", SYMBOL_FONT_ENCODING)
        cmap = (
            b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /Test def /CMapType 2 def\n"
            b"1 begincodespacerange <00> <FF> endcodespacerange\n1 beginbfchar <41> <D835DC65> endbfchar\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end"
        )
        italic = w.reserve()
        w.set(
            italic,
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding "
            b"/ToUnicode %d 0 R >>" % _stream(w, cmap),
        )
        identity = (
            b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /Identity8 def /CMapType 2 def\n"
            b"1 begincodespacerange <00> <FF> endcodespacerange\n1 beginbfrange <00> <FF> <0000> endbfrange\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end"
        )
        mapped, _ = _embedded_type1(
            w, b"GHIJKL+CMSY10", MAPPED_SYMBOL_FONT_ENCODING, b" /ToUnicode %d 0 R" % _stream(w, identity)
        )
        prime_map = (
            b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /Prime def /CMapType 2 def\n"
            b"1 begincodespacerange <00> <FF> endcodespacerange\n1 beginbfchar <30> <2032> endbfchar\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end"
        )
        shared_prime, _ = _embedded_type1(
            w, b"ABCDEF+CMSY10", {}, b" /ToUnicode %d 0 R" % _stream(w, prime_map), file_num=symbol_program
        )
        shared_zero, _ = _embedded_type1(
            w, b"ABCDEF+CMSY10", {}, b" /ToUnicode %d 0 R" % _stream(w, identity), file_num=symbol_program
        )
        run_fonts = fonts + b" /F2 %d 0 R /F3 %d 0 R /F4 %d 0 R /F5 %d 0 R /F6 %d 0 R" % (
            symbol,
            italic,
            mapped,
            shared_prime,
            shared_zero,
        )

    kids: list[int] = []
    for page in page_objects:
        resources = b"/Font << %s >>" % (fonts if page.runs_in_form else run_fonts)
        if page.runs and page.runs_in_form:
            form_num = w.reserve()
            form = _runs_content(page)
            if enc is not None:
                form = enc.encrypt(form_num, form)
            w.set(
                form_num,
                b"<< /Type /XObject /Subtype /Form /BBox [0 0 %.2f %.2f] /Resources << /Font << %s >> >> /Length %d >>"
                b"\nstream\n" % (page.width, page.height, run_fonts, len(form)) + form + b"\nendstream",
            )
            resources += b" /XObject << /Fm1 %d 0 R >>" % form_num
        content_num = w.reserve()
        stream = _content(page)
        if enc is not None:
            stream = enc.encrypt(content_num, stream)
        w.set(content_num, b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_num = w.reserve()
        w.set(
            page_num,
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.2f %.2f] /Resources << %s >> "
            b"/Rotate %d /Contents %d 0 R >>" % (tree, page.width, page.height, resources, page.rotate, content_num),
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
        w.set(encrypt, enc.dictionary())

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
