# Lab Document uploads (GCP and AWS installations)

A browser upload of a Lab Document, or of a new version, goes straight to the installation's working
bucket through a provider upload session. Data files use the same protocol: a GCS resumable session
on GCP, an S3 multipart upload on AWS. bioAF saves the document only after storage confirms it holds
exactly as many bytes as the browser said it would send. An upload that storage cut short is refused,
nothing is saved, and its bytes are removed.

This page covers what changes on upgrade, the one infrastructure change AWS needs, and what to do
when an upload fails.

## What changes on upgrade

- **A restart loses nothing.** Everything needed to finish an upload is now in the database, not in
  the server's memory. A restart between upload and save no longer abandons the upload. Saving the
  same upload twice returns the same document or version. As before, an upload counts as a storage
  writer until it is saved or settled.
- **The size is checked before saving.** The upload is refused when the stored object's size differs
  from the declared size. The scientist sees *"The upload did not finish ... Nothing was saved. Upload
  the document again."* with an upload reference (`UPL-...`). The previous version of the document
  is unchanged.
- **Empty files are refused** before anything is sent.
- **Checksums, the same on every provider.** A document or version is saved only with the MD5 of
  exactly the bytes stored. Where storage reports a trustworthy MD5 when the upload lands (GCP), that
  is used. Where it does not (every AWS browser upload is multipart), bioAF reads the stored version
  before saving: at once for a file up to 64 MiB, otherwise in the `lab-document-digests` job (every
  minute, on its own schedule so it never delays upload settlement). Until then the page keeps
  confirming, and nothing is saved. No saved version ever waits for its checksum.
- **Where versions are stored.** A new version is saved at
  `lab-knowledge/documents/{document}/v{n}/{upload}/{file name}`: the upload's own path, written
  only if nothing is there, and tagged with the upload's identity. Two uploads saved as the same
  version number never share an object, and recovery after a failed save only reuses a copy tagged
  with that same upload. Existing versions are not moved.
- **Paused storage.** Saving a document copies bytes, so it is refused while an administrator has
  paused storage writes (for example during Destroy Storage), like data file filing.
- **Pages loaded before the upgrade.** On GCP they keep working. On AWS they are refused with *"This
  page is out of date ... Reload bioAF, then upload the document again."* They are never given the
  old single-PUT link, which could save a truncated document.
- **No size limit is added.** Provider limits still apply (S3: 10,000 parts; bioAF sizes parts so a
  file up to about 5 TiB fits).

## AWS: allow browser part uploads to the working bucket

On AWS the browser sends each part to a presigned link in the working bucket and must read the part's
`ETag`. That needs a CORS rule on the working bucket, which is added by this release's storage
definition (`aws_s3_bucket_cors_configuration.working`: `PUT`, `ETag` exposed, origins `*`, like the
existing ingest and references rules). CORS is browser policy, not authorization. The presigned link
remains the only grant, and the bucket stays private.

**Permission delta: none.** The `bioaf-app` role already holds `s3:*` on `bioaf-*` buckets in its
account, which includes `s3:PutBucketCORS`. No IAM change and no permission reconciliation is needed.

An application update never changes cloud infrastructure. After updating:

1. Open **Infrastructure > Components** and run **Check for Infrastructure Updates**.
2. Confirm the outcome lists the new working-bucket CORS configuration and no bucket replacement.
   The change only adds a resource. If anything would be deleted or replaced, bioAF lists it and
   does not apply it; stop and review.
3. Verify from your own machine:

   ```sh
   aws s3api get-bucket-cors --bucket bioaf-working-ORG-STACKUID
   ```

   Expect one rule with `AllowedMethods: ["PUT"]` and `ExposeHeaders: ["ETag"]`.

Until step 1 runs, AWS document uploads fail in the browser (the CORS preflight is refused). Nothing
is saved, and the abandoned upload is cancelled by bioAF within the hour. Data file and reference
uploads are not affected.

GCP needs no infrastructure change. Document uploads keep passing the browser's origin when the
resumable session is created, as data file uploads do.

## When an upload fails

| What the scientist sees | Meaning | Next step |
| --- | --- | --- |
| *The upload did not finish ... Nothing was saved.* (`upload_incomplete`) | Storage holds a different size than the file. | Upload again. The stored bytes are removed automatically. |
| *The upload has not finished sending.* (`upload_not_finished`) | Storage has not confirmed the last bytes yet. | The page keeps checking. Nothing to do. |
| *bioAF is checking the stored document ...* (`upload_verifying`) | bioAF is reading the stored bytes' MD5. | The page keeps checking. Nothing to do. |
| *bioAF could not confirm the stored document ... Nothing was saved.* (`upload_checksum_failed`) | The stored bytes changed, vanished, or could not be read after 5 attempts. | Upload again. The stored bytes are removed automatically. |
| *This page is out of date ...* (`client_upgrade_required`) | A page loaded before the upgrade, on AWS. | Reload the page. |
| A network error during upload on AWS | Usually the working-bucket CORS rule is missing. | Run **Check for Infrastructure Updates** (above). |

Server logs name the upload by its reference (`UPL-...`), never by its session link or upload ID.

## Rollback

The database change (migration 155) only adds nullable columns, so the previous release can run
against it. Do not roll an AWS installation back to the previous release's document uploader: on S3
it can save a truncated document. If you must run the previous release on AWS, do not upload Lab
Documents from the browser until you are back on this release. GCP is not affected. Leave the
working-bucket CORS rule in place: it grants nothing by itself.
