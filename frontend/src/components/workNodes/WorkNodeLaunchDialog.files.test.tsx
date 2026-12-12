/**
 * A failed read of an experiment's files is not "No files found for this
 * experiment.": the work-node launch dialog says the read failed, and the next
 * read (another experiment, or a new opening) shows the real files.
 */
import { fireEvent, render, screen, within } from "@/testing/renderWithProviders";

const mockGet = jest.fn();
jest.mock("@/lib/api", () => ({
  api: {
    get: (...args: unknown[]) => mockGet(...args),
    post: jest.fn(),
  },
}));

import { WorkNodeLaunchDialog } from "./WorkNodeLaunchDialog";

function file(id: number, experimentId: number, filename: string) {
  return {
    id,
    filename,
    gcs_uri: `gs://b/${filename}`,
    storage_uri: `gs://b/${filename}`,
    size_bytes: 10,
    md5_checksum: null,
    file_type: "other",
    tags: [],
    uploader: null,
    project_id: null,
    experiment_id: experimentId,
    sample_ids: [],
    source_type: "upload",
    source_pipeline_run_id: null,
    source_notebook_session_id: null,
    storage_deleted: false,
    upload_timestamp: "2026-01-01T00:00:00Z",
    created_at: "2026-01-01T00:00:00Z",
  };
}

/** Experiment 42's file read fails `failures` times, then succeeds. */
function serve(failures: number) {
  let failed = 0;
  mockGet.mockImplementation((url: string) => {
    if (url.includes("/api/experiments/42/files")) {
      if (failed < failures) {
        failed += 1;
        return Promise.reject(new Error("Backend unavailable"));
      }
      return Promise.resolve({ files: [file(1, 42, "a42.h5ad")] });
    }
    if (url.includes("/api/experiments/43/files")) return Promise.resolve({ files: [file(2, 43, "b43.h5ad")] });
    if (url.includes("/samples")) return Promise.resolve({ samples: [] });
    if (url.includes("/api/experiments")) {
      return Promise.resolve({ experiments: [{ id: 42, name: "Exp 42" }, { id: 43, name: "Exp 43" }], total: 2 });
    }
    if (url.includes("/api/projects")) return Promise.resolve({ projects: [], total: 0 });
    if (url.includes("/machine-types")) return Promise.resolve([]);
    if (url.includes("/api/v1/environments")) return Promise.resolve({ environments: [] });
    return Promise.resolve({});
  });
}

function mount() {
  return render(<WorkNodeLaunchDialog prefill={null} repos={[]} onClose={jest.fn()} onLaunch={jest.fn()} />);
}

async function pickExperiment(id: string) {
  const picker = await screen.findByRole("combobox", { name: "Select experiment" });
  await within(picker).findByRole("option", { name: /Exp 43/ });
  fireEvent.change(picker, { target: { value: id } });
}

beforeEach(() => {
  mockGet.mockReset();
  jest.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => jest.restoreAllMocks());

test("a failed file read says so instead of claiming the experiment has no files", async () => {
  serve(Infinity);
  mount();
  await pickExperiment("42");

  expect(await screen.findByTestId("experiment-files-load-failed")).toHaveTextContent(/could not be loaded/i);
  expect(screen.queryByText("No files found for this experiment.")).not.toBeInTheDocument();

  await pickExperiment("43");
  expect(await screen.findByText("b43.h5ad")).toBeInTheDocument();
  expect(screen.queryByTestId("experiment-files-load-failed")).not.toBeInTheDocument();
});

test("a new opening after a failed file read reads again and shows the real files", async () => {
  serve(1);
  const first = mount();
  await pickExperiment("42");
  await screen.findByTestId("experiment-files-load-failed");
  first.unmount();

  mount();
  await pickExperiment("42");
  expect(await screen.findByText("a42.h5ad")).toBeInTheDocument();
  expect(screen.queryByTestId("experiment-files-load-failed")).not.toBeInTheDocument();
});
