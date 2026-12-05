/**
 * Uploading a Reference Dataset from the browser: the same provider-session driver as data files and
 * Lab Documents, on every cloud.
 *
 * One upload-init records the dataset and opens one session per file. Each file is sent to its own
 * session (GCS chunks or S3 parts) and confirmed through its own reference upload routes: bioAF
 * answers only once storage holds exactly the file and the MD5 of the stored bytes is known. Then
 * the dataset is finalized; while bioAF is still reading stored MD5s it answers `upload_verifying`
 * and the page keeps checking. A failure or a stop aborts the dataset, so nothing half-saved stays.
 */
import { api, ApiError } from "@/lib/api";
import type { StorageSessionStart } from "@/lib/api";
import type { ReferenceUploadInitResponse, ReferenceUploadSlot } from "@/lib/types";

const REFERENCE_UPLOAD_CONTRACT = 2;
const CONFIRM_DELAYS_MS = [5_000, 10_000, 15_000, 30_000];

export interface ReferenceUploadMeta {
  name: string;
  version: string;
  category: string;
  scope: string;
  source_url?: string;
  description?: string;
}

export interface ReferenceUploadOptions {
  signal?: AbortSignal;
  /** Bytes sent of one file, as a percentage. */
  onFileProgress?: (file: File, pct: number) => void;
  onFileStart?: (file: File) => void;
  onFileDone?: (file: File) => void;
  /** bioAF has the bytes and is still confirming them (storage or MD5 not settled yet). */
  onConfirming?: () => void;
}

function wait(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("The operation was aborted.", "AbortError"));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("The operation was aborted.", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

async function finalize(referenceId: number, options: ReferenceUploadOptions): Promise<void> {
  let confirming = false;
  for (let attempt = 0; ; attempt++) {
    try {
      await api.post(`/api/references/${referenceId}/upload-complete`, undefined, { signal: options.signal });
      return;
    } catch (error) {
      if (!(error instanceof ApiError) || error.code !== "upload_verifying") throw error;
      if (!confirming) {
        confirming = true;
        options.onConfirming?.();
      }
      await wait(CONFIRM_DELAYS_MS[Math.min(attempt, CONFIRM_DELAYS_MS.length - 1)], options.signal);
    }
  }
}

function sessionStart(slot: ReferenceUploadSlot): StorageSessionStart {
  return { upload_token: slot.upload_token, signed_url: slot.session_url, upload: slot.upload ?? null };
}

/** Upload every file of a new Reference Dataset and finalize it. Returns the reference id. */
export async function uploadReferenceFiles(
  files: File[],
  meta: ReferenceUploadMeta,
  options: ReferenceUploadOptions = {},
): Promise<number> {
  const init = await api.post<ReferenceUploadInitResponse>(
    "/api/references/upload-init",
    {
      ...meta,
      contract_version: REFERENCE_UPLOAD_CONTRACT,
      files: files.map((f) => ({
        filename: f.name,
        size_bytes: f.size,
        ...(f.type ? { content_type: f.type } : {}),
      })),
    },
    { signal: options.signal },
  );
  const referenceId = init.reference_id;
  try {
    // Slots come back in the order the files were declared (names may be normalized by bioAF).
    const byName = new Map(init.uploads.map((u) => [u.filename, u]));
    for (const [index, file] of files.entries()) {
      const slot = init.uploads.length === files.length ? init.uploads[index] : byName.get(file.name);
      if (!slot) throw new Error(`Server did not return a session URL for ${file.name}`);
      const base = `/api/references/${referenceId}/uploads/${encodeURIComponent(slot.upload_token ?? "")}`;
      options.onFileStart?.(file);
      await api.uploadToSession(
        file,
        {
          issued: sessionStart(slot),
          idOf: (answer) => String(answer.upload_token),
          partsPath: () => `${base}/parts`,
          completePath: () => `${base}/complete`,
          completeBody: (_id, parts) => (parts ? { parts } : {}),
          cancelPath: () => `${base}/cancel`,
        },
        {
          signal: options.signal,
          onProgress: (pct) => options.onFileProgress?.(file, pct),
          onConfirming: options.onConfirming,
        },
      );
      options.onFileDone?.(file);
    }
    await finalize(referenceId, options);
    return referenceId;
  } catch (error) {
    try {
      await api.post(`/api/references/${referenceId}/abort`);
    } catch {
      // best-effort: settlement still ends every session bioAF recorded
    }
    throw error;
  }
}

/**
 * Finalize an import whose bytes are stored (recover-finalize). While bioAF is still reading stored
 * MD5s it answers `upload_verifying`; keep checking until it finishes or the caller stops.
 */
export async function finalizeReferenceImport(
  referenceId: number,
  options: { signal?: AbortSignal; delaysMs?: number[] } = {},
): Promise<void> {
  const delays = options.delaysMs ?? CONFIRM_DELAYS_MS;
  for (let attempt = 0; ; attempt++) {
    try {
      await api.post(`/api/references/${referenceId}/recover-finalize`);
      return;
    } catch (error) {
      if ((error as { code?: string } | null)?.code !== "upload_verifying") throw error;
      await wait(delays[Math.min(attempt, delays.length - 1)], options.signal);
    }
  }
}
