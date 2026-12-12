/**
 * "No files available for the selected target." is a statement about the
 * user's data. A failed input-file read must say it failed, must not let the
 * pipeline launch, and must recover to the real files on Retry.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

jest.mock("@/lib/api", () => ({ api: { get: jest.fn(), post: jest.fn() } }));
jest.mock("@/components/notebooks/FileTreeSelector", () => ({
  FileTreeSelector: ({
    files,
    onSelectionChange,
  }: {
    files: { id: number; filename: string }[];
    onSelectionChange: (ids: number[]) => void;
  }) => (
    <button onClick={() => onSelectionChange(files.map((f) => f.id))}>
      Pick {files.map((f) => f.filename).join(", ")}
    </button>
  ),
}));
jest.mock("@/components/references/ReferencePicker", () => ({
  ReferencePicker: () => null,
}));

import { CustomPipelineLaunchDialog } from "./CustomPipelineLaunchDialog";
import { api } from "@/lib/api";
import type { CustomPipelineDetail } from "@/lib/types";

const mockGet = api.get as jest.Mock;
const mockPost = api.post as jest.Mock;

const pipeline = {
  id: 42,
  name: "In-house RNA-seq",
  versions: [{ id: 9, version_number: 3, status: "active", variables: [], created_at: "2026-01-01T00:00:00Z" }],
} as unknown as CustomPipelineDetail;

function serve(files: () => Promise<unknown>) {
  mockGet.mockImplementation((url: string) => {
    if (url.startsWith("/api/projects")) return Promise.resolve({ projects: [{ id: 7, name: "Atlas" }] });
    if (url.startsWith("/api/experiments?")) {
      return Promise.resolve({ experiments: [{ id: 15, name: "GSE309060", project: { id: 7, name: "Atlas" } }] });
    }
    if (url.startsWith("/api/experiments/")) {
      return Promise.resolve({ id: 15, name: "GSE309060", project: { id: 7, name: "Atlas" } });
    }
    if (url.startsWith("/api/files")) return files();
    return Promise.resolve({});
  });
}

function renderDialog() {
  return render(
    <CustomPipelineLaunchDialog
      pipeline={pipeline}
      envOptionsById={new Map()}
      repoById={new Map()}
      onClose={jest.fn()}
      onLaunched={jest.fn()}
      initialExperimentId={15}
    />,
  );
}

const launch = () => screen.getByRole("button", { name: "Launch" });

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
  jest.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => jest.restoreAllMocks());

test("a failed file read says so, does not claim there are no files, and cannot launch", async () => {
  serve(() => Promise.reject(new Error("Backend unavailable")));
  renderDialog();

  expect(await screen.findByTestId("launch-files-load-failed")).toHaveTextContent(/could not be loaded/i);
  expect(screen.queryByText(/No files available/)).not.toBeInTheDocument();
  expect(launch()).toBeDisabled();
  fireEvent.click(launch());
  expect(mockPost).not.toHaveBeenCalled();
});

test("Retry after a failed file read shows the real files and arms the launch", async () => {
  let backendUp = false;
  serve(() =>
    backendUp
      ? Promise.resolve({ files: [{ id: 300, filename: "a.fastq.gz", sample_ids: [] }] })
      : Promise.reject(new Error("Backend unavailable")),
  );
  renderDialog();
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Experiment (optional)" })).toHaveValue("15"));
  await screen.findByTestId("launch-files-load-failed");
  expect(launch()).toBeDisabled();

  backendUp = true;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));

  fireEvent.click(await screen.findByRole("button", { name: "Pick a.fastq.gz" }));
  expect(screen.queryByTestId("launch-files-load-failed")).not.toBeInTheDocument();
  await waitFor(() => expect(launch()).toBeEnabled());
});
