### Lab Documents

- Lab Document uploads now go straight to storage the same way data file uploads do, on both GCP and
  AWS. A document is saved only when storage holds exactly the file that was sent. An upload storage
  cut short is refused with "Nothing was saved" and its bytes are removed, and the previous version
  stays as it was. Empty files are refused before anything is sent.
- An upload survives a server restart between sending and saving, and saving it twice returns the
  same document or version.
- On AWS, a multipart document's MD5 is read from the stored object and recorded shortly after it
  is saved.

### Upgrade notes

- AWS installations: run **Infrastructure > Components > Check for Infrastructure Updates** after
  updating. It adds a CORS rule to the working bucket that browser document uploads need. No IAM
  change is required. Pages loaded before the update are asked to reload before uploading a document.
  See [Lab Document uploads](docs/operations/lab-document-uploads.md).

### Fixes

- AWS Lab Document uploads no longer send to a single presigned PUT link with an uploader that could
  treat a larger file as finished after its first 8 MiB.
- Data file upload routes no longer accept a Lab Document or reference upload's ID.
