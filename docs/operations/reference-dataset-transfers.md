# Reference Dataset transfers (GCP and AWS installations)

Reference Datasets reach the installation's references bucket three ways: a browser upload, an
import from a URL, or recovery of a dataset whose files are already stored. All three now follow the
same contract on GCP and AWS:

- A dataset becomes active (or awaits approval) **once**, and only after every file is stored, its
  MD5 is known, and it is still exactly the version whose MD5 was established.
- Each file's MD5 is storage's own trustworthy MD5 when it reports one (GCS, or a single-part S3
  object); otherwise bioAF reads the stored version (at once up to 64 MiB, otherwise in the
  `upload-digests` job). An S3 multipart ETag is never used as an MD5. Until every MD5 is known the
  dataset stays **Uploading** and the page keeps checking.
- Each upload, import or recovery is one **transfer operation**. Its token is the last segment of
  the dataset's storage path, so only that operation ever writes there, and bioAF only ever deletes
  objects under that path.

This page covers what changes on upgrade, the infrastructure each cloud needs (no change), and what
to do when a transfer fails.

## What changes on upgrade

- **Browser uploads use provider sessions on both clouds.** Each file is sent to its own GCS
  resumable session or S3 multipart upload and confirmed on its own. A page loaded before the upgrade
  still works on GCP; on AWS it is told to reload (`client_upgrade_required`) and nothing is left
  behind.
- **URL imports no longer use the server's disk.** The download is staged in the references bucket in
  chunks of at most 8 MiB under `_staging/reference-imports/{operation}/`, which is removed once the
  import finishes, fails, or is cancelled. Memory holds one chunk.
- **Each imported file may be up to 1.2 TiB** (1,342,177,280,000 bytes), on GCP and AWS alike. This is
  bioAF's own limit, not the cloud's: on AWS a file is written in at most 10,000 parts (S3's part
  limit) of at most 128 MiB each, so that two imports at once stay well inside the backend's memory.
  bioAF learns each file's exact size before writing it (for a `.gz` file by decompressing it once
  to count), and refuses a larger file with a plain message before writing anything. Part size is
  8 MiB, or the file size divided by 10,000 when that is larger.
- **An interrupted AWS upload is cleaned up.** The id of each S3 multipart upload an import starts is
  recorded on the file's upload record before any part is sent. The import's next run aborts it
  before writing again, and settlement aborts it when the import fails or is cancelled. As a
  fallback, the references bucket removes multipart uploads still incomplete after 7 days (longer
  than a browser upload session lives).
- **Cancel stops an import promptly**, also while a compressed file is expanding: the import checks
  for a cancel every 8 MiB it writes.
- **URL imports only reach public addresses.** `http(s)` only, no user name or password in the URL,
  every address the host resolves to must be public (private, loopback, link-local and cloud metadata
  addresses are refused), every redirect is checked the same way (at most five), a credential the user
  supplied is never sent to another host or to the MD5 file, and proxies from the server's
  environment are not used. A source that sends nothing for 60 seconds times out; there is no limit on
  total download time.
- **An interrupted download resumes** from the last staged chunk. bioAF resumes only when it can tell
  the source has not changed (a strong ETag or Last-Modified date, or else a matching
  `Content-Range` start and total length); otherwise it starts again from byte zero. An optional
  upstream MD5 file is checked against the whole download before any file is written.
- **Archives are checked file by file.** Names that leave the dataset (`../`, absolute paths,
  backslashes, encoded `%2e%2e`), links, devices, and two names that are equal ignoring case or
  Unicode form stop the import. Nothing is written outside the dataset.
- **A restart loses nothing.** A browser upload, an import, and a recovery keep their state in the
  database. After a restart an interrupted import is picked up within about a minute by the upload
  settlement job and continues where it stopped. Until it finishes or is cancelled it counts as a
  storage writer, so **Destroy Storage** waits for it.
- **Abort and cancel only remove the dataset's own unsaved files.** Both are refused for a dataset
  that is active, awaiting approval or deprecated (it may be in use). Cancelling an import stops the
  download first, then removes its files.
