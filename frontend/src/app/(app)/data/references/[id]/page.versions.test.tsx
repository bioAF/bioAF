/**
 * "No other versions of this reference exist." is read on the page where a
 * deprecation decision is made. A version history that could not be read must
 * say so, not answer that question, and recover to the real history.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import DataReferenceDetailPage from "./page";

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn() }),
  useParams: () => ({ id: "1" }),
  useSearchParams: () => new URLSearchParams(),
}));
jest.mock("@/lib/api", () => ({ api: { get: jest.fn(), post: jest.fn() } }));
jest.mock("@/lib/auth", () => ({
  isAuthenticated: () => true,
  getCurrentUser: () => ({ role_name: "comp_bio", sub: "1", org_id: "1" }),
}));
jest.mock("@/hooks/usePermissions", () => ({
  usePermissions: () => ({ canAccess: () => false, loading: false, failed: false }),
}));

import { api } from "@/lib/api";
const mockGet = api.get as jest.Mock;

const REF_DETAIL = {
  id: 1,
  organization_id: 1,
  name: "GRCh38 GENCODE",
  category: "genome",
  scope: "public",
  version: "v45",
  source_url: null,
  gcs_prefix: "genome/grch38-gencode/v45/",
  total_size_bytes: 100,
  file_count: 1,
  status: "active",
  deprecation_note: null,
  superseded_by_id: null,
  created_at: "2026-05-01T00:00:00Z",
  files: [],
  uploaded_by: { id: 1, name: "alice", email: "alice@test.com" },
  approved_by: null,
};
const OLDER = { ...REF_DETAIL, id: 2, version: "v44", status: "deprecated" };

function givenVersions(versions: () => Promise<unknown>) {
  mockGet.mockImplementation((url: string) => {
    if (url.startsWith("/api/references/by-name")) return versions();
    if (url.startsWith("/api/references/1/impact")) return Promise.resolve({ pipeline_runs: [], total: 0 });
    if (url.startsWith("/api/references/1")) return Promise.resolve(REF_DETAIL);
    return Promise.resolve({});
  });
}

async function openVersions() {
  render(<DataReferenceDetailPage />);
  await userEvent.click(await screen.findByRole("tab", { name: "Versions" }));
}

beforeEach(() => {
  mockGet.mockReset();
  jest.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => jest.restoreAllMocks());

test("a failed read says so instead of claiming there are no other versions", async () => {
  givenVersions(() => Promise.reject(new Error("Backend unavailable")));
  await openVersions();

  expect(await screen.findByTestId("versions-load-failed")).toHaveTextContent(/could not be loaded/i);
  expect(screen.queryByText("No other versions of this reference exist.")).not.toBeInTheDocument();
});

test("Retry after a failure shows the real version history", async () => {
  const versions = jest
    .fn()
    .mockRejectedValueOnce(new Error("Backend unavailable"))
    .mockResolvedValue({ references: [REF_DETAIL, OLDER], total: 2 });
  givenVersions(versions);
  await openVersions();
  await screen.findByTestId("versions-load-failed");

  await userEvent.click(screen.getByRole("button", { name: /retry/i }));

  expect(await screen.findByRole("link", { name: "v44" })).toHaveAttribute("href", "/data/references/2");
  await waitFor(() => expect(screen.queryByTestId("versions-load-failed")).not.toBeInTheDocument());
});

test("a reference with genuinely no other versions still says so", async () => {
  givenVersions(() => Promise.resolve({ references: [], total: 0 }));
  await openVersions();

  expect(await screen.findByText("No other versions of this reference exist.")).toBeInTheDocument();
  expect(screen.queryByTestId("versions-load-failed")).not.toBeInTheDocument();
});
