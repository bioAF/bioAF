/**
 * A single download that the server refuses (for example a File whose stored copy changed since it was
 * registered: 409) says so on screen instead of doing nothing (owner decision: a generic message).
 */
import { render, screen, waitFor, fireEvent } from "@/testing/renderWithProviders";
import { FileBrowser } from "./FileBrowser";

jest.mock("@/components/shared/ContentLoading", () => ({ ContentLoading: () => <div data-testid="loading" /> }));
jest.mock("@/components/provenance/ProvenanceReportPanel", () => ({
  ProvenanceReportPanel: () => <div data-testid="provenance-panel" />,
}));
jest.mock("@/lib/auth", () => ({ getCurrentUser: () => ({ role_name: "admin" }) }));
jest.mock("@/hooks/usePermissions", () => ({ usePermissions: () => ({ canAccess: () => true }) }));
jest.mock("@/hooks/useCapabilities", () => ({
  useCapabilities: () => ({ has: () => true, capabilities: {}, loading: false }),
}));
jest.mock("@/lib/api", () => ({
  api: { get: jest.fn(), post: jest.fn(), delete: jest.fn() },
  fileContentUrl: (id: number) => Promise.resolve(`/api/files/${id}/content`),
}));
jest.mock("@/hooks/useContentUrl", () => ({
  useFileContentUrl: (id: number | null) => (id != null ? `/api/files/${id}/content` : null),
}));
jest.mock("@/lib/errorReporting", () => ({ logError: jest.fn() }));

import { api } from "@/lib/api";
import { logError } from "@/lib/errorReporting";

const { toastMock } = jest.requireMock("@/components/shared/Toast");

const FILE = {
  id: 18,
  filename: "note.txt",
  gcs_uri: "s3://bucket/sessions/4/outputs/note.txt",
  storage_uri: "s3://bucket/sessions/4/outputs/note.txt",
  size_bytes: 33,
  md5_checksum: null,
  file_type: "other",
  tags: [],
  uploader: null,
  upload_timestamp: "2026-12-30T10:41:37Z",
  created_at: "2026-12-30T10:41:37Z",
  source_type: "notebook",
  source_pipeline_run_id: null,
  experiment_id: null,
  project_id: null,
  sample_ids: [],
  storage_deleted: false,
};

beforeEach(() => {
  toastMock.error.mockClear();
  (api.get as jest.Mock).mockReset();
  (api.get as jest.Mock).mockImplementation((url: string) => {
    if (url.includes("/download")) {
      return Promise.reject(
        Object.assign(new Error("This file's stored copy changed since it was registered, so it cannot be downloaded."), {
          status: 409,
        }),
      );
    }
    if (url.includes("/api/projects")) return Promise.resolve({ projects: [] });
    if (url.includes("/api/experiments")) return Promise.resolve({ experiments: [] });
    return Promise.resolve({ files: [FILE], total: 1, page: 1, page_size: 25 });
  });
});

test("a refused row download shows a plain message and logs the detail", async () => {
  render(<FileBrowser />);
  const button = await screen.findByTitle("Download");
  fireEvent.click(button);
  await waitFor(() => expect(toastMock.error).toHaveBeenCalledWith("This file could not be downloaded."));
  await waitFor(() => expect(logError).toHaveBeenCalled());
});
