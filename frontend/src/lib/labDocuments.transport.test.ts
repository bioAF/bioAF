/**
 * Lab Document uploads use the same provider-session driver as data files: a GCS resumable session
 * in chunks, or S3 parts each sent to its own signed link. The upload is done only when bioAF
 * confirms storage holds the whole document; a storage reply that ends the sending early (the
 * simulated endpoint that answers 200 to the first 8 MiB of a 16 MiB file) is never success.
 */
jest.mock("@/lib/navigation", () => ({ navigateToLogin: jest.fn() }));

import { ApiError, isAbortError } from "@/lib/api";
import { endSession, startSession } from "@/lib/session";
import { uploadDocumentFile } from "@/lib/labDocuments";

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

const pdf = (size = 3) => new File([new Uint8Array(size)], "sop.pdf", { type: "application/pdf" });
const GCS = { protocol: "gcs_resumable", url: "https://storage.example/session?upload_id=1", part_size: null };
const S3 = { protocol: "s3_multipart", url: null, part_size: 2 };
const RECEIVED = { upload_token: "t1", reference: "UPL-1", stage: "received" };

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
  jest.restoreAllMocks();
});

test("a GCS document is sent in chunks to its session, then bioAF confirms it before filing", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { upload_token: "t1", signed_url: GCS.url, gcs_uri: "gs://w/x", upload: GCS }))
    .mockResolvedValueOnce(fakeResponse(200, RECEIVED));
  global.fetch = fetchMock as unknown as typeof fetch;

  const call = uploadDocumentFile(pdf(), { chunkSize: 2 });
  await tick();
  expect(lastXhr().url).toBe(GCS.url);
  expect(lastXhr().headers.Authorization).toBeUndefined();
  expect(lastXhr().headers["Content-Range"]).toBe("bytes 0-1/3");
  lastXhr().respond(308, { Range: "bytes=0-1" });
  await tick();
  expect(lastXhr().headers["Content-Range"]).toBe("bytes 2-2/3");
  lastXhr().respond(200);
  await expect(call).resolves.toBe("t1");

  const [initiate, complete] = calls(fetchMock);
  expect(initiate).toEqual({
    url: expect.stringContaining("/api/lab-knowledge/documents/upload-url"),
    method: "POST",
    body: { file_name: "sop.pdf", mime_type: "application/pdf", size_bytes: 3, contract_version: 2 },
  });
  expect(complete).toEqual({
    url: expect.stringContaining("/api/lab-knowledge/documents/uploads/t1/complete"),
    method: "POST",
    body: {},
  });
});

test("an S3 document sends each part to its own link and completes with the parts' ETags", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { upload_token: "t2", signed_url: null, gcs_uri: "s3://w/x", upload: S3 }))
    .mockResolvedValueOnce(fakeResponse(200, { urls: { "1": "https://s3.example/p1", "2": "https://s3.example/p2" } }))
    .mockResolvedValueOnce(fakeResponse(200, { ...RECEIVED, upload_token: "t2" }));
  global.fetch = fetchMock as unknown as typeof fetch;

  const call = uploadDocumentFile(pdf());
  await tick();
  expect(lastXhr().url).toBe("https://s3.example/p1");
  // A part PUT carries only what its link signed: no bioAF credential, no legacy whole-file headers.
  expect(lastXhr().headers).toEqual({});
  lastXhr().respond(200, { ETag: '"e1"' });
  await tick();
  lastXhr().respond(200, { ETag: '"e2"' });
  await expect(call).resolves.toBe("t2");

  const [, parts, complete] = calls(fetchMock);
  expect(parts).toEqual({
    url: expect.stringContaining("/api/lab-knowledge/documents/uploads/t2/parts"),
    method: "POST",
    body: { part_numbers: [1, 2] },
  });
  expect(complete.body).toEqual({
    parts: [
      { number: 1, etag: '"e1"' },
      { number: 2, etag: '"e2"' },
    ],
  });
});

test("storage answering 200 to the first chunk is not success when bioAF finds the document incomplete", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { upload_token: "t3", signed_url: GCS.url, gcs_uri: "gs://w/x", upload: GCS }))
    .mockResolvedValueOnce(
      fakeResponse(422, {
        detail: "The upload did not finish. Nothing was saved. Upload the document again.",
        code: "upload_incomplete",
      }),
    );
  global.fetch = fetchMock as unknown as typeof fetch;

  const call = uploadDocumentFile(pdf(16), { chunkSize: 8 }).catch((e) => e);
  await tick();
  lastXhr().respond(200); // the permissive endpoint: "done" after the first chunk
  const error = await call;
  expect(error).toBeInstanceOf(ApiError);
  expect((error as ApiError).code).toBe("upload_incomplete");
  expect(FakeXhr.instances).toHaveLength(1);
});

test("an empty document is refused before anything is sent", async () => {
  const fetchMock = jest.fn();
  global.fetch = fetchMock as unknown as typeof fetch;
  await expect(uploadDocumentFile(new File([], "empty.pdf"))).rejects.toThrow(/empty/i);
  expect(fetchMock).not.toHaveBeenCalled();
  expect(FakeXhr.instances).toHaveLength(0);
});

test("stopping a document upload cancels its session through the document routes", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { upload_token: "t4", signed_url: GCS.url, gcs_uri: "gs://w/x", upload: GCS }))
    .mockResolvedValueOnce(fakeResponse(200, { ...RECEIVED, stage: "cancelling" }));
  global.fetch = fetchMock as unknown as typeof fetch;
  const controller = new AbortController();

  const call = uploadDocumentFile(pdf(), { signal: controller.signal }).catch((e) => e);
  await tick();
  controller.abort();
  expect(isAbortError(await call)).toBe(true);
  await tick();
  expect(calls(fetchMock)[1]).toEqual({
    url: expect.stringContaining("/api/lab-knowledge/documents/uploads/t4/cancel"),
    method: "POST",
    body: { reason: "cancelled" },
  });
});

test("a part storage kept without an ETag interrupts the upload and cancels it", async () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce(fakeResponse(200, { upload_token: "t5", signed_url: null, gcs_uri: "s3://w/x", upload: S3 }))
    .mockResolvedValueOnce(fakeResponse(200, { urls: { "1": "https://s3.example/p1", "2": "https://s3.example/p2" } }))
    .mockResolvedValueOnce(fakeResponse(200, { ...RECEIVED, stage: "cancelling" }));
  global.fetch = fetchMock as unknown as typeof fetch;

  const call = uploadDocumentFile(pdf()).catch((e) => e);
  await tick();
  lastXhr().respond(200); // ETag not readable: the bucket does not expose it
  expect(await call).toBeInstanceOf(ApiError);
  await tick();
  expect(calls(fetchMock)[2]).toEqual({
    url: expect.stringContaining("/api/lab-knowledge/documents/uploads/t5/cancel"),
    method: "POST",
    body: { reason: "interrupted" },
  });
});
