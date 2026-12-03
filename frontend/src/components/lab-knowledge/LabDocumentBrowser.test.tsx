import { render, screen, waitFor, fireEvent, act } from "@testing-library/react";
import { LabDocumentBrowser } from "./LabDocumentBrowser";

let canAccessImpl = (_resource: string, _action: string) => true;

jest.mock("@/hooks/usePermissions", () => ({
  usePermissions: () => ({ canAccess: (r: string, a: string) => canAccessImpl(r, a) }),
}));

const pushMock = jest.fn();
jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock }),
}));

jest.mock("@/lib/api", () => ({
  api: { get: jest.fn(), post: jest.fn(), patch: jest.fn(), delete: jest.fn(), uploadToSession: jest.fn() },
}));

import { api } from "@/lib/api";

const mockGet = api.get as jest.Mock;
const mockPost = api.post as jest.Mock;

const makeDoc = (overrides = {}) => ({
  id: 1,
  title: "Centrifuge Manual",
  description: "How to spin",
  file_name: "manual.pdf",
  current_version: 1,
  file_size_bytes: 2048,
  mime_type: "application/pdf",
  md5_checksum: "abc123",
  is_archived: false,
  tags: [{ id: 7, name: "manual" }],
  created_by: { id: 1, name: "Alice", email: "alice@example.com" },
  created_at: "2026-01-15T10:00:00Z",
  updated_at: "2026-01-15T10:00:00Z",
  ...overrides,
});

beforeEach(() => {
  canAccessImpl = () => true;
  pushMock.mockReset();
  mockGet.mockReset();
  mockPost.mockReset();
  mockGet.mockImplementation((url: string) => {
    if (url.includes("/document-tags")) return Promise.resolve([{ id: 7, name: "manual" }]);
    return Promise.resolve({ documents: [], total: 0, page: 1, page_size: 25 });
  });
});

test("shows loading state initially", () => {
  mockGet.mockImplementation(() => new Promise(() => {}));
  render(<LabDocumentBrowser />);
  expect(screen.getByTestId("lab-docs-loading")).toBeInTheDocument();
});

test("renders empty state when no documents", async () => {
  render(<LabDocumentBrowser />);
  await waitFor(() => {
    expect(screen.getByText("No documents found.")).toBeInTheDocument();
  });
});

test("renders document rows", async () => {
  mockGet.mockImplementation((url: string) => {
    if (url.includes("/document-tags")) return Promise.resolve([{ id: 7, name: "manual" }]);
    return Promise.resolve({ documents: [makeDoc()], total: 1, page: 1, page_size: 25 });
  });
  render(<LabDocumentBrowser />);
  await waitFor(() => {
    expect(screen.getByText("Centrifuge Manual")).toBeInTheDocument();
  });
});

test("clicking a document row navigates to its detail page", async () => {
  mockGet.mockImplementation((url: string) => {
    if (url.includes("/document-tags")) return Promise.resolve([{ id: 7, name: "manual" }]);
    return Promise.resolve({ documents: [makeDoc()], total: 1, page: 1, page_size: 25 });
  });
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("Centrifuge Manual"));
  fireEvent.click(screen.getByText("Centrifuge Manual"));
  expect(pushMock).toHaveBeenCalledWith("/lab-knowledge/documents/1");
});

test("upload button hidden without manage permission", async () => {
  canAccessImpl = (_r, a) => a === "view";
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  expect(screen.queryByRole("button", { name: /upload document/i })).not.toBeInTheDocument();
});

test("upload button shown with manage permission", async () => {
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  expect(screen.getByRole("button", { name: /upload document/i })).toBeInTheDocument();
});

test("tag filter requests documents scoped to the tag", async () => {
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  // The "manual" tag chip comes from the tags fetch.
  fireEvent.click(screen.getByRole("button", { name: "manual" }));
  await waitFor(() => {
    expect(mockGet.mock.calls.some(([url]) => url.includes("tag_ids=7"))).toBe(true);
  });
});

test("show-archived toggle requests archived documents", async () => {
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  fireEvent.click(screen.getByLabelText(/show archived/i));
  await waitFor(() => {
    expect(mockGet.mock.calls.some(([url]) => url.includes("include_archived=true"))).toBe(true);
  });
});

test("upload modal offers both device and URL sources", async () => {
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  fireEvent.click(screen.getByRole("button", { name: /upload document/i }));
  expect(screen.getByRole("button", { name: /from device/i })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /from url/i })).toBeInTheDocument();
});

test("device upload requests a sized upload session for the file, then files it", async () => {
  // Regression for the "Failed to fetch" bug: the upload-url request carries size_bytes, and
  // the bytes go straight to storage through the shared provider-session driver (its transfer
  // is covered in labDocuments.transport.test.ts).
  const mockUpload = api.uploadToSession as jest.Mock;
  mockUpload.mockResolvedValue({ upload_token: "tok", reference: "UPL-1", stage: "received" });
  mockPost.mockResolvedValue({ id: 1 });
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  fireEvent.click(screen.getByRole("button", { name: /upload document/i }));
  const file = new File(["hello"], "manual.pdf", { type: "application/pdf" });
  fireEvent.change(screen.getByLabelText(/document file/i), { target: { files: [file] } });
  fireEvent.click(screen.getByRole("button", { name: /^upload$/i }));
  await waitFor(() => {
    expect(mockUpload).toHaveBeenCalledWith(
      file,
      expect.objectContaining({
        initiatePath: "/api/lab-knowledge/documents/upload-url",
        initiateBody: expect.objectContaining({ file_name: "manual.pdf", size_bytes: 5 }),
      }),
      expect.anything(),
    );
  });
  await waitFor(() => {
    expect(mockPost).toHaveBeenCalledWith(
      "/api/lab-knowledge/documents",
      expect.objectContaining({ upload_token: "tok" }),
    );
  });
});

