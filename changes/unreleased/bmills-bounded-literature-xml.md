### Literature security

- PubMed and Europe PMC XML is now parsed with entity declarations and external references refused, so a
  malicious or compromised provider response cannot expand entities or make the backend read local files or
  contact other hosts. Normal provider documents, including their standard DOCTYPE declarations, parse as before.
- Literature XML responses are now size-limited while they are read: 32 MiB per PubMed metadata response and
  16 MiB per Europe PMC full-text article (both far above measured real responses). The backend asks for
  uncompressed responses and refuses compressed ones instead of decompressing them, and it never follows a
  redirect while reading one. A response over its limit, compressed, malformed (including one that declares a
  character encoding that cannot be read) or unsafe counts as a failed PubMed search attempt (the search or AI Literature Review
  shows that source as failed, not as zero results) and as unavailable full text for a validation study, which
  can still be started by pasting the paper's text.

### Fixes

- PubMed searches that return many results no longer fail. PubMed metadata is now fetched in batches of 200
  papers; previously a search returning roughly 400 or more papers failed with an HTTP 414 error from NCBI. If any
  batch fails, no PubMed results from that search are kept, so partial metadata is never saved.
