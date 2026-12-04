/**
 * The Cluster Status card names the install's actual provider, read from the stack-options
 * endpoint the page already uses. An AWS install never reads "Google Cloud"; an unreadable
 * provider gets neutral wording rather than the GCP fallback.
 */
import { act, render, screen, waitFor } from "@/testing/renderWithProviders";
import { invalidateStackOptionsCache } from "@/hooks/useStackOptions";
import InfraComponentsPage from "./page";

const mockGet = jest.fn();
jest.mock("@/lib/api", () => ({
  api: { get: (...a: unknown[]) => mockGet(...a), post: jest.fn() },
}));
jest.mock("@/lib/auth", () => ({ isAuthenticated: () => true, getToken: () => "t", getCurrentUser: () => ({}) }));
jest.mock("@/hooks/useCapabilities", () => ({
  useCapabilities: () => ({ has: () => true, capabilities: {}, loading: false }),
}));
jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn() }),
  usePathname: () => "/infrastructure/components",
}));
jest.mock("@/hooks/usePermissions", () => ({
  usePermissions: () => ({ canAccess: () => true, loading: false, failed: false }),
}));

const STACK = {
  compute_stack: "kubernetes",
  compute_deployed: true,
  storage_deployed: true,
  pubsub_configured: false,
  has_orphaned_clusters: false,
  cluster: null,
  cluster_unavailable: "provider_denied",
};

function serve(stackOptions: () => Promise<unknown>) {
  mockGet.mockImplementation((url: string) => {
    if (url.includes("stack-options")) return stackOptions();
    if (url.includes("terraform/status")) {
      return Promise.resolve({ terraform_initialized: true, terraform_state_bucket: "b", active_run_id: null, active_run_status: null });
    }
    if (url.includes("stack/status")) return Promise.resolve(STACK);
    if (url.includes("stack/components")) {
      return Promise.resolve({ compute_stack: "kubernetes", compute_deployed: true, storage_deployed: true, components: [] });
    }
    if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
    if (url.includes("orphaned-resources")) return Promise.resolve({ items: [], total: 0 });
    return Promise.reject(Object.assign(new Error("Not found"), { status: 404 }));
  });
}

beforeEach(() => {
  mockGet.mockReset();
  invalidateStackOptionsCache();
  jest.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => jest.restoreAllMocks());

async function cardText() {
  await act(async () => {
    render(<InfraComponentsPage />);
  });
  return (await screen.findByTestId("cluster-unavailable")).textContent ?? "";
}

test("an AWS install's unavailable cluster names AWS", async () => {
  serve(() => Promise.resolve({ cloud_provider: "aws", options: [] }));
  const text = await cardText();
  await waitFor(() => expect(screen.getByTestId("cluster-unavailable")).toHaveTextContent(/^AWS refused/));
  expect(text).not.toMatch(/Google/);
});

test("a GCP install keeps Google Cloud wording", async () => {
  serve(() => Promise.resolve({ cloud_provider: "gcp", options: [] }));
  await cardText();
  await waitFor(() => expect(screen.getByTestId("cluster-unavailable")).toHaveTextContent(/^Google Cloud refused/));
});

test("an unreadable provider is neutral, not the GCP fallback", async () => {
  serve(() => Promise.reject(Object.assign(new Error("Server Error"), { status: 500 })));
  await cardText();
  await waitFor(() => expect(screen.getByTestId("cluster-unavailable")).toHaveTextContent(/^The cloud provider refused/));
  expect(screen.getByTestId("cluster-unavailable")).not.toHaveTextContent(/Google/);
});

const NOT_DEPLOYED = { ...STACK, compute_stack: null, compute_deployed: false, storage_deployed: false, cluster_unavailable: null };

function serveUndeployed(stackOptions: () => Promise<unknown>) {
  serve(stackOptions);
  const base = mockGet.getMockImplementation()!;
  mockGet.mockImplementation((url: string) => {
    if (url.includes("stack/status")) return Promise.resolve(NOT_DEPLOYED);
    if (url.includes("stack/components")) {
      return Promise.resolve({ compute_stack: null, compute_deployed: false, storage_deployed: false, components: [] });
    }
    if (url.includes("/api/v1/settings/")) return Promise.resolve({});
    return base(url);
  });
}

test("with the provider unknown, the whole page is neutral: no GCP labels, no GCP settings read, no deploy", async () => {
  serveUndeployed(() => Promise.reject(Object.assign(new Error("Server Error"), { status: 500 })));
  await act(async () => {
    render(<InfraComponentsPage />);
  });

  const deploy = await screen.findByRole("button", { name: "Deploy" });
  expect(deploy).toBeDisabled();
  expect(deploy).toHaveAccessibleDescription(/confirms which cloud this installation runs on/);
  expect(screen.queryByText(/GCS|GKE/)).not.toBeInTheDocument();
  expect(screen.getByText(/Kubernetes \+ object storage/)).toBeInTheDocument();
  const settingsReads = mockGet.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/api/v1/settings/"));
  expect(settingsReads).toEqual([]);
});

test("once the provider is known, its own settings are read and deploying is offered", async () => {
  serveUndeployed(() =>
    Promise.resolve({
      cloud_provider: "aws",
      options: [
        { compute_stack: "kubernetes", storage_backend: "s3", label: "Kubernetes + S3", compute_label: "Kubernetes (EKS)", storage_label: "S3", available: true, recommended: true },
      ],
    }),
  );
  await act(async () => {
    render(<InfraComponentsPage />);
  });

  await waitFor(() => expect(screen.getByRole("button", { name: "Deploy" })).toBeEnabled());
  expect(screen.getByText(/Kubernetes \+ S3/)).toBeInTheDocument();
  const settingsReads = mockGet.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/api/v1/settings/"));
  expect(settingsReads.every((url) => url.includes("/settings/aws"))).toBe(true);
  expect(settingsReads.length).toBeGreaterThan(0);
});