test("cancelling a device upload stops it and never files the document", async () => {
  const mockUpload = api.uploadToSession as jest.Mock;
  mockUpload.mockReset();
  let finish!: (value: unknown) => void;
  mockUpload.mockImplementation(() => new Promise((resolve) => (finish = resolve)));
  mockPost.mockResolvedValue({ id: 1 });
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  fireEvent.click(screen.getByRole("button", { name: /upload document/i }));
  const file = new File(["hello"], "manual.pdf", { type: "application/pdf" });
  fireEvent.change(screen.getByLabelText(/document file/i), { target: { files: [file] } });
  fireEvent.click(screen.getByRole("button", { name: /^upload$/i }));
  await waitFor(() => expect(mockUpload).toHaveBeenCalled());
  const signal = (mockUpload.mock.calls[0][2] as { signal?: AbortSignal }).signal;
  expect(signal?.aborted).toBe(false);

  fireEvent.click(screen.getByRole("button", { name: /^cancel$/i }));
  // The upload is stopped (the shared driver then cancels it on the server)...
  expect(signal?.aborted).toBe(true);
  // ...and even a transfer that finishes anyway is never filed.
  await act(async () => finish({ upload_token: "tok", reference: "UPL-1", stage: "received" }));
  expect(mockPost).not.toHaveBeenCalledWith("/api/lab-knowledge/documents", expect.anything());
});

test("URL import enqueues a job and polls it to completion", async () => {
  mockPost.mockResolvedValue({ id: 99, status: "pending", document_id: null, error_message: null });
  mockGet.mockImplementation((url: string) => {
    if (url.includes("/document-tags")) return Promise.resolve([{ id: 7, name: "manual" }]);
    if (url.includes("/url-imports/99"))
      return Promise.resolve({ id: 99, status: "complete", document_id: 5, error_message: null });
    return Promise.resolve({ documents: [], total: 0, page: 1, page_size: 25 });
  });
  render(<LabDocumentBrowser />);
  await waitFor(() => screen.getByText("No documents found."));
  fireEvent.click(screen.getByRole("button", { name: /upload document/i }));
  fireEvent.click(screen.getByRole("button", { name: /from url/i }));
  fireEvent.change(screen.getByLabelText(/document url/i), {
    target: { value: "https://example.com/policy.pdf" },
  });
  fireEvent.click(screen.getByRole("button", { name: /^import$/i }));
  await waitFor(() => {
    expect(mockPost).toHaveBeenCalledWith(
      "/api/lab-knowledge/documents/import-url",
      expect.objectContaining({ url: "https://example.com/policy.pdf" }),
    );
  });
  // It polls the import job status until it completes.
  await waitFor(() => {
    expect(mockGet.mock.calls.some(([u]) => u.includes("/url-imports/99"))).toBe(true);
  });
});

test("search box survives typing: the input stays mounted and keeps focus between keystrokes", async () => {
  render(<LabDocumentBrowser />);
  await waitFor(() => expect(screen.getByPlaceholderText("Search documents...")).toBeInTheDocument());

  const input = screen.getByPlaceholderText("Search documents...") as HTMLInputElement;
  input.focus();
  expect(document.activeElement).toBe(input);

  fireEvent.change(input, { target: { value: "c" } });

  // The user is mid-word. The search box must still be on screen and still focused,
  // otherwise the next keystroke goes nowhere and they have to click back in.
  expect(screen.queryByPlaceholderText("Search documents...")).toBeInTheDocument();
  expect(document.activeElement).toBe(
    screen.getByPlaceholderText("Search documents..."),
  );
});

test("a typed word is one request, not one per keystroke", async () => {
  jest.useFakeTimers();
  try {
    mockGet.mockResolvedValue({ documents: [] });
    render(<LabDocumentBrowser />);
    await waitFor(() => expect(screen.getByPlaceholderText("Search documents...")).toBeInTheDocument());

    const input = screen.getByPlaceholderText("Search documents...") as HTMLInputElement;
    const before = mockGet.mock.calls.filter((c) => String(c[0]).includes("/documents?")).length;

    for (const value of ["b", "br", "brc", "brca"]) {
      fireEvent.change(input, { target: { value } });
    }
    const during = mockGet.mock.calls.filter((c) => String(c[0]).includes("/documents?")).length;
    expect(during).toBe(before);

    await act(async () => {
      jest.advanceTimersByTime(300);
    });

    const after = mockGet.mock.calls.filter((c) => String(c[0]).includes("/documents?"));
    expect(after.length).toBe(before + 1);
    expect(String(after[after.length - 1][0])).toContain("q=brca");
  } finally {
    jest.useRealTimers();
  }
});
