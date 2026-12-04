import { logError } from "@/lib/errorReporting";
import { getToken } from "./auth";
import { expireSession, sessionGeneration, sessionSignal } from "./session";
import { apiUrl } from "./apiUrl";
import { abortError, isAbortError, linkSignals } from "./abort";
import {
  isMaintenanceBody,
  reportMaintenance,
  type MaintenanceInfo,
} from "@/lib/maintenance";

const MAINTENANCE_MESSAGE =
  "bioAF is finishing an upgrade. Try again in a minute.";
const UPGRADE_FAILED_MESSAGE =
  "bioAF’s last upgrade failed. An administrator needs to review the failure and retry.";
const RATE_LIMIT_MESSAGE = "Too many requests. Please wait and try again.";
const INVALID_RESPONSE_MESSAGE =
  "The server sent a response bioAF could not read. Try again.";

/** What a request refused during maintenance says: a failed upgrade is not one that is finishing. */
function maintenanceMessage(body: MaintenanceInfo): string {
  return body.reason === "upgrade_failed"
    ? UPGRADE_FAILED_MESSAGE
    : MAINTENANCE_MESSAGE;
}

export { apiBaseUrl, apiUrl } from "./apiUrl";
export { isAbortError } from "./abort";

export interface ApiErrorExtras {
  /** The parsed error body, for feature wrappers that read nested conflict payloads. */
  body?: unknown;
  /** Seconds from a Retry-After header, when the server sent one. */
  retryAfter?: number | null;
}

export class ApiError extends Error {
  body: unknown;
  retryAfter: number | null;

  constructor(
    public status: number,
    message: string,
    // Machine-readable error code and structured payload from the domain-error
    // envelope ({detail, code, details}), so callers can react programmatically
    // (e.g. offer to drop samples that blocked a pipeline launch).
    public code?: string,
    public details?: Record<string, unknown>,
    extras: ApiErrorExtras = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.body = extras.body;
    this.retryAfter = extras.retryAfter ?? null;
  }
}

function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) throw abortError();
}

/**
 * The session a request belongs to. Its signal aborts when the caller cancels or the session ends;
 * anything that settles after the session changed (an answer, a body, a retry, a re-issued
 * credential) is treated as cancelled and never reaches the next session.
 */
interface Owner {
  generation: number;
  signal: AbortSignal;
  release: () => void;
}

function own(callerSignal?: AbortSignal): Owner {
  const generation = sessionGeneration();
  const { signal, release } = linkSignals(callerSignal, sessionSignal());
  return { generation, signal, release };
}

function assertOwned(owner: Owner): void {
  if (owner.signal.aborted || owner.generation !== sessionGeneration()) throw abortError();
}

/** Run `work` owned by the current session; its result is discarded if the session changed. */
async function owned<T>(callerSignal: AbortSignal | undefined, work: (owner: Owner) => Promise<T>): Promise<T> {
  const owner = own(callerSignal);
  try {
    const result = await work(owner);
    assertOwned(owner);
    return result;
  } finally {
    owner.release();
  }
}

// Map known structured error codes to a readable sentence.
const ERROR_CODE_MESSAGES: Record<string, string> = {
  review_in_progress:
    "A review is already in progress for this. Wait for it to finish (or refresh) before starting another.",
};

/** The readable message an error body carries, or null when it carries none. */
function readErrorMessage(body: unknown): string | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) {
    return null;
  }
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === "string") {
    return ERROR_CODE_MESSAGES[detail] ?? detail;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((e: { msg?: string }) => e?.msg ?? "Validation error")
      .join("; ");
  }
  // Object-shaped detail (e.g. structured 409 conflicts carry a nested code
  // plus extra fields). Prefer the nested code's friendly message, then the
  // raw nested string, before falling back to the generic message.
  if (detail && typeof detail === "object") {
    const nested = (detail as { detail?: unknown }).detail;
    if (typeof nested === "string") {
      return ERROR_CODE_MESSAGES[nested] ?? nested;
    }
  }
  return null;
}

export function extractErrorMessage(body: { detail?: unknown }): string {
  return readErrorMessage(body) ?? "Request failed";
}

