### Lab Documents

- Lab Document uploads now go straight to storage the same way data file uploads do, on both GCP and
  AWS. A document is saved only when storage holds exactly the file that was sent. An upload storage
  cut short is refused with "Nothing was saved" and its bytes are removed, and the previous version
  stays as it was. Empty files are refused before anything is sent.
- An upload survives a server restart between sending and saving, and saving it twice returns the
  same document or version.
- Cancelling a document upload stops it and saves nothing, including while bioAF is still confirming
  or checking it. Stopping a data file upload while bioAF confirms it also cancels it.
- Every saved document and version carries its MD5 on every storage provider. When storage does
  not report one (every AWS browser upload), bioAF reads the stored bytes before saving, and the
  upload keeps confirming until it has. Stored bytes that change or cannot be read are not saved.

### Upgrade notes

- AWS installations: run **Infrastructure > Components > Check for Infrastructure Updates** after
  updating. It adds a CORS rule to the working bucket that browser document uploads need; the rule
  itself needs no IAM change. Pages loaded before the update are asked to reload before uploading a
  document.
  See [Lab Document uploads](docs/operations/lab-document-uploads.md).
- AWS installations: run `./install-aws.sh --reconcile-permissions` from this release to replace the
  `bioaf-app` policies. Until then, deploying compute fails with an `iam:PassRole` access denial. See
  [AWS permissions reconciliation](docs/operations/aws-permissions-reconcile.md).

### Fixes

- AWS Lab Document uploads no longer send to a single presigned PUT link with an uploader that could
  treat a larger file as finished after its first 8 MiB.
- Data file upload routes no longer accept a Lab Document or reference upload's ID.
- On AWS, **Infrastructure > Components** no longer keeps **Initialize Infrastructure** disabled with
  "AWS credentials must be configured" after setup configured them: it now checks the installation's
  own cloud, as the server's bootstrap check does.
- On AWS, deploying compute no longer fails creating the image build project with an `iam:PassRole`
  access denial. The installer's policies checked a role's ownership tag with a key AWS does not
  evaluate for passing a role, so no role could be passed to EKS, EC2 or CodeBuild. A role tagged
  `bioaf:protected=true` can no longer be passed either.
