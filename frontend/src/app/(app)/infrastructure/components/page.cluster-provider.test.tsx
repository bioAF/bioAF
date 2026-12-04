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