function parseRetryAfter(value: string | null | undefined): number | null {
  if (!value) return null;
  const seconds = Number(value);
  return Number.isFinite(seconds) && seconds >= 0 ? seconds : null;
}

interface FailedResponse {
  status: number;
  /** The parsed body, or undefined when it was not JSON. */
  body: unknown;
  retryAfter: string | null;
  /** The token the request was sent with: a 401 ends the session only if it is still current. */
  sentToken: string | null;
  /** The first words of the fallback message, e.g. "Request failed". */
  fallback: string;
}

/**
 * The shared status policy for every application request, whatever carried it: session expiry,
 * maintenance, rate limiting, and the readable message of any other failure.
 */
function errorForResponse(failed: FailedResponse): ApiError {
  const { status, body, sentToken, fallback } = failed;
  const retryAfter = parseRetryAfter(failed.retryAfter);

  if (status === 401) {
    expireSession(sentToken);
  }
  if (status === 503 && isMaintenanceBody(body)) {
    reportMaintenance(body);
    return new ApiError(503, maintenanceMessage(body), "maintenance", undefined, {
      body,
      retryAfter,
    });
  }

  const envelope =
    typeof body === "object" && body !== null && !Array.isArray(body)
      ? (body as { code?: unknown; details?: unknown })
      : {};
  const code = typeof envelope.code === "string" ? envelope.code : undefined;
  const details =
    typeof envelope.details === "object" &&
    envelope.details !== null &&
    !Array.isArray(envelope.details)
      ? (envelope.details as Record<string, unknown>)
      : undefined;

  const message =
    readErrorMessage(body) ??
    (status === 401
      ? "Unauthorized"
      : status === 429
        ? RATE_LIMIT_MESSAGE
        : `${fallback} (HTTP ${status}).`);
  return new ApiError(status, message, code, details, { body, retryAfter });
}

function invalidResponse(status: number): ApiError {
  return new ApiError(status, INVALID_RESPONSE_MESSAGE, "invalid_response");
}

// --- fetch adapter -------------------------------------------------------------------------

export interface RequestControls {
  signal?: AbortSignal;
  /**
   * Sent as the Idempotency-Key header: retries of one confirmed action reuse it, so the server
   * replays the same operation instead of starting another (ADR-050).
   */
  idempotencyKey?: string;
}

interface SendOptions extends RequestControls {
  method?: string;
  /** A JSON request body. Sent only when truthy, as the client always has. */
  json?: unknown;
  /** Sent as JSON's Content-Type even without a body, as the client always has. */
  jsonContentType?: boolean;
  /** A multipart body; the browser sets the boundary. */
  form?: FormData;
  /** An Accept header, e.g. text/event-stream. */
  accept?: string;
  fallback?: string;
}

/** Send an application request and apply the status policy. The body is left unread. */
async function send(path: string, owner: Owner, options: SendOptions = {}): Promise<Response> {
  const url = apiUrl(path);
  assertOwned(owner);
  const sentToken = getToken();
  const headers: Record<string, string> = {};
  if (options.jsonContentType || options.json) {
    headers["Content-Type"] = "application/json";
  }
  if (options.accept) {
    headers["Accept"] = options.accept;
  }
  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }
  if (sentToken) {
    headers["Authorization"] = `Bearer ${sentToken}`;
  }

  const response = await fetch(url, {
    method: options.method ?? "GET",
    headers,
    body: options.form ?? (options.json ? JSON.stringify(options.json) : undefined),
    signal: owner.signal,
  });
  assertOwned(owner);

  if (!response.ok) {
    const body = await readErrorBody(response);
    // The session may have ended while the body was read: its status policy (maintenance,
    // expiry) must not reach the next session.
    assertOwned(owner);
    throw errorForResponse({
      status: response.status,
      body,
      retryAfter: response.headers?.get?.("Retry-After") ?? null,
      sentToken,
      fallback: options.fallback ?? "Request failed",
    });
  }
  return response;
}

