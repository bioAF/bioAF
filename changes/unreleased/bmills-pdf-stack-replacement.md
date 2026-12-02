### Literature and Plot Archive

- Read uploaded and open-access literature PDFs and render Plot Archive PDF thumbnails with PDFium (pypdfium2)
  instead of PyMuPDF. PyMuPDF and its required `pymupdf4llm` and `pymupdf-layout` packages are licensed AGPL-3.0 or
  commercially, and are no longer installed in the backend image; `onnxruntime` and three other packages that only
  they required are gone too.
- Keep the extracted title, authors, DOI, publication date, page count, `[Page N]` markers and first-20-page text
  limit, and the thumbnail size (150 DPI, longest edge at most 1280 pixels). Extracted text can differ slightly in
  whitespace and in a few symbols: ligatures such as "ﬁ" now read as "fi", a symbol the PDF does not map to a
  character shows as "�" where it was previously dropped, and some rare math symbols (for example "⊤") are lost.

### Fixes

- Find the abstract of papers whose next section heading carries its number on the same line ("1 Introduction"),
  as LaTeX papers do; those papers previously had no abstract, or one ending in a stray section number.
- Read and render every PDF in a separate, time-limited process (at most 60 seconds, a few at a time), so a slow or
  broken PDF can no longer pause or crash the API. An upload whose PDF cannot be read in time still succeeds with
  the details you enter, and a thumbnail that cannot be rendered is skipped.
