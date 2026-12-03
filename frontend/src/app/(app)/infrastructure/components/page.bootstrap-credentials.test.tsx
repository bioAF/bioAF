/**
 * Initialize Infrastructure is offered when the active cloud's credentials are configured, as the
 * server's bootstrap check decides (credentials_configured). An AWS install has no GCP credentials
 * flag: its account identity, set up by the installer, is what bootstrap requires.
 */
import { act, render, screen, waitFor } from "@/testing/renderWithProviders";
import InfraComponentsPage from "./page";

const mockGet = jest.fn();
jest.mock("@/lib/api", () => ({
  api: { get: (...a: unknown[]) => mockGet(...a), post: jest.fn() },
}));
jest.mock("@/lib/auth", () => ({ isAuthenticated: () => true, getToken: () => "t", getCurrentUser: () => ({}) }));
jest.mock("@/hooks/useCapabilities", () => ({
  useCapabilities: () => ({ has: () => true, capabilities: {}, loading: false }),
}));
jest.mock("next/navigation", () => ({ useRouter: () => ({ push: jest.fn() }), usePathname: () => "/infrastructure/components" }));
jest.mock("@/hooks/usePermissions", () => ({
  usePermissions: () => ({ canAccess: () => true, loading: false, failed: false }),
}));

const NOT_DEPLOYED = { compute_stack: null, compute_deployed: false, storage_deployed: false, pubsub_configured: false, has_orphaned_clusters: false, cluster: null };
const COMPONENTS = { compute_stack: "kubernetes", compute_deployed: false, storage_deployed: false, components: [] };

function serve(tf: Record<string, unknown>) {
  mockGet.mockImplementation((url: string) => {
    if (url.includes("terraform/status")) return Promise.resolve({ terraform_initialized: false, terraform_state_bucket: "", active_run_id: null, active_run_status: null, ...tf });
    if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
    if (url.includes("stack/status")) return Promise.resolve(NOT_DEPLOYED);
    if (url.includes("stack/components")) return Promise.resolve(COMPONENTS);
    if (url.includes("orphaned-resources")) return Promise.resolve({ items: [], total: 0 });
    return Promise.reject(Object.assign(new Error("Not found"), { status: 404 }));
  });
}

async function renderPage() {
  await act(async () => {
    render(<InfraComponentsPage />);
  });
  await waitFor(() => expect(screen.getByRole("button", { name: "Initialize Infrastructure" })).toBeInTheDocument());
}

beforeEach(() => {
  mockGet.mockReset();
  jest.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => jest.restoreAllMocks());

test("an install whose cloud credentials are configured can initialize, though it has no GCP flag", async () => {
  serve({ gcp_credentials_configured: false, credentials_configured: true });
  await renderPage();
  expect(screen.getByRole("button", { name: "Initialize Infrastructure" })).toBeEnabled();
  expect(screen.queryByText(/credentials must be configured before initializing/)).not.toBeInTheDocument();
});

test("an install whose cloud credentials are not configured is told to configure them first", async () => {
  serve({ gcp_credentials_configured: true, credentials_configured: false });
  await renderPage();
  expect(screen.getByRole("button", { name: "Initialize Infrastructure" })).toBeDisabled();
  expect(screen.getByText(/credentials must be configured before initializing/)).toBeInTheDocument();
});