/** The parsed error body, or undefined when it is missing or not JSON. Throws only a cancellation. */
async function readErrorBody(response: Response): Promise<unknown> {
  try {
    // Read the text and parse it, so an HTML error page cannot fail the read itself.
    if (typeof response.text === "function") {
      return parseJsonText(await response.text());
    }
    return await response.json();
  } catch (error) {
    if (isAbortError(error)) throw error;
    return undefined;
  }
}

async function readJson<T>(response: Response): Promise<T> {
  if (response.status === 204) {
    return undefined as T;
  }
  try {
    return (await response.json()) as T;
  } catch (error) {
    if (isAbortError(error)) throw error;
    throw invalidResponse(response.status);
  }
}

function fetchJson<T>(path: string, options: SendOptions = {}): Promise<T> {
  return owned(options.signal, async (owner) =>
    readJson<T>(await send(path, owner, { ...options, jsonContentType: true })),
  );
}

async function uploadFile<T>(
  path: string,
  file: File,
  extraFields?: Record<string, string>,
  controls: RequestControls = {},
): Promise<T> {
  const formData = new FormData();
  formData.append("file", file);
  if (extraFields) {
    for (const [key, value] of Object.entries(extraFields)) {
      formData.append(key, value);
    }
  }
  return owned(controls.signal, async (owner) =>
    readJson<T>(
      await send(path, owner, { method: "POST", form: formData, fallback: "Upload failed" }),
    ),
  );
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortError());
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(abortError());
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * Whether a failed read is worth repeating: a network failure or a server error. Cancellation,
 * unreadable responses, session expiry, refusals, rate limiting, and maintenance are not.
 */
export function isTransientFailure(error: unknown): boolean {
  if (isAbortError(error)) return false;
  if (error instanceof ApiError) {
    return error.status >= 500 && error.code !== "maintenance";
  }
  // fetch rejects with a TypeError when the network fails.
  return error instanceof TypeError;
}

async function fetchWithRetry<T>(
  path: string,
  retries = 3,
  delayMs = 2000,
  controls: RequestControls = {},
): Promise<T> {
  // The whole retry sequence belongs to one session: a later attempt never sends a credential
  // from a session that started after the first.
  return owned(controls.signal, async (owner) => {
    for (let attempt = 0; attempt <= retries; attempt++) {
      try {
        assertOwned(owner);
        return await fetchJson<T>(path, { signal: owner.signal });
      } catch (err) {
        const isLastAttempt = attempt === retries;
        if (isLastAttempt || !isTransientFailure(err)) throw err;
        await sleep(delayMs, owner.signal);
      }
    }
    throw new Error("Unreachable");
  });
}

/** A filename from Content-Disposition, preferring the RFC 5987 `filename*` form. */
export function filenameFromDisposition(header: string | null | undefined): string | null {
  if (!header) return null;
  const extended = header.match(/filename\*\s*=\s*(?:UTF-8|utf-8)?''([^;\n]+)/);
  if (extended) {
    try {
      return decodeURIComponent(extended[1].trim().replace(/^"|"$/g, ""));
    } catch {
      // fall through to the plain form
    }
  }
  const plain = header.match(/filename\s*=\s*"?([^";\n]+)"?/);
  return plain ? plain[1].trim() : null;
}

export interface BlobRequest extends RequestControls {
  method?: "GET" | "POST";
  body?: unknown;
  /** Used when the response does not name the file. */
  filename?: string;
}

export interface BlobResult {
  blob: Blob;
  filename: string;
}

function fetchBlob(path: string, options: BlobRequest = {}): Promise<BlobResult> {
  return owned(options.signal, (owner) => readBlob(path, owner, options));
}

async function readBlob(path: string, owner: Owner, options: BlobRequest): Promise<BlobResult> {
  const response = await send(path, owner, {
    method: options.method ?? "GET",
    json: options.body,
    fallback: "Download failed",
  });
  const blob = await response.blob();
  assertOwned(owner);
  const filename =
    filenameFromDisposition(response.headers?.get?.("Content-Disposition")) ??
    options.filename ??
    "download";
  return { blob, filename };
}

