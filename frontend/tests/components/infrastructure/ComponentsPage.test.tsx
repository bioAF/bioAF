/**
 * Tests 24-34: Infrastructure Components page (Phase 19).
 *
 * 24: Shows stack cards when no stack selected
 * 25: SLURM card is grayed out with Coming Soon
 * 26: Deploy button opens progress modal
 * 27: Shows operational view when deployed
 * 28: Cluster status card shows pool info
 * 29: Components use full names (no "K8s")
 * 30: Configure panel expands on click
 * 31: Teardown shows confirmation modal
 * 32: Teardown requires checkbox
 * 33: Enable calls toggle API
 * 34: Dependency enforcement shows message
 */

import { render, screen, fireEvent, waitFor, act, within } from "@/testing/renderWithProviders";
import InfraComponentsPage from "@/app/(app)/infrastructure/components/page";

// Mock API
const mockApiGet = jest.fn();
const mockApiPost = jest.fn();
// A GCP install: the stack-options answer this suite's behavior assumes (the provider is never
// defaulted when unknown).
jest.mock("@/hooks/useStackOptions", () => {
  const actual = jest.requireActual("@/hooks/useStackOptions");
  const gcp = actual.DEFAULT_STACK_OPTIONS;
  return {
    ...actual,
    useStackOptions: () => ({
      cloudProvider: "gcp",
      providerKnown: true,
      providerFailed: false,
      retry: () => {},
      options: gcp.options,
      kubernetesOption: gcp.options[0],
      loading: false,
    }),
  };
});

jest.mock("@/lib/api", () => ({
  api: {
    get: (...args: unknown[]) => mockApiGet(...args),
    post: (...args: unknown[]) => mockApiPost(...args),
  },
  ApiError: class extends Error {
    status: number;
    constructor(status: number, message: string) {
      super(message);
      this.status = status;
    }
  },
}));

// Mock auth
jest.mock("@/lib/auth", () => ({
  isAuthenticated: () => true,
  getToken: () => "mock-token",
  getCurrentUser: () => ({ role: "admin", email: "test@test.com" }),
}));

const mockHasCapability = jest.fn().mockReturnValue(true);
jest.mock("@/hooks/useCapabilities", () => ({
  useCapabilities: () => ({
    has: (flag: string) => mockHasCapability(flag),
    capabilities: {},
    loading: false,
  }),
}));

// Infrastructure actions need their permissions; these tests are about the page's flows, so the
// role has every one of them.
jest.mock("@/hooks/usePermissions", () => ({
  usePermissions: () => ({ canAccess: () => true, loading: false, failed: false }),
}));

// Mock router - return stable reference to avoid infinite useEffect loops
const mockPush = jest.fn();
const mockRouter = { push: mockPush };
jest.mock("next/navigation", () => ({
  useRouter: () => mockRouter,
  usePathname: () => "/infrastructure/components",
}));

// Mock next/link
jest.mock("next/link", () => ({
  __esModule: true,
  default: ({
    href,
    children,
  }: {
    href: string;
    children: React.ReactNode;
  }) => <a href={href}>{children}</a>,
}));

// Mock EventSource for SSE
class MockEventSource {
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  close = jest.fn();
  constructor(public url: string) {}
}
(global as Record<string, unknown>).EventSource = MockEventSource;

function mockTfStatus(overrides = {}) {
  return {
    terraform_initialized: true,
    terraform_state_bucket: "gs://test",
    gcp_credentials_configured: true,
    active_run_id: null,
    active_run_status: null,
    ...overrides,
  };
}

function mockStackStatus(overrides = {}) {
  return {
    compute_stack: null,
    compute_deployed: false,
    storage_deployed: false,
    cluster: null,
    ...overrides,
  };
}

function mockStackComponents(components: Record<string, unknown>[] = []) {
  return {
    compute_stack: "kubernetes",
    compute_deployed: true,
    storage_deployed: true,
    components,
  };
}

function mockClusterStatus() {
  return {
    compute_stack: "kubernetes",
    compute_deployed: true,
    storage_deployed: true,
    cluster: {
      cluster_name: "bioaf-myorg",
      status: "RUNNING",
      node_count: 0,
      pipeline_pool: {
        name: "bioaf-pipelines",
        machine_type: "n2-highmem-8",
        min_nodes: 0,
        max_nodes: 20,
        current_nodes: 0,
        spot: true,
        status: "RUNNING",
      },
      interactive_pool: {
        name: "bioaf-interactive",
        machine_type: "n2-standard-4",
        min_nodes: 0,
        max_nodes: 5,
        current_nodes: 0,
        spot: false,
        status: "RUNNING",
      },
    },
  };
}

