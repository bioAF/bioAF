// Provider-appropriate object-storage display strings (stage 8). Keyed by the
// storage backend the install resolves to (from /stack-options): gcs on GCP,
// s3 on AWS. Anything else (nfs/unknown/undefined) falls back to GCS so a GCP
// install renders exactly as before.

export interface StorageDisplay {
  label: string; // "GCS" / "S3"
  uriScheme: string; // "gs://" / "s3://"
  cliCopy: string; // "gsutil cp" / "aws s3 cp"
}

export function storageDisplay(backend: string | undefined): StorageDisplay {
  if (backend === "s3") {
    return { label: "S3", uriScheme: "s3://", cliCopy: "aws s3 cp" };
  }
  return { label: "GCS", uriScheme: "gs://", cliCopy: "gsutil cp" };
}

/** Neutral wording while the install's storage backend is not known: no scheme or CLI to offer. */
export const UNKNOWN_STORAGE: StorageDisplay = { label: "object storage", uriScheme: "", cliCopy: "" };

/** The display strings for the install's resolved stack option, or neutral ones when unknown. */
export function optionStorageDisplay(option: { storage_backend: string } | null | undefined): StorageDisplay {
  return option ? storageDisplay(option.storage_backend) : UNKNOWN_STORAGE;
}
