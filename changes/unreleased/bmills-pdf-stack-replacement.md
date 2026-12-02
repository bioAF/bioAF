### Literature and Plot Archive

- Read uploaded and open-access literature PDFs and render Plot Archive PDF thumbnails with PDFium (pypdfium2)
  instead of PyMuPDF. PyMuPDF and its required `pymupdf4llm` and `pymupdf-layout` packages are licensed AGPL-3.0 or
  commercially, and are no longer installed in the backend image; `onnxruntime` and three other packages that only
  they required are gone too.
- Keep the extracted title, authors, DOI, publication date, page count, `[Page N]` markers and first-20-page text
  limit, and the thumbnail size (150 DPI, longest edge at most 1280 pixels). Extracted text can differ slightly in
  whitespace, and ligatures such as "ﬁ" now read as "fi".

### Fixes

- Find the abstract of papers whose next section heading carries its number on the same line ("1 Introduction"),
  as LaTeX papers do; those papers previously had no abstract, or one ending in a stray section number.
- Parse uploaded literature PDFs in a worker thread, so an upload no longer pauses other requests while it is read.