describe("InfraComponentsPage", () => {
  beforeEach(() => {
    mockApiGet.mockReset();
    mockApiPost.mockReset();
    mockPush.mockReset();
    mockHasCapability.mockReset();
    mockHasCapability.mockReturnValue(true);
  });

  // Phase 4b: cluster autoscaling (Max Nodes) and spot controls are gated on
  // the autoscaling / spot_retry capabilities, so a backend without them (e.g.
  // a fixed SLURM partition) shows no dead config inputs.
  it("hides Max Nodes and Spot controls when autoscaling/spot_retry are absent", async () => {
    mockHasCapability.mockImplementation(
      (flag: string) => flag !== "autoscaling" && flag !== "spot_retry",
    );
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents([]));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });
    await waitFor(() => {
      expect(screen.getByText(/Configure/i)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText(/Configure/i));
    await waitFor(() => {
      expect(screen.getByText(/Pipeline Pool/i)).toBeInTheDocument();
    });
    expect(screen.queryByText("Max Nodes")).not.toBeInTheDocument();
    expect(screen.queryByText("Spot Instances")).not.toBeInTheDocument();
  });

  // Test 24: Stack cards when no stack
  it("shows stack selection cards when no stack is selected", async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockStackStatus());
      if (url.includes("stack/components"))
        return Promise.resolve({ compute_stack: null, compute_deployed: false, storage_deployed: false, components: [] });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText(/Kubernetes \+ GCS/)).toBeInTheDocument();
    });
    expect(screen.getByText(/SLURM \+ NFS/)).toBeInTheDocument();
  });

  // Test 25: SLURM card grayed out
  it("shows SLURM card as grayed out with Coming Soon", async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockStackStatus());
      if (url.includes("stack/components"))
        return Promise.resolve({ compute_stack: null, compute_deployed: false, storage_deployed: false, components: [] });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Coming Soon")).toBeInTheDocument();
    });
  });

  // Test 26: Deploy button starts background deploy
  it("deploy button calls deploy-background endpoint", async () => {
    const idleProgress = {
      active: false,
      status: null,
      phase: null,
      resources_completed: 0,
      resources_total: 0,
      completed_resources: [],
      planned_resources: [],
      error_message: null,
      run_id: null,
    };

    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("deploy/progress")) return Promise.resolve(idleProgress);
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockStackStatus());
      if (url.includes("stack/components"))
        return Promise.resolve({ compute_stack: null, compute_deployed: false, storage_deployed: false, components: [] });
      if (url.includes("settings/gcp"))
        return Promise.resolve({ gcp_region: "us-central1", gcp_zone: "us-central1-a" });
      return Promise.reject(new Error("Not found"));
    });
    mockApiPost.mockResolvedValue({ message: "Deployment started" });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText(/Kubernetes \+ GCS/)).toBeInTheDocument();
    });

    // Click Deploy to open confirmation modal
    const deployButton = screen.getByRole("button", { name: /^Deploy$/i });
    await act(async () => {
      fireEvent.click(deployButton);
    });

    // Confirm in the region/zone selection modal
    await waitFor(() => {
      expect(screen.getByText(/Deploy Compute Infrastructure/)).toBeInTheDocument();
    });
    const deployButtons = screen.getAllByRole("button", { name: /^Deploy$/i });
    const confirmButton = deployButtons[deployButtons.length - 1];
    await act(async () => {
      fireEvent.click(confirmButton);
    });

    await waitFor(() => {
      // One confirmation carries one Idempotency-Key (storage lifecycle 11D).
      expect(mockApiPost).toHaveBeenCalledWith(
        "/api/v1/infrastructure/stack/deploy-background",
        { stack_type: "kubernetes" },
        { idempotencyKey: expect.any(String) },
      );
    });
  });

  // Test 27: Operational view when deployed
  it("shows operational view when compute is deployed", async () => {
    const components = [
      {
        key: "nextflow",
        name: "Nextflow",
        category: "pipeline_orchestration",
        description: "Pipeline orchestration",
        cost_estimate: "$0",
        dependencies: ["kubernetes_cluster"],
        status: "disabled",
        configurable: false,
      },
    ];

    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents(components));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Active")).toBeInTheDocument();
    });
    expect(screen.getByText(/Kubernetes \+ GCS/)).toBeInTheDocument();
    expect(screen.getByText("Nextflow")).toBeInTheDocument();
  });

  // T21: renders the queued_for_infra status the wizard's batch endpoint writes
  it("renders queued_for_infra as a Queued badge without crashing", async () => {
    const components = [
      {
        key: "nextflow",
        name: "Nextflow",
        category: "pipeline_orchestration",
        description: "Pipeline orchestration",
        cost_estimate: "$0",
        dependencies: ["kubernetes_cluster"],
        status: "queued_for_infra",
        configurable: false,
      },
    ];

    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents(components));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Nextflow")).toBeInTheDocument();
    });
    // The badge text should communicate the queued state explicitly,
    // not the default "Disabled" fallback.
    expect(screen.getByText(/Queued/i)).toBeInTheDocument();
  });

  // Test 28: Cluster status card shows pool info
  it("cluster status card shows pool info", async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents([]));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("bioaf-myorg")).toBeInTheDocument();
    });
    expect(screen.getByText(/bioaf-pipelines/)).toBeInTheDocument();
    expect(screen.getByText(/bioaf-interactive/)).toBeInTheDocument();
    expect(screen.getByText(/n2-highmem-8/)).toBeInTheDocument();
    expect(screen.getByText(/n2-standard-4/)).toBeInTheDocument();
  });

  // Test 29: Full names, no "K8s"
  it("components use full names, no K8s abbreviation", async () => {
    const components = [
      {
        key: "nextflow",
        name: "Nextflow",
        category: "pipeline_orchestration",
        description: "Pipeline orchestration",
        cost_estimate: "$0",
        dependencies: ["kubernetes_cluster"],
        status: "disabled",
        configurable: false,
      },
      {
        key: "jupyterhub",
        name: "JupyterHub",
        category: "analysis",
        description: "Jupyter on Kubernetes",
        cost_estimate: "$50-$200",
        dependencies: ["kubernetes_cluster"],
        status: "disabled",
        configurable: true,
      },
    ];

    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents(components));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Nextflow")).toBeInTheDocument();
    });

    // Check that no text node contains "K8s"
    const body = document.body.textContent || "";
    expect(body).not.toContain("K8s");
  });

  // Test 30: Configure panel expands
  it("configure panel expands on click", async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents([]));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText(/Configure/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText(/Configure/i));

    await waitFor(() => {
      expect(screen.getByText(/Pipeline Pool/i)).toBeInTheDocument();
      expect(screen.getByText(/Interactive Pool/i)).toBeInTheDocument();
    });
  });

  // Test 31: Teardown shows confirmation modal
  it("teardown link shows confirmation modal", async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents([]));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Teardown")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText("Teardown"));

    await waitFor(() => {
      expect(screen.getByText(/Teardown Compute Stack/i)).toBeInTheDocument();
      expect(
        screen.getByText(/terminate all running workloads/i)
      ).toBeInTheDocument();
    });
  });

  // Test 32: Teardown requires checkbox
  it("teardown button disabled until checkbox checked", async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents([]));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Teardown")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText("Teardown"));

    await waitFor(() => {
      expect(screen.getByText(/Teardown Compute Stack/i)).toBeInTheDocument();
    });

    // Find all buttons with "Teardown" text - the confirm button in the modal
    const teardownButtons = screen.getAllByRole("button").filter(
      (btn) => btn.textContent === "Teardown"
    );
    // The last one is the confirm button inside the modal
    const confirmBtn = teardownButtons[teardownButtons.length - 1];
    expect(confirmBtn).toBeDisabled();

    // Check the checkbox
    const checkbox = screen.getByRole("checkbox");
    fireEvent.click(checkbox);

    // Now the button should be enabled
    expect(confirmBtn).toBeEnabled();
  });

  // Test 33: Enable calls toggle API
  it("enable button calls toggle API", async () => {
    const components = [
      {
        key: "nextflow",
        name: "Nextflow",
        category: "pipeline_orchestration",
        description: "Pipeline orchestration",
        cost_estimate: "$0",
        dependencies: ["kubernetes_cluster"],
        status: "disabled",
        configurable: false,
      },
    ];

    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents(components));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });
    mockApiPost.mockResolvedValue({ component_key: "nextflow", enabled: true, status: "enabled" });

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Nextflow")).toBeInTheDocument();
    });

    const enableBtn = screen.getByRole("button", { name: /Enable/i });
    await act(async () => {
      fireEvent.click(enableBtn);
    });

    expect(mockApiPost).toHaveBeenCalledWith(
      "/api/v1/infrastructure/stack/components/nextflow/toggle"
    );
  });

  // Test 34: Dependency enforcement
  it("shows dependency warning when toggling without dependencies met", async () => {
    const components = [
      {
        key: "nextflow",
        name: "Nextflow",
        category: "pipeline_orchestration",
        description: "Pipeline orchestration",
        cost_estimate: "$0",
        dependencies: ["kubernetes_cluster"],
        status: "disabled",
        configurable: false,
      },
    ];

    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents(components));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    // Mock toggle returning a 400 error
    mockApiPost.mockRejectedValue(
      Object.assign(new Error("Dependency not met: kubernetes_cluster must be enabled first"), {
        status: 400,
      })
    );

    await act(async () => {
      render(<InfraComponentsPage />);
    });

    await waitFor(() => {
      expect(screen.getByText("Nextflow")).toBeInTheDocument();
    });

    const enableBtn = screen.getByRole("button", { name: /Enable/i });
    await act(async () => {
      fireEvent.click(enableBtn);
    });

    await waitFor(() => {
      expect(screen.getByText(/dependency/i)).toBeInTheDocument();
    });
  });

  // Tests 35-37: "Apply and redeploy" is gated by a confirmation.
  //
  // Replacing a machine type recreates the node pool, which stops pipelines and
  // notebooks running on it. That is irreversible for the running work, and the
  // button used to POST on the first click with only a warning paragraph above
  // it. Note this gate is client-side only: the backend keeps the single-request
  // auto-apply flow that e4ed8f9 introduced, so this does not restore the
  // two-step awaiting_confirmation state machine that commit removed.
  async function openConfigPanel() {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes("terraform/status")) return Promise.resolve(mockTfStatus());
      if (url.includes("terraform/runs")) return Promise.resolve({ runs: [] });
      if (url.includes("stack/status")) return Promise.resolve(mockClusterStatus());
      if (url.includes("stack/components")) return Promise.resolve(mockStackComponents([]));
      if (url.includes("storage/buckets")) return Promise.resolve({ buckets: [] });
      if (url.includes("cluster/config"))
        return Promise.resolve({
          k8s_pipeline_machine_type: "n2-highmem-8",
          k8s_pipeline_max_nodes: 20,
          k8s_pipeline_use_spot: true,
          k8s_interactive_machine_type: "n2-standard-4",
          k8s_interactive_max_nodes: 5,
        });
      return Promise.reject(new Error("Not found"));
    });

    await act(async () => {
      render(<InfraComponentsPage />);
    });
    await waitFor(() => {
      expect(screen.getByText(/Configure/i)).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText(/Configure/i));
    await waitFor(() => {
      expect(screen.getByText(/Pipeline Pool/i)).toBeInTheDocument();
    });

  }

  /** Scaling only. Does NOT recreate a node pool, so nothing running is lost. */
  async function editMaxNodes() {
    // Both pools have a "Max Nodes" field; the first is the pipeline pool.
    const maxNodes = screen.getAllByLabelText(/Max Nodes/i)[0];
    await act(async () => {
      fireEvent.change(maxNodes, { target: { value: "30" } });
    });
  }

  /** Replacing the machine type recreates the pool and stops work on it. */
  async function editMachineType() {
    // Both pools have a "Machine Size" select; the first is the pipeline pool.
    const select = screen.getAllByLabelText(/Machine Size/i)[0] as HTMLSelectElement;
    const other = Array.from(select.options).find(
      (o) => o.value !== select.value
    )!;
    await act(async () => {
      fireEvent.change(select, { target: { value: other.value } });
    });
  }

  async function clickApply() {
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Apply and redeploy/i }));
    });
  }

  function expectNoRedeploy() {
    expect(mockApiPost).not.toHaveBeenCalledWith(
      expect.stringContaining("cluster/config"),
      expect.anything()
    );
  }

  it("does not redeploy on the first click of Apply and redeploy", async () => {
    await openConfigPanel();
    await editMaxNodes();
    await clickApply();

    expectNoRedeploy();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("warns that work stops only when a machine type is being replaced", async () => {
    await openConfigPanel();
    await editMachineType();
    await clickApply();

    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toMatch(/node pool/i);
    expect(dialog.textContent).toMatch(/pipelines and notebooks/i);
  });

  it("does not claim work stops when only the node count changed", async () => {
    // Scaling does not recreate the pool. A dialog that said otherwise would be
    // the same class of defect as a control that lies about what it does.
    await openConfigPanel();
    await editMaxNodes();
    await clickApply();

    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).not.toMatch(/pipelines and notebooks/i);
    expect(dialog.textContent).toMatch(/redeploy/i);
  });

  it("changes nothing when the confirmation is cancelled", async () => {
    await openConfigPanel();
    await editMachineType();
    await clickApply();

    await act(async () => {
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", { name: /^Cancel$/i })
      );
    });

    expectNoRedeploy();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("redeploys once the confirmation is accepted", async () => {
    mockApiPost.mockResolvedValue({});
    await openConfigPanel();
    await editMaxNodes();
    await clickApply();

    await act(async () => {
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", { name: /Redeploy/i })
      );
    });

    await waitFor(() => {
      expect(mockApiPost).toHaveBeenCalledWith(
        expect.stringContaining("cluster/config"),
        expect.objectContaining({ k8s_pipeline_max_nodes: 30 })
      );
    });
  });
});
