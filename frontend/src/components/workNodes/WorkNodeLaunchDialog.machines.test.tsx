/**
 * The launch dialog offers exactly what the API resolved for this installation's cloud: an
 * unavailable machine type is shown with its reason and cannot be chosen.
 */
import { fireEvent, render, screen } from "@/testing/renderWithProviders";

const mockGet = jest.fn();
jest.mock("@/lib/api", () => ({
  api: {
    get: (...args: unknown[]) => mockGet(...args),
    post: jest.fn(),
  },
}));

import { WorkNodeLaunchDialog } from "./WorkNodeLaunchDialog";

const MACHINES = [
  { name: "e2-standard-4", category: "standard", cpu: 4, memory_gb: 16, gpu: null, description: "Light", available: true, native_type: "m5.xlarge" },
  { name: "n1-standard-8-nvidia-tesla-t4", category: "gpu", cpu: 8, memory_gb: 30, gpu: "NVIDIA Tesla T4", description: "GPU", available: true, native_type: "g4dn.2xlarge" },
  {
    name: "n1-standard-16-nvidia-tesla-v100",
    category: "gpu",
    cpu: 16,
    memory_gb: 60,
    gpu: "NVIDIA Tesla V100",
    description: "Heavy GPU",
    available: false,
    unavailable_reason: "fewer_vcpus_than_advertised",
    native_type: "p3.2xlarge",
  },
];

beforeEach(() => {
  mockGet.mockReset();
  mockGet.mockImplementation((url: string) => {
    if (url.includes("/machine-types")) return Promise.resolve(MACHINES);
    if (url.includes("/api/projects")) return Promise.resolve({ projects: [], total: 0 });
    if (url.includes("/api/v1/environments")) return Promise.resolve({ environments: [] });
    if (url.includes("/api/experiments")) return Promise.resolve({ experiments: [], total: 0 });
    return Promise.resolve({});
  });
});

test("an unavailable machine type is shown disabled with why, and an available one can be chosen", async () => {
  render(<WorkNodeLaunchDialog prefill={null} repos={[]} onClose={jest.fn()} onLaunch={jest.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: /Advanced: choose a specific machine type/ }));

  const v100 = await screen.findByRole("button", { name: /n1-standard-16-nvidia-tesla-v100/ });
  expect(v100).toBeDisabled();
  expect(v100).toHaveTextContent(/not available on this installation's cloud/i);

  const t4 = screen.getByRole("button", { name: /n1-standard-8-nvidia-tesla-t4/ });
  expect(t4).toBeEnabled();
  expect(t4).not.toHaveTextContent(/not available/i);
});

test("each machine's memory is shown in the unit its provider states", async () => {
  mockGet.mockImplementation((url: string) => {
    if (url.includes("/machine-types"))
      return Promise.resolve([
        { ...MACHINES[1], memory_gb: 32, memory_unit: "GiB" },
        { ...MACHINES[0], memory_unit: "GB" },
      ]);
    if (url.includes("/api/projects")) return Promise.resolve({ projects: [], total: 0 });
    if (url.includes("/api/v1/environments")) return Promise.resolve({ environments: [] });
    if (url.includes("/api/experiments")) return Promise.resolve({ experiments: [], total: 0 });
    return Promise.resolve({});
  });
  render(<WorkNodeLaunchDialog prefill={null} repos={[]} onClose={jest.fn()} onLaunch={jest.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: /Advanced: choose a specific machine type/ }));

  expect(await screen.findByRole("button", { name: /n1-standard-8-nvidia-tesla-t4/ })).toHaveTextContent("32 GiB");
  expect(screen.getByRole("button", { name: /e2-standard-4/ })).toHaveTextContent("16 GB");
});
