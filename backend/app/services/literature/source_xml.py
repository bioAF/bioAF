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

# Everything a bounded XML read and parse can refuse, besides HTTP/transport
# failures: malformed XML, unsafe XML, and a body refused by the read itself.
REJECTIONS: tuple[type[Exception], ...] = (ET.ParseError, DefusedXmlException, http_policy.BodyRejected)


def parse(data: bytes) -> ET.Element:
    """The document root. Raises ET.ParseError for malformed XML and a
    DefusedXmlException for entity declarations or external references."""
    return _defused_fromstring(data, forbid_dtd=False, forbid_entities=True, forbid_external=True)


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
