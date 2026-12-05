### Reference Datasets

- **Uploading reference files works on AWS** as it does on GCP. Each file is sent to its own storage
  upload (a GCS resumable session or S3 multipart parts) and confirmed on its own. A dataset becomes
  active (or awaits approval) only after every file is stored and bioAF knows the MD5 of exactly the
  stored bytes. While bioAF is still reading a large file's MD5 the page keeps checking instead of
  failing. A page loaded before the upgrade is asked to reload on AWS; on GCP it keeps working.
- **Importing a reference from a URL works on AWS** and no longer uses the server's disk. The
  download is staged in the references bucket in small pieces and removed when the import ends, so a
  very large genome or archive cannot fill the server. Each imported file may be up to 1.2 TiB, on GCP
  and AWS alike; a larger file is refused before anything is written.
  An interrupted download resumes where it stopped when bioAF can tell the source has not changed, and
  otherwise starts again from the beginning; it never mixes two versions of a file.
- After a restart, an import that was running continues by itself within about a minute. Restarting
  or upgrading bioAF while an import runs no longer fails it. If any
  staged piece of the download is missing it starts the download again instead of continuing.
- Every imported file is checked against its stored MD5 before the dataset is saved, the same way as
  an upload. **Finalize import** on the reference page keeps checking while those MD5s are read.
- **Cancel** on an import stops the download first, then removes what it had stored.

### Infrastructure

- **AWS:** the references bucket removes multipart uploads left incomplete for 7 days. bioAF already
  aborts the uploads it abandons; this is a fallback. Applied by the next AWS deploy.

### Fixes

- URL imports now fetch only from public addresses: private, internal and cloud metadata addresses are
  refused, every redirect is checked the same way, a password or token you supply is never sent to
  another site or to the MD5 file, and a source that stops sending times out instead of hanging.
- Archive imports stop when a file inside would land outside the dataset (`../`, absolute paths,
  backslashes, encoded paths), is a link or a device, or repeats another file's name (ignoring case
  and Unicode form). Nothing is written outside the dataset.
- **Abort** and **Cancel** are refused for a dataset that is active, awaiting approval, or deprecated,
  so they can no longer delete files a pipeline may be using. Aborting or failing an upload removes only that
  upload's own files.
- A URL import's **Source MD5 URL** can point to an `MD5SUMS` listing of many files: bioAF uses the
  line for the imported file and fails the import if the listing does not name it. Before, it always
  used the first line, so such an import failed with an MD5 mismatch. Fetching the MD5 file now
  waits out a burst of refused connections (up to about two minutes) instead of failing a finished
  download, and a download that keeps making progress is no longer failed by connection drops spread
  over a long transfer.
- A reference file whose declared MD5 does not match, or whose stored bytes change or vanish before
  the dataset is saved, now fails the dataset with *bioAF could not confirm the stored reference
  file ...* instead of saving it.
- Recovering a stuck dataset (**Finalize import**) now reports an error when storage refuses the
  listing, instead of treating it as empty, and never deletes the files it finds. It is refused while
  the import is still running, and it follows the same rules as the transfer itself: an upload is
  saved only with every declared file and matching declared MD5s, and an import only with every file
  it recorded. It can never save only some of a dataset's files.
- A reference is saved once even when two requests finish it at the same moment.
- **Destroy Storage** now waits for a reference import that was running when the server restarted.
  An imported file that bioAF cannot match to its import after a restart (including one recorded
  without an import) is kept, still holds Destroy Storage, and can be released by an administrator;
  nothing is deleted.
