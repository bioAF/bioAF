/**
 * A read that failed is not a fact about the user's data.
 *
 * Two reads on this page used to land on a sentence about the user's data when
 * they failed: the publish picker said "No publishable h5ad files available."
 * and the publication list said none had been published. Each must say the read
 * failed, keep Publish unarmed, and recover to the real data.
 */
import { render, screen, fireEvent, waitFor } from "@/testing/renderWithProviders";
import CellxgenePage from "./page";

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn() }),
  usePathname: () => "/results/cellxgene",
}));
jest.mock("@/lib/api", () => ({ api: { get: jest.fn(), post: jest.fn(), delete: jest.fn() } }));

import { api } from "@/lib/api";
const mockGet = api.get as jest.Mock;

const FILE = {
  id: 7,
  filename: "pbmc.h5ad",
  size_bytes: 1024,
  source_type: "pipeline_output",
  experiment_name: "Exp A",
  project_name: "Proj A",
  sample_names: [],
};

const PUBLICATION = {
  id: 3,
  dataset_name: "PBMC atlas",
  status: "published",
  experiment_id: null,
  access_url: null,
  file: null,
  published_by: null,
  published_at: null,
};

function routeApi({
  files,
  publications,
}: {
  files: () => Promise<unknown>;
  publications: () => Promise<unknown>;
}) {
  mockGet.mockImplementation((url: string) => {
    if (url.startsWith("/api/cellxgene/publishable-files")) return files();
    if (url.startsWith("/api/cellxgene")) return publications();
    return Promise.resolve({ experiments: [], total: 0 });
  });
}

const boom = () => Promise.reject(new Error("Backend unavailable"));

beforeEach(() => {
  mockGet.mockReset();
  jest.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => jest.restoreAllMocks());

describe("the publish picker", () => {
  test("a failed file read says so, does not claim there are no h5ad files, and cannot publish", async () => {
    routeApi({ files: boom, publications: () => Promise.resolve([]) });
    render(<CellxgenePage />);
    fireEvent.click(await screen.findByRole("button", { name: /publish dataset/i }));

    expect(await screen.findByTestId("publishable-files-load-failed")).toHaveTextContent(
      /could not be loaded/i,
    );
    expect(screen.queryByText("No publishable h5ad files available.")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();
  });

  test("reopening after a failure reads again and lists the real files", async () => {
    const files = jest.fn().mockImplementationOnce(boom).mockResolvedValue([FILE]);
    routeApi({ files, publications: () => Promise.resolve([]) });
    render(<CellxgenePage />);
    fireEvent.click(await screen.findByRole("button", { name: /publish dataset/i }));
    await screen.findByTestId("publishable-files-load-failed");

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: /publish dataset/i }));

    expect(await screen.findByText("pbmc.h5ad")).toBeInTheDocument();
    expect(screen.queryByTestId("publishable-files-load-failed")).not.toBeInTheDocument();
  });

  test("a real empty read still says there are none", async () => {
    routeApi({ files: () => Promise.resolve([]), publications: () => Promise.resolve([]) });
    render(<CellxgenePage />);
    fireEvent.click(await screen.findByRole("button", { name: /publish dataset/i }));

    expect(await screen.findByText("No publishable h5ad files available.")).toBeInTheDocument();
  });
});

describe("the publication list", () => {
  test("a failed first read says so instead of claiming nothing is published, and Retry shows the real list", async () => {
    const publications = jest.fn().mockImplementationOnce(boom).mockResolvedValue([PUBLICATION]);
    routeApi({ files: () => Promise.resolve([]), publications });
    render(<CellxgenePage />);

    expect(await screen.findByTestId("error-message")).toHaveTextContent(/could not be loaded/i);
    expect(screen.queryByText(/No published datasets/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /retry/i }));

    expect(await screen.findByText("PBMC atlas")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByTestId("error-message")).not.toBeInTheDocument());
  });
});