/** Hand a blob to the browser as a download. */
export function saveBlob(blob: Blob, filename: string): void {
  const blobUrl = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = blobUrl;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(blobUrl);
}

async function downloadFile(
  path: string,
  method: "GET" | "POST" = "GET",
  body?: unknown,
  options: Omit<BlobRequest, "method" | "body"> = {},
): Promise<void> {
  await owned(options.signal, async (owner) => {
    const { blob, filename } = await readBlob(path, owner, { ...options, method, body });
    // Nothing is saved for a cancelled download or one whose session has ended.
    assertOwned(owner);
    saveBlob(blob, filename);
  });
}

export interface TextRequest extends RequestControls {
  method?: "GET" | "POST";
  body?: unknown;
}

export function fetchText(path: string, options: TextRequest = {}): Promise<string> {
  return owned(options.signal, async (owner) => {
    const response = await send(path, owner, {
      method: options.method ?? "GET",
      json: options.body,
    });
    return response.text();
  });
}

export interface StreamRequest extends RequestControls {
  method?: "GET" | "POST";
  body?: unknown;
  accept?: string;
}

/**
 * An application request whose response is read as a stream (SSE). The status policy applies
 * before the stream opens; the body is returned unread.
 */
async function openStream(path: string, options: StreamRequest = {}): Promise<Response> {
  // Not released: the stream is read after this returns, and ending the session (or the caller
  // cancelling) must still abort it. The listeners go with the session's signal when it ends.
  const owner = own(options.signal);
  try {
    return await send(path, owner, {
      method: options.method ?? "GET",
      json: options.body,
      jsonContentType: options.body !== undefined,
      accept: options.accept,
    });
  } catch (error) {
    owner.release();
    throw error;
  }
}

// --- XHR adapter (upload progress) ---------------------------------------------------------

export interface SignedUploadOptions extends RequestControls {
  projectId?: number;
  experimentId?: number;
  sampleId?: number;
  isGlobal?: boolean;
  filename?: string;
  onProgress?: (pct: number) => void;
  /** Bytes per GCS chunk; defaults by file size. */
  chunkSize?: number;
  /** Called when storage has not yet confirmed the whole file and bioAF keeps checking (W8). */
  onConfirming?: () => void;
}

interface XhrOptions extends RequestControls {
  method: string;
  url: string;
  headers?: Record<string, string>;
  body: XMLHttpRequestBodyInit;
  onProgress?: (pct: number) => void;
}

interface XhrResult {
  status: number;
  responseText: string;
  retryAfter: string | null;
  /** The stored part's ETag (S3 multipart parts). */
  etag: string | null;
  /** The bytes a GCS resumable session has kept so far ("bytes=0-N"). */
  range: string | null;
}

/**
 * Send with XMLHttpRequest for upload progress. Settles once: on load, on network failure, or as
 * a cancellation when the signal aborts, after which no handler fires.
 */
function sendXhr(options: XhrOptions): Promise<XhrResult> {
  return new Promise((resolve, reject) => {
    if (options.signal?.aborted) {
      reject(abortError());
      return;
    }
    const xhr = new XMLHttpRequest();
    const detach = () => {
      xhr.upload.onprogress = null;
      xhr.onload = null;
      xhr.onerror = null;
      xhr.onabort = null;
      options.signal?.removeEventListener("abort", onAbort);
    };
    const onAbort = () => {
      detach();
      xhr.abort();
      reject(abortError());
    };

    xhr.open(options.method, options.url);
    for (const [name, value] of Object.entries(options.headers ?? {})) {
      xhr.setRequestHeader(name, value);
    }
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && options.onProgress) {
        options.onProgress(Math.round((e.loaded / e.total) * 100));
      }
    };
    xhr.onload = () => {
      detach();
      resolve({
        status: xhr.status,
        responseText: xhr.responseText,
        retryAfter: xhr.getResponseHeader?.("Retry-After") ?? null,
        etag: xhr.getResponseHeader?.("ETag") ?? null,
        range: xhr.getResponseHeader?.("Range") ?? null,
      });
    };
    xhr.onerror = () => {
      detach();
      reject(new TypeError("Network error during upload"));
    };
    xhr.onabort = () => {
      detach();
      reject(abortError());
    };
    options.signal?.addEventListener("abort", onAbort, { once: true });
    xhr.send(options.body);
  });
}