- **A dataset is saved exactly once.** Every path that saves it (upload, import, recovery) and every
  path that removes it (abort, cancel) takes a lock on the dataset row and re-checks its status.
- **Recovery (Finalize import) follows the transfer's own rules.** A browser upload is finalized by
  the upload's completion (every declared file received and verified, declared MD5s equal). An import
  is finalized from the files its operation recorded, and only after extraction finished; it is
  refused (409) while the import is running or being cancelled (that import continues by itself).
  Only a dataset stuck before the upgrade, with neither record, is finalized from the bucket listing.
- **One worker owns an import at a time.** Each import write proves the worker still holds the
  import's lease; a worker whose lease was taken over stops without removing anything. A resume whose
  staged pieces no longer cover the downloaded offset starts the download again.
- **Staging cleanup is retried.** If storage refuses to remove a staged chunk, bioAF retries the
  removal about every minute after the import has completed or failed, until none remain.
- **Existing datasets are unchanged.** Datasets created before the upgrade (their path ends in eight
  characters instead of the operation token) keep their files, aliases and MD5 manifests. MD5s in new
  manifests are hex; older ones may be base64, and bioAF compares both. Recovering an older dataset
  records its files without gaining any right to delete them.
- The checksum job was renamed from `lab-document-digests` to `upload-digests` (same schedule); its
  errors log as `Upload digest error`.

## Infrastructure

AWS: the references bucket gains a lifecycle rule that aborts multipart uploads still incomplete
after 7 days (applied by the next AWS deploy; nothing else in the bucket expires). GCP: no change. The AWS references bucket already allows browser `PUT` with the `ETag` header exposed,
which multipart part uploads need. On GCP the browser's origin travels with each resumable session.
The application's storage permissions already cover what transfers use: create (including
create-only), read of a pinned version, list, and delete of a pinned version.

## When a transfer fails

| What the scientist sees | Meaning | Next step |
| --- | --- | --- |
| *The upload has not finished sending.* (`upload_not_finished`) | Storage has not confirmed a file's last bytes yet. | The page keeps checking. |
| *bioAF is checking the stored reference files ...* (`upload_verifying`) | bioAF is reading stored MD5s. | The page keeps checking (also on **Finalize import**). |
| *The upload did not finish ... Nothing was saved.* (`upload_incomplete`) | Storage holds a different size than the file. | Upload the reference again. The stored bytes are removed automatically. |
| *bioAF could not confirm the stored reference file ...* (`upload_checksum_failed`) | A declared MD5 did not match, or the bytes changed, vanished, or could not be read after 5 attempts. The dataset is **Failed**. | Upload or import again under a new version. Its unsaved files are removed automatically. |
| *Only http:// and https:// URLs ...*, *... is not a public address*, *... resolves to a non-public address* (`url_not_allowed`) | The URL or a redirect points somewhere bioAF does not fetch from. | Use a public URL. |
| *md5 mismatch: expected ... got ...* | The upstream MD5 file disagrees with the download. | Check the URLs and import again. Nothing was saved. |
| *Storage writes were paused; nothing was imported.* | An administrator paused storage writes when the import (re)started. | Import again after writes reopen. |
| *The file name ... is not allowed* or *appears more than once* | A file or archive member name would leave the dataset or collide. | Rename the files and try again. |

Server logs name uploads by their reference (`UPL-...`) and imports by their operation; never by a
session link, part link or credential.

An imported file whose import operation is missing or cannot be found after a restart is marked
`recovery_required` and keeps counting as a writer. Nothing is deleted for it. Cancel the dataset's
import, or release the writer from **Destroy Storage** after checking the bucket.

## Rollback

Migration 157 only adds nullable columns and two tables, so the previous release can run against it.
On the previous release, reference uploads go back to GCS-only resumable sessions (AWS browser
uploads fail as before), URL imports go back to staging on the server's disk without the URL checks,
and imports that were running when you rolled back do not resume: cancel them from the reference page.
Datasets finalized on this release stay readable. Do not mark a dataset active by hand: its files'
MD5s may not be verified.
