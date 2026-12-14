/**
 * The Configure panel presents a quota verdict the same way on both clouds (step 07): the current
 * pool's capacity line, the pending edit's verdict, and Apply refused only for a pool that could not
 * build one node. AWS verdicts name native Service Quotas codes, as GCP names its quota metrics.
 */
import { fireEvent, render, screen, waitFor } from "@/testing/renderWithProviders";
import { api } from "@/lib/api";

jest.mock("@/lib/api", () => ({ ...jest.requireActual("@/lib/api"), api: { get: jest.fn(), post: jest.fn() } }));
jest.mock("@/hooks/useCapabilities", () => ({
  useCapabilities: () => ({ has: () => true, capabilities: {}, loading: false }),
}));
jest.mock("@/hooks/useInfrastructureActions", () => ({
  useInfrastructureActions: () => ({ allowed: () => true, stillAllowed: () => true, reason: () => null }),
}));

import { ClusterStatusCard } from "./ClusterStatusCard";
import type { QuotaVerdict } from "./clusterQuotaVerdict";
import type { ClusterConfig, NodePoolInfo, StackStatus } from "./infrastructureTypes";

type Provider = "gcp" | "aws";

const CLOUD: Record<
  Provider,
  { machine: string; interactive: string; disk: string; unit: string; cpuMetric: string; diskMetric: string }
> = {
  gcp: {
    machine: "n2-highmem-16",
    interactive: "e2-standard-8",
    disk: "pd-standard",
    unit: "GB",
    cpuMetric: "CPUS",
    diskMetric: "SSD_TOTAL_GB",
  },
  aws: {
    machine: "r5.4xlarge",
    interactive: "m5.2xlarge",
    disk: "gp3",
    unit: "GiB",
    cpuMetric: "L-34B43A08",
    diskMetric: "L-7A658B76",
  },
};

function catalog(provider: Provider) {
  const c = CLOUD[provider];
  return {
    provider,
    pipeline_machines: [
      { value: c.machine, label: "16 vCPU", description: "Standard pipelines", recommended: true, cpu: 16, memory_gb: 128 },
    ],
    interactive_machines: [
      { value: c.interactive, label: "8 vCPU", description: "General-purpose", recommended: true, cpu: 8, memory_gb: 32 },
    ],
    disk_types: [{ value: c.disk, label: c.disk }],
    disk_unit: c.unit,
  };
}

function pool(name: string, machine: string): NodePoolInfo {
  return { name, machine_type: machine, min_nodes: 0, max_nodes: 20, current_nodes: 0, spot: true, status: "RUNNING" };
}

function status(provider: Provider): StackStatus {
  const c = CLOUD[provider];
  return {
    compute_stack: "kubernetes",
    compute_deployed: true,
    storage_deployed: true,
    pubsub_configured: true,
    cluster: {
      cluster_name: "bioaf-acme-c0ffee",
      status: "RUNNING",
      node_count: 0,
      pipeline_pool: pool("bioaf-pipelines", c.machine),
      interactive_pool: pool("bioaf-interactive", c.interactive),
    },
    has_orphaned_clusters: false,
    cluster_unavailable: null,
  };
}

function config(provider: Provider, quota: QuotaVerdict | null): ClusterConfig {
  const c = CLOUD[provider];
  return {
    k8s_pipeline_machine_type: c.machine,
    k8s_pipeline_max_nodes: 20,
    k8s_pipeline_use_spot: true,
    k8s_pipeline_disk_size_gb: 100,
    k8s_pipeline_disk_type: c.disk,
    k8s_interactive_machine_type: c.interactive,
    k8s_interactive_max_nodes: 5,
    cloud_provider: provider,
    catalog: catalog(provider),
    unresolved_settings: [],
    pipeline_disk_change: "replace_pool",
    pipeline_machine_shape: { cpu: 16, memory_gb: 128 },
    interactive_machine_shape: { cpu: 8, memory_gb: 32 },
    pipeline_pool_quota: quota,
  };
}