function parseJsonText(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

// Upload a file directly to storage through a provider session (storage lifecycle 11F):
// initiate → send the bytes to the session → complete. A GCS resumable session takes the file in
// chunks; an S3 multipart upload takes parts, each to its own signed link. The bytes
// never transit the backend. If the upload is stopped or fails after the session exists, the
// session is cancelled so it stops counting as a running upload.
async function uploadFileSigned<T>(
  file: File,
  options: SignedUploadOptions = {},
): Promise<T> {
  return owned(options.signal, (owner) => signedUpload<T>(file, options, owner));
}

export interface UploadSessionView {
  protocol: "gcs_resumable" | "s3_multipart";
  url: string | null;
  part_size: number | null;
}

export interface UploadedPart {
  number: number;
  etag: string;
}

/**
 * Where one kind of direct upload starts, gets its S3 part links, is confirmed, and is cancelled.
 * Data files and Lab Documents send their bytes the same way and differ only in these routes.
 */
export interface StorageSessionRoutes {
  /** POST that records the upload and opens its provider session. */
  initiatePath?: string;
  initiateBody?: Record<string, unknown>;
  /**
   * A session bioAF already opened (a Reference Dataset's upload-init opens one per file): the
   * driver sends to it without another initiate request.
   */
  issued?: StorageSessionStart;
  /** The upload's identifier in the initiate answer. */
  idOf: (answer: StorageSessionStart) => string;
  partsPath: (id: string) => string;
  completePath: (id: string) => string;
  /** The completion body; `parts` only for an S3 multipart upload. */
  completeBody: (id: string, parts?: UploadedPart[]) => Record<string, unknown>;
  cancelPath: (id: string) => string;
}

/** What an initiate answer carries for the browser: the typed session, or a legacy GCS URL. */
export interface StorageSessionStart {
  signed_url?: string | null;
  upload?: UploadSessionView | null;
  [key: string]: unknown;
}

const FILE_ROUTES = {
  initiatePath: "/api/files/upload/initiate",
  idOf: (answer: StorageSessionStart) => String(answer.upload_id),
  partsPath: (id: string) => `/api/files/uploads/${encodeURIComponent(id)}/parts`,
  completePath: () => "/api/files/upload/complete",
  completeBody: (id: string, parts?: UploadedPart[]) => (parts ? { upload_id: id, parts } : { upload_id: id }),
  cancelPath: (id: string) => `/api/files/uploads/${encodeURIComponent(id)}/cancel`,
};

async function signedUpload<T>(file: File, options: SignedUploadOptions, owner: Owner): Promise<T> {
  const initiateBody: Record<string, unknown> = {
    filename: options.filename ?? file.name,
    expected_size_bytes: file.size,
  };
  if (options.projectId != null) {
    initiateBody.project_id = options.projectId;
  }
  if (options.experimentId != null) {
    initiateBody.experiment_id = options.experimentId;
  }
  if (options.sampleId != null) {
    initiateBody.sample_ids = [options.sampleId];
  }
  if (options.isGlobal) {
    initiateBody.is_global = true;
  }
  return sessionUpload<T>(file, { ...FILE_ROUTES, initiateBody }, options, owner);
}

// Send a file through a provider session and confirm it: initiate, send the bytes (GCS chunks or
// S3 parts), then complete. A stop or failure after the session exists cancels it, so it stops
// counting as a running upload. The completion answer, not the last PUT, is what says the upload
// arrived whole: a storage reply can end the sending early.
async function sessionUpload<T>(
  file: File,
  routes: StorageSessionRoutes,
  options: SignedUploadOptions,
  owner: Owner,
): Promise<T> {
  const answer =
    routes.issued ??
    (await fetchJson<StorageSessionStart>(routes.initiatePath ?? "", {
      method: "POST",
      json: routes.initiateBody,
      signal: owner.signal,
    }));
  const id = routes.idOf(answer);
  const upload = answer.upload ?? null;

  let parts: UploadedPart[] | undefined;
  try {
    if (upload?.protocol === "s3_multipart") {
      parts = await sendParts(routes.partsPath(id), file, upload.part_size ?? file.size, options, owner);
    } else {
      // The session URL is the credential: no bioAF session token is sent, and the storage
      // service's answer never ends the bioAF session.
      const url = upload?.url ?? answer.signed_url;
      if (!url) throw new ApiError(502, "Storage did not provide an upload link.");
      await sendChunks(url, file, options, owner);
    }
  } catch (error) {
    // A stop the person asked for is a cancellation; anything else interrupted the upload.
    cancelUploadSession(routes.cancelPath(id), isAbortError(error) ? "cancelled" : "interrupted");
    throw error;
  }

  // Confirm with the backend: it checks the provider has the whole object (and, for a document,
  // that it knows the stored bytes' MD5). Until storage confirms the last bytes, or while bioAF is
  // still reading them, the page keeps checking rather than reporting a failure (W8).
  let confirming = false;
  try {
    for (let attempt = 0; ; attempt++) {
      try {
        return await fetchJson<T>(routes.completePath(id), {
          method: "POST",
          json: routes.completeBody(id, parts),
          signal: owner.signal,
        });
      } catch (error) {
        if (!(error instanceof ApiError) || !STILL_CONFIRMING.has(error.code ?? "")) throw error;
        if (!confirming) {
          confirming = true;
          options.onConfirming?.();
        }
        await sleep(CONFIRM_DELAYS_MS[Math.min(attempt, CONFIRM_DELAYS_MS.length - 1)], owner.signal);
      }
    }
  } catch (error) {
    // The page stops waiting on an upload bioAF still holds: cancel it, as during sending, so it
    // does not stay received (or keep its checksum read running) with nobody to save it. An answer
    // from bioAF (an ApiError) is bioAF's own decision about the upload and needs no cancel.
    if (isAbortError(error)) cancelUploadSession(routes.cancelPath(id), "cancelled");
    else if (!(error instanceof ApiError)) cancelUploadSession(routes.cancelPath(id), "interrupted");
    throw error;
  }
}

const CONFIRM_DELAYS_MS = [5_000, 10_000, 15_000, 30_000];
// Answers that mean "not yet": storage is still receiving, or bioAF is still reading the MD5.
const STILL_CONFIRMING = new Set(["upload_not_finished", "upload_verifying"]);


const ONE_GIB = 1024 * 1024 * 1024;

/** GCS chunks: multiples of 256 KiB, larger for large files. */
function gcsChunkSize(total: number): number {
  return total > ONE_GIB ? 64 * 1024 * 1024 : 8 * 1024 * 1024;
}

// Send a file to a GCS resumable session in chunks. Each finished chunk is kept by storage, so
// bioAF sees the upload progressing (a session with no new bytes for an hour is cancelled as
// abandoned), and a chunk storage only partly kept is resent from where it stopped.
async function sendChunks(url: string, file: File, options: SignedUploadOptions, owner: Owner): Promise<void> {
  const total = file.size;
  const chunkSize = options.chunkSize ?? gcsChunkSize(total);
  let start = 0;
  do {
    const end = Math.min(start + chunkSize, total);
    const put = await sendXhr({
      method: "PUT",
      url,
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Range": total === 0 ? "bytes */0" : `bytes ${start}-${end - 1}/${total}`,
      },
      body: file.slice(start, end),
      onProgress: (pct) =>
        options.onProgress?.(Math.round(((start + (pct / 100) * (end - start)) / Math.max(total, 1)) * 100)),
      signal: owner.signal,
    });
    assertOwned(owner);
    if (put.status === 200 || put.status === 201) {
      options.onProgress?.(100);
      return;
    }
    if (put.status !== 308) {
      throw new ApiError(put.status, `Storage upload failed: ${put.status}`);
    }
    // Storage says how much it kept. When that header cannot be read (a bucket that does not expose
    // it), the chunk is taken as kept; the final chunk's answer still has to confirm the whole file.
    const kept = put.range?.match(/bytes=0-(\d+)/);
    start = kept ? Number(kept[1]) + 1 : end;
    options.onProgress?.(Math.round((start / Math.max(total, 1)) * 100));
  } while (start < total);
  throw new ApiError(502, "Storage did not confirm the upload finished.");
}

