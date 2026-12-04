/**
 * Reference Dataset uploads use the shared provider-session driver, the same on every cloud: one
 * upload-init records the dataset and opens a session per file; each file is sent (GCS chunks or
 * S3 parts) to its own session and confirmed through its own reference upload routes; then the
 * dataset is finalized, and the page keeps checking while bioAF reads stored MD5s. Any failure or
 * stop aborts the dataset.
 */
jest.mock("@/lib/navigation", () => ({ navigateToLogin: jest.fn() }));

import { ApiError, isAbortError } from "@/lib/api";
import { endSession, startSession } from "@/lib/session";
import { uploadReferenceFiles } from "@/lib/references";

const realFetch = global.fetch;
const realXhr = global.XMLHttpRequest;

function fakeResponse(status: number, json?: unknown): Response {
  const raw = json === undefined ? "" : JSON.stringify(json);
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => null },
    json: jest.fn(async () => {
      if (json === undefined) throw new SyntaxError("Unexpected end of JSON input");
      return json;
    }),
    text: jest.fn(async () => raw),
  } as unknown as Response;
}

class FakeXhr {
  static instances: FakeXhr[] = [];
  method = "";
  url = "";
  headers: Record<string, string> = {};
  body: unknown = null;
  status = 0;
  responseText = "";
  upload: { onprogress: ((e: ProgressEvent) => void) | null } = { onprogress: null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  private responseHeaders: Record<string, string> = {};
  constructor() {
    FakeXhr.instances.push(this);
  }
  open(method: string, url: string) {
    this.method = method;
    this.url = url;
  }
  setRequestHeader(name: string, value: string) {
    this.headers[name] = value;
  }
  getResponseHeader(name: string) {
    return this.responseHeaders[name.toLowerCase()] ?? null;
  }
  send(body: unknown) {
    this.body = body;
  }
  abort() {
    this.onabort?.();
  }
  respond(status: number, headers: Record<string, string> = {}) {
    this.status = status;
    this.responseHeaders = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
    this.onload?.();
  }
}

const lastXhr = () => FakeXhr.instances[FakeXhr.instances.length - 1];
const tick = () => new Promise((r) => setTimeout(r, 0));
const calls = (mock: jest.Mock) =>
  mock.mock.calls.map(([url, init]) => ({
    url: String(url),
    method: init?.method ?? "GET",
    body: init?.body ? JSON.parse(String(init.body)) : undefined,
  }));

const META = { name: "GRCh38", version: "v1", category: "genome", scope: "internal" };
const file = (name: string, size = 3) => new File([new Uint8Array(size)], name);
const gcsSlot = (filename: string, token: string) => ({
  filename,
  upload_token: token,
  session_url: `https://storage.example/session?upload_id=${token}`,
  expires_at: "2030-01-01T00:00:00Z",
  upload: { protocol: "gcs_resumable", url: `https://storage.example/session?upload_id=${token}`, part_size: null },
});
const s3Slot = (filename: string, token: string) => ({
  filename,
  upload_token: token,
  session_url: null,
  expires_at: "2030-01-01T00:00:00Z",
  upload: { protocol: "s3_multipart", url: null, part_size: 2 },
});
const VERIFIED = (token: string) => ({ upload_token: token, reference: "UPL-1", filename: "x", stage: "received", checksum: "verified" });

beforeEach(() => {
  endSession();
  startSession("live.jwt");
  FakeXhr.instances = [];
  global.XMLHttpRequest = FakeXhr as unknown as typeof XMLHttpRequest;
  jest.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  global.fetch = realFetch;
  global.XMLHttpRequest = realXhr;
  jest.useRealTimers();
  jest.restoreAllMocks();
});

test("each GCS file goes to its own session and is confirmed through its reference route, then the dataset is finalized", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { reference_id: 7, gcs_prefix: "p/", uploads: [gcsSlot("a.fa", "t1"), gcsSlot("b.gtf", "t2")] }))
    .mockResolvedValueOnce(fakeResponse(200, VERIFIED("t1")))
    .mockResolvedValueOnce(fakeResponse(200, VERIFIED("t2")))
    .mockResolvedValueOnce(fakeResponse(200, { id: 7, status: "active" }));
  global.fetch = fetchMock as unknown as typeof fetch;

  const call = uploadReferenceFiles([file("a.fa"), file("b.gtf")], META);
  await tick();
  expect(lastXhr().url).toBe("https://storage.example/session?upload_id=t1");
  expect(lastXhr().headers.Authorization).toBeUndefined();
  lastXhr().respond(200);
  await tick();
  await tick();
  expect(lastXhr().url).toBe("https://storage.example/session?upload_id=t2");
  lastXhr().respond(200);
  await expect(call).resolves.toBe(7);

  const [init, c1, c2, done] = calls(fetchMock);
  expect(init).toEqual({
    url: expect.stringContaining("/api/references/upload-init"),
    method: "POST",
    body: {
      ...META,
      contract_version: 2,
      files: [
        { filename: "a.fa", size_bytes: 3 },
        { filename: "b.gtf", size_bytes: 3 },
      ],
    },
  });
  expect(c1.url).toContain("/api/references/7/uploads/t1/complete");
  expect(c2.url).toContain("/api/references/7/uploads/t2/complete");
  expect(done).toEqual({ url: expect.stringContaining("/api/references/7/upload-complete"), method: "POST", body: undefined });
  expect(fetchMock).toHaveBeenCalledTimes(4); // no per-file initiation: upload-init issued every session
});

