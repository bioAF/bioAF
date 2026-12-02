"""Parse one PDF in its own process: PDF bytes on stdin, extracted metadata as JSON on stdout.

PDFium runs native code on untrusted PDFs, so the API process never parses one itself:
fulltext_service.parse_pdf (open-access copies) and upload_service.parse_in_worker (uploads) run this
module once per PDF through app/services/pdf_worker.py, which kills it on overrun or cancellation."""

import json
import os
import sys

from app.services.literature.extraction import extract_pdf_metadata

if __name__ == "__main__":
    # Native PDF code may print notices to stdout; only the result may go there.
    result_out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    json.dump(extract_pdf_metadata(sys.stdin.buffer.read()), result_out, default=str)
    result_out.close()