const PART_LINK_BATCH = 100;

async function sendParts(
  partsPath: string,
  file: File,
  partSize: number,
  options: SignedUploadOptions,
  owner: Owner,
): Promise<UploadedPart[]> {
  const count = Math.max(1, Math.ceil(file.size / partSize));
  const parts: UploadedPart[] = [];
  let sent = 0;
  for (let first = 1; first <= count; first += PART_LINK_BATCH) {
    const numbers = Array.from({ length: Math.min(PART_LINK_BATCH, count - first + 1) }, (_, i) => first + i);
    const { urls } = await fetchJson<{ urls: Record<string, string> }>(
      partsPath,
      { method: "POST", json: { part_numbers: numbers }, signal: owner.signal },
    );
    for (const number of numbers) {
      const start = (number - 1) * partSize;
      const body = file.slice(start, Math.min(start + partSize, file.size));
      const url = urls[String(number)];
      if (!url) throw new ApiError(502, "Storage did not provide an upload link.");
      const put = await sendXhr({
        method: "PUT",
        url,
        body,
        onProgress: (pct) =>
          options.onProgress?.(Math.round(((sent + (pct / 100) * body.size) / Math.max(file.size, 1)) * 100)),
        signal: owner.signal,
      });
      assertOwned(owner);
      if (put.status < 200 || put.status >= 300) {
        throw new ApiError(put.status, `Storage upload failed: ${put.status}`);
      }
      if (!put.etag) {
        throw new ApiError(502, "Storage did not confirm a part of the upload.");
      }
      parts.push({ number, etag: put.etag });
      sent += body.size;
      options.onProgress?.(Math.round((sent / Math.max(file.size, 1)) * 100));
    }
  }
  return parts;
}

