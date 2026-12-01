"""Parsing for Literature Source XML (PubMed efetch, Europe PMC JATS).

Provider documents carry an XML declaration and an external public DOCTYPE;
those parse. Entity declarations and external references are refused, and
the DTD is never fetched. Callers pass complete bytes from a bounded read
(``source_policy.get(..., max_bytes=...)``), never a partially read body.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring as _defused_fromstring

from app.services import http_policy


class XmlCharsetError(ET.ParseError):
    """The document declares an encoding the parser cannot use (an unknown
    codec, a non-text codec such as rot13, or one Expat refuses such as
    utf-7). Malformed XML like any other ParseError."""


# Everything a bounded XML read and parse can refuse, besides HTTP/transport
# failures: malformed XML, unsafe XML, and a body refused by the read itself.
REJECTIONS: tuple[type[Exception], ...] = (ET.ParseError, DefusedXmlException, http_policy.BodyRejected)


def parse(data: bytes) -> ET.Element:
    """The document root. Raises ET.ParseError for malformed XML and a
    DefusedXmlException for entity declarations or external references. A
    declared encoding that cannot be used raises XmlCharsetError (a
    ParseError) instead of the codec's LookupError/UnicodeError/ValueError."""
    try:
        return _defused_fromstring(data, forbid_dtd=False, forbid_entities=True, forbid_external=True)
    except DefusedXmlException:
        raise  # a ValueError subclass: keep it ahead of the charset handler
    except (LookupError, ValueError) as exc:
        # UnicodeError is a ValueError. The codec's message can quote input, so it is not kept.
        raise XmlCharsetError(f"unusable declared encoding ({type(exc).__name__})") from None


def rejection_reason(exc: BaseException) -> str:
    """A fixed, log-safe code for a rejection; never the parser's message,
    which can quote the payload."""
    if isinstance(exc, DefusedXmlException):
        return "xml_unsafe"
    if isinstance(exc, ET.ParseError):
        return "xml_malformed"
    if isinstance(exc, http_policy.BodyTooLarge):
        return "xml_too_large"
    if isinstance(exc, http_policy.UnsupportedContentEncoding):
        return "xml_encoding_unsupported"
    return "xml_rejected"