test("an S3 file sends each part to its own link and completes with the parts' ETags", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { reference_id: 8, gcs_prefix: "p/", uploads: [s3Slot("a.fa", "t1")] }))
    .mockResolvedValueOnce(fakeResponse(200, { urls: { "1": "https://s3.example/p1", "2": "https://s3.example/p2" } }))
    .mockResolvedValueOnce(fakeResponse(200, VERIFIED("t1")))
    .mockResolvedValueOnce(fakeResponse(200, { id: 8, status: "active" }));
  global.fetch = fetchMock as unknown as typeof fetch;

  const call = uploadReferenceFiles([file("a.fa")], META);
  await tick();
  expect(lastXhr().url).toBe("https://s3.example/p1");
  lastXhr().respond(200, { ETag: '"e1"' });
  await tick();
  lastXhr().respond(200, { ETag: '"e2"' });
  await expect(call).resolves.toBe(8);

  const [, parts, complete] = calls(fetchMock);
  expect(parts).toEqual({
    url: expect.stringContaining("/api/references/8/uploads/t1/parts"),
    method: "POST",
    body: { part_numbers: [1, 2] },
  });
  expect(complete.body).toEqual({ parts: [{ number: 1, etag: '"e1"' }, { number: 2, etag: '"e2"' }] });
});

test("while bioAF reads the stored MD5s the page keeps checking the dataset instead of failing", async () => {
  jest.useFakeTimers();
  const verifying = { detail: "bioAF is checking the stored reference files.", code: "upload_verifying" };
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { reference_id: 9, gcs_prefix: "p/", uploads: [gcsSlot("a.fa", "t1")] }))
    .mockResolvedValueOnce(fakeResponse(200, VERIFIED("t1")))
    .mockResolvedValueOnce(fakeResponse(409, verifying))
    .mockResolvedValueOnce(fakeResponse(200, { id: 9, status: "active" }));
  global.fetch = fetchMock as unknown as typeof fetch;
  const onConfirming = jest.fn();

  const call = uploadReferenceFiles([file("a.fa")], META, { onConfirming });
  await jest.advanceTimersByTimeAsync(0);
  lastXhr().respond(200);
  await jest.advanceTimersByTimeAsync(0);
  await jest.advanceTimersByTimeAsync(30_000);
  await expect(call).resolves.toBe(9);
  expect(onConfirming).toHaveBeenCalled();
  expect(calls(fetchMock).filter((c) => c.url.includes("/upload-complete"))).toHaveLength(2);
  expect(calls(fetchMock).some((c) => c.url.includes("/abort"))).toBe(false);
});

test("a file bioAF refuses aborts the dataset and reports bioAF's reason", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { reference_id: 10, gcs_prefix: "p/", uploads: [gcsSlot("a.fa", "t1")] }))
    .mockResolvedValueOnce(fakeResponse(422, { detail: "Nothing was saved.", code: "upload_incomplete" }))
    .mockResolvedValueOnce(fakeResponse(204));
  global.fetch = fetchMock as unknown as typeof fetch;

  const call = uploadReferenceFiles([file("a.fa")], META).catch((e) => e);
  await tick();
  lastXhr().respond(200);
  const error = await call;
  expect(error).toBeInstanceOf(ApiError);
  expect((error as ApiError).code).toBe("upload_incomplete");
  expect(calls(fetchMock).map((c) => c.url).pop()).toContain("/api/references/10/abort");
});

test("stopping an upload cancels the file's session through its reference route and aborts the dataset", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { reference_id: 11, gcs_prefix: "p/", uploads: [gcsSlot("a.fa", "t1")] }))
    .mockResolvedValue(fakeResponse(200, { ...VERIFIED("t1"), stage: "cancelling" }));
  global.fetch = fetchMock as unknown as typeof fetch;
  const controller = new AbortController();

  const call = uploadReferenceFiles([file("a.fa")], META, { signal: controller.signal }).catch((e) => e);
  await tick();
  controller.abort();
  expect(isAbortError(await call)).toBe(true);
  await tick();
  const urls = calls(fetchMock).map((c) => c.url);
  expect(urls.some((u) => u.includes("/api/references/11/uploads/t1/cancel"))).toBe(true);
  expect(urls.some((u) => u.includes("/api/references/11/abort"))).toBe(true);
});

test("finalizing a stuck import keeps checking while bioAF reads stored MD5s, then succeeds", async () => {
  const { finalizeReferenceImport } = await import("@/lib/references");
  const verifying = { detail: "bioAF is checking the stored reference files.", code: "upload_verifying" };
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(409, verifying))
    .mockResolvedValueOnce(fakeResponse(409, verifying))
    .mockResolvedValueOnce(fakeResponse(200, { id: 12, status: "active" }));
  global.fetch = fetchMock as unknown as typeof fetch;
  await expect(finalizeReferenceImport(12, { delaysMs: [0] })).resolves.toBeUndefined();
  expect(calls(fetchMock).map((c) => c.url)).toEqual(
    Array(3).fill(expect.stringContaining("/api/references/12/recover-finalize")),
  );
});

test("finalizing reports any other refusal at once", async () => {
  const { finalizeReferenceImport } = await import("@/lib/references");
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(400, { detail: "has no files", code: "validation_error" }));
  global.fetch = fetchMock as unknown as typeof fetch;
  await expect(finalizeReferenceImport(13, { delaysMs: [0] })).rejects.toThrow(/no files/);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});