/** Ask bioAF to cancel a session this browser stopped using. Best effort: bioAF also settles
 * abandoned sessions in the background. Not tied to the stopped upload's signal. */
function cancelUploadSession(cancelPath: string, reason: "cancelled" | "interrupted"): void {
  fetchJson(cancelPath, { method: "POST", json: { reason } }).catch((error) =>
    logError("cancelling a stopped upload session (bioAF settles it later)", error),
  );
}

// Server-proxied upload: the file bytes transit the backend (POST multipart to
// /api/files/upload/simple), which streams them to storage via the adapter. This
// is the fallback when the active storage backend cannot mint signed URLs (e.g.
// NFS, signed_url_upload=False). Same options as uploadFileSigned.
async function uploadFileProxied<T>(
  file: File,
  options: SignedUploadOptions = {},
): Promise<T> {
  const params = new URLSearchParams();
  if (options.projectId != null)
    params.set("project_id", String(options.projectId));
  if (options.experimentId != null)
    params.set("experiment_id", String(options.experimentId));
  if (options.sampleId != null)
    params.set("sample_ids", String(options.sampleId));
  if (options.isGlobal) params.set("is_global", "true");
  const qs = params.toString();
  const url = apiUrl(`/api/files/upload/simple${qs ? `?${qs}` : ""}`);

  return owned(options.signal, (owner) => proxiedUpload<T>(url, file, options, owner));
}

async function proxiedUpload<T>(
  url: string,
  file: File,
  options: SignedUploadOptions,
  owner: Owner,
): Promise<T> {
  const sentToken = getToken();
  const upload = options.filename
    ? new File([file], options.filename, { type: file.type })
    : file;
  const formData = new FormData();
  formData.append("file", upload);

  const result = await sendXhr({
    method: "POST",
    url,
    headers: sentToken ? { Authorization: `Bearer ${sentToken}` } : {},
    body: formData,
    onProgress: options.onProgress,
    signal: owner.signal,
  });
  assertOwned(owner);

  if (result.status >= 200 && result.status < 300) {
    if (result.status === 204) return undefined as T;
    const body = parseJsonText(result.responseText);
    if (body === undefined) throw invalidResponse(result.status);
    return body as T;
  }
  throw errorForResponse({
    status: result.status,
    body: parseJsonText(result.responseText),
    retryAfter: result.retryAfter,
    sentToken,
    fallback: "Upload failed",
  });
}