const configRead = { loading: false, failed: false, stale: false, retry: jest.fn() };

function openPanel(provider: Provider, quota: QuotaVerdict | null) {
  render(
    <ClusterStatusCard
      stackStatus={status(provider)}
      clusterConfig={config(provider, quota)}
      configRead={configRead}
      cloudProvider={provider}
      onApplied={jest.fn()}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Configure" }));
}

function warn(provider: Provider): QuotaVerdict {
  const metric = CLOUD[provider].cpuMetric;
  return {
    status: "warn",
    achievable_nodes: 5,
    binding_metric: metric,
    message: `${metric} supports 5 of 20 nodes at these settings. The pool will run at reduced concurrency rather than fail.`,
  };
}

function block(provider: Provider): QuotaVerdict {
  const metric = CLOUD[provider].diskMetric;
  return {
    status: "block",
    achievable_nodes: 0,
    binding_metric: metric,
    message: `${metric} has 470 free in this region, but one node needs 500. This pool could not create a single node. The largest that fits is 470.`,
  };
}

const unverified: QuotaVerdict = {
  status: "unverified",
  achievable_nodes: null,
  binding_metric: null,
  message: "Could not read this region's quota, so the pool size was not verified.",
};

function applyButton() {
  return screen.getByRole("button", { name: "Apply and redeploy" });
}

beforeEach(() => {
  (api.post as jest.Mock).mockReset();
});

describe.each(["gcp", "aws"] as const)("on %s", (provider) => {
  test("the current pool's capacity names its binding quota", () => {
    openPanel(provider, warn(provider));
    expect(screen.getByTestId("pipeline-pool-capacity")).toHaveTextContent(
      `5 of 20 nodes available: limited by ${CLOUD[provider].cpuMetric}.`,
    );
  });

  test("an edit that cannot build one node is refused before Apply", async () => {
    (api.post as jest.Mock).mockResolvedValue(block(provider));
    openPanel(provider, warn(provider));
    fireEvent.change(screen.getByLabelText(/Node Disk \(/), { target: { value: "500" } });
    await waitFor(() =>
      expect(screen.getByTestId("cluster-quota-verdict")).toHaveTextContent(
        `These settings would build no nodes at all. ${CLOUD[provider].diskMetric} has 470 free`,
      ),
    );
    expect(applyButton()).toBeDisabled();
    expect(api.post).toHaveBeenCalledWith("/api/v1/infrastructure/cluster/config/preflight", {
      k8s_pipeline_disk_size_gb: 500,
    });
  });

  test("a reduced-concurrency edit warns and stays applicable", async () => {
    (api.post as jest.Mock).mockResolvedValue(warn(provider));
    openPanel(provider, null);
    fireEvent.change(screen.getByLabelText("Max Nodes", { selector: "#max-nodes" }), { target: { value: "20" } });
    fireEvent.change(screen.getByLabelText("Max Nodes", { selector: "#max-nodes" }), { target: { value: "19" } });
    await waitFor(() => expect(screen.getByTestId("cluster-quota-verdict")).toHaveTextContent("supports 5 of 20"));
    expect(applyButton()).toBeEnabled();
  });

  test("an unreadable quota keeps Apply usable", async () => {
    (api.post as jest.Mock).mockResolvedValue(unverified);
    openPanel(provider, unverified);
    expect(screen.getByTestId("pipeline-pool-capacity")).toHaveTextContent(
      "Capacity could not be verified against this region's quota.",
    );
    fireEvent.change(screen.getByLabelText("Max Nodes", { selector: "#max-nodes" }), { target: { value: "10" } });
    await waitFor(() => expect(screen.getByTestId("cluster-quota-verdict")).toHaveTextContent(/not verified/));
    expect(applyButton()).toBeEnabled();
  });
});
