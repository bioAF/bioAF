### Fixes

- **Destroy Storage** now removes every stored version from a versioned bucket before removing the
  bucket, on both AWS and GCP: historical versions, S3 delete markers, and objects stored before
  versioning was turned on. On AWS it previously deleted only current objects, left their history
  behind, and failed with `BucketNotEmpty`. bioAF confirms a bucket is empty by listing it again
  before Terraform runs.
- While emptying a bucket, Destroy Storage checks again before each batch of deletions that the
  bucket is still this installation's. If it no longer matches bioAF's records, Destroy Storage stops
  and deletes nothing more from it.
- If storage refuses to delete some versions (a retention policy, Object Lock, or a hold), Destroy
  Storage stops and says how many were refused and how many were deleted. Uploads stay paused, and
  running it again continues from where it stopped. Deletions whose answer was lost, or that happened
  just before a restart, are confirmed by listing the bucket again and are counted once. A file is
  marked as lost only when nothing readable remains at its location, not when only an older version
  was removed, and is marked as stored again if a later deletion makes an older version readable.
  The final result counts the versions deleted by every run. One run spends at most 30 minutes
  emptying a bucket; run it again to continue.
- Inviting a user now reports the account and the invitation email separately: sent, not sent
  because email (SMTP) is not set up, or failed. Without SMTP, the invite result names the next
  steps (**Set Password Manually**, then **Activate**), and the new account appears in the list
  without reloading the page. **Resend Invite** no longer says "Invitation resent" when no email went
  out. Signing in to an account that is not yet active now says an administrator can activate it.
- When bioAF cannot tell which cloud it runs on, it no longer assumes Google Cloud. The **Cluster
  Status** card, the stack labels on **Infrastructure > Components**, storage wording, the dashboard,
  and **Settings > Integrations** use neutral wording, no cloud's settings are read, and **Deploy**
  waits until the cloud is known. **Integrations** offers **Retry**. On AWS, the Cluster Status card
  names AWS instead of Google Cloud.
- Resuming setup with cloud credentials already saved and validated shows them as **Configured**,
  with **Continue** and **Edit**, instead of asking for them again. If the saved settings cannot be
  read, setup offers **Retry** instead of a form, and nothing can be saved until they are read.
- Choosing **Do this later** for infrastructure during setup no longer says a deployment has
  started. It says infrastructure was deferred and links to **Infrastructure**, or shows the state of
  a deployment that already exists.
- After setup requests a deployment, the last setup step shows the deployment's recorded state
  (queued, running, finished, or didn't finish) instead of always saying it has started. If the
  request's answer is lost, setup checks the recorded deployments instead of saying nothing was
  created, and trying again cannot start a second deployment. While that is still unconfirmed,
  setup does not offer **Do this later**, so it never says nothing was deployed. Instead it offers
  **Check again** and lists recent deployments, each with **View details**.
- Setup no longer assumes Google Cloud when it cannot tell which cloud it runs on: the credentials
  step offers **Retry** and **Do this later** instead of a Google Cloud form.