export const api = {
  get: <T>(path: string, controls?: RequestControls) =>
    fetchJson<T>(path, { signal: controls?.signal }),
  getWithRetry: <T>(path: string, retries?: number, controls?: RequestControls) =>
    fetchWithRetry<T>(path, retries, undefined, controls),
  post: <T>(path: string, body?: unknown, controls?: RequestControls) =>
    fetchJson<T>(path, {
      method: "POST",
      json: body,
      signal: controls?.signal,
      idempotencyKey: controls?.idempotencyKey,
    }),
  patch: <T>(path: string, body?: unknown, controls?: RequestControls) =>
    fetchJson<T>(path, { method: "PATCH", json: body, signal: controls?.signal }),
  put: <T>(path: string, body?: unknown, controls?: RequestControls) =>
    fetchJson<T>(path, { method: "PUT", json: body, signal: controls?.signal }),
  delete: <T>(path: string, controls?: RequestControls) =>
    fetchJson<T>(path, { method: "DELETE", signal: controls?.signal }),
  upload: <T>(
    path: string,
    file: File,
    extraFields?: Record<string, string>,
    controls?: RequestControls,
  ) => uploadFile<T>(path, file, extraFields, controls),
  uploadSigned: <T>(file: File, options?: SignedUploadOptions) =>
    uploadFileSigned<T>(file, options),
  /** A direct upload through a provider session with its own routes (Lab Documents, Reference Datasets). */
  uploadToSession: <T>(file: File, routes: StorageSessionRoutes, options: SignedUploadOptions = {}) =>
    owned(options.signal, (owner) => sessionUpload<T>(file, routes, options, owner)),
  uploadProxied: <T>(file: File, options?: SignedUploadOptions) =>
    uploadFileProxied<T>(file, options),
  download: (
    path: string,
    method?: "GET" | "POST",
    body?: unknown,
    options?: Omit<BlobRequest, "method" | "body">,
  ) => downloadFile(path, method, body, options),
  /** An authenticated binary response, with the filename the server gave it. */
  blob: (path: string, options?: BlobRequest) => fetchBlob(path, options),
  /** An authenticated text response (reports, citations). */
  text: (path: string, options?: TextRequest) => fetchText(path, options),
  /** An authenticated streaming response, checked before it opens and returned unread. */
  stream: (path: string, options?: StreamRequest) => openStream(path, options),
};

/**
 * Fetch a short-lived content token for inline resource display.
 * These tokens expire in 60 seconds, are scoped to a single resource,
 * and carry no user identity -- safe to put in URL query params.
 */
async function fetchContentToken(
  resourceType: "file" | "plot_thumbnail",
  resourceId: number,
): Promise<string> {
  const data = await fetchJson<{ token: string; expires_in: number }>(
    "/api/content-tokens",
    {
      method: "POST",
      json: {
        resource_type: resourceType,
        resource_id: resourceId,
      },
    },
  );
  return data.token;
}

/**
 * Build a direct URL for inline file content (images, previews).
 * Fetches a short-lived content token instead of embedding the
 * session JWT in the URL.
 */
export async function fileContentUrl(fileId: number): Promise<string> {
  const base = apiUrl(`/api/files/${fileId}/content`);
  try {
    const token = await fetchContentToken("file", fileId);
    return `${base}?token=${encodeURIComponent(token)}`;
  } catch {
    return base;
  }
}

export async function plotThumbnailContentUrl(plotId: number): Promise<string> {
  const base = apiUrl(`/api/plots/${plotId}/thumbnail/content`);
  try {
    const token = await fetchContentToken("plot_thumbnail", plotId);
    return `${base}?token=${encodeURIComponent(token)}`;
  } catch {
    return base;
  }
}
