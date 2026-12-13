/**
 * The cluster configuration panel renders the installation's provider (step 06): AWS shows EC2 and
 * EBS choices, an unread disk type as unknown, and a confirmation that says what the edit does to
 * its node groups. GCP's panel and confirmation are unchanged.
 */
import { fireEvent, render, screen, within } from "@/testing/renderWithProviders";

jest.mock("@/lib/api", () => ({ ...jest.requireActual("@/lib/api"), api: { get: jest.fn(), post: jest.fn() } }));
jest.mock("@/hooks/useCapabilities", () => ({
  useCapabilities: () => ({ has: () => true, capabilities: {}, loading: false }),
}));
jest.mock("@/hooks/useInfrastructureActions", () => ({
  useInfrastructureActions: () => ({ allowed: () => true, stillAllowed: () => true, reason: () => null }),
}));

import { ClusterStatusCard } from "./ClusterStatusCard";
import type { ClusterConfig, NodePoolInfo, StackStatus } from "./infrastructureTypes";

const CATALOG = {
  provider: "aws",
  pipeline_machines: [
    { value: "r5.2xlarge", label: "8 vCPU / 64 GiB RAM", description: "Small pipelines", recommended: false, cpu: 8, memory_gb: 64 },
    { value: "r5.4xlarge", label: "16 vCPU / 128 GiB RAM", description: "Standard pipelines", recommended: true, cpu: 16, memory_gb: 128 },
  ],
  interactive_machines: [
    { value: "m5.2xlarge", label: "8 vCPU / 32 GiB RAM", description: "General-purpose analysis", recommended: true, cpu: 8, memory_gb: 32 },
    { value: "r5.4xlarge", label: "16 vCPU / 128 GiB RAM", description: "Very large datasets", recommended: false, cpu: 16, memory_gb: 128 },
  ],
  disk_types: [
    { value: "gp3", label: "General Purpose SSD (gp3) - baseline 3000 IOPS" },
    { value: "gp2", label: "General Purpose SSD (gp2) - IOPS scale with size" },
  ],
  disk_unit: "GiB",
};

function pool(name: string, machine: string): NodePoolInfo {
  return { name, machine_type: machine, min_nodes: 0, max_nodes: 20, current_nodes: 0, spot: true, status: "ACTIVE" };
}

const STATUS: StackStatus = {
  compute_stack: "kubernetes",
  compute_deployed: true,
  storage_deployed: true,
  pubsub_configured: true,
  cluster: {
    cluster_name: "bioaf-acme-c0ffee",
    status: "ACTIVE",
    node_count: 0,
    pipeline_pool: pool("bioaf-pipelines", "r5.4xlarge"),
    interactive_pool: pool("bioaf-interactive", "m5.2xlarge"),
  },
  has_orphaned_clusters: false,
  cluster_unavailable: null,
};

function awsConfig(overrides: Partial<ClusterConfig> = {}): ClusterConfig {
  return {
    k8s_pipeline_machine_type: "r5.4xlarge",
    k8s_pipeline_max_nodes: 20,
    k8s_pipeline_use_spot: true,
    k8s_pipeline_disk_size_gb: 100,
    k8s_pipeline_disk_type: null,
    k8s_interactive_machine_type: "m5.2xlarge",
    k8s_interactive_max_nodes: 5,
    cloud_provider: "aws",
    catalog: CATALOG,
    unresolved_settings: ["k8s_pipeline_disk_type"],
    pipeline_disk_change: "replace_pool",
    pipeline_machine_shape: { cpu: 16, memory_gb: 128 },
    interactive_machine_shape: { cpu: 8, memory_gb: 32 },
    ...overrides,
  };
}

const configRead = { loading: false, failed: false, stale: false, retry: jest.fn() };

function openPanel(config: ClusterConfig) {
  render(
    <ClusterStatusCard stackStatus={STATUS} clusterConfig={config} configRead={configRead} cloudProvider="aws" onApplied={jest.fn()} />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Configure" }));
}

function optionValues(select: HTMLElement): string[] {
  return within(select).getAllByRole("option").map((o) => (o as HTMLOptionElement).value);
}

test("AWS offers EC2 machine types and EBS disk types in GiB", () => {
  openPanel(awsConfig({ k8s_pipeline_disk_type: "gp3", unresolved_settings: [] }));
  expect(optionValues(screen.getAllByLabelText("Machine Size")[0])).toEqual(["r5.2xlarge", "r5.4xlarge"]);
  expect(screen.getByLabelText("Node Disk (GiB)")).toBeInTheDocument();
  expect(optionValues(screen.getByLabelText("Node Disk Type"))).toEqual(["gp3", "gp2"]);
});

test("an unread disk type is shown as unknown and is not applied as an edit", () => {
  openPanel(awsConfig());
  const diskType = screen.getByLabelText("Node Disk Type") as HTMLSelectElement;
  expect(diskType.value).toBe("");
  expect(within(diskType).getByRole("option", { name: "Current type not read yet" })).toBeInTheDocument();
  // Nothing edited: nothing to apply.
  expect(screen.getByRole("button", { name: "Apply and redeploy" })).toBeDisabled();
});

test("the interactive pool's notebook support comes from its EC2 shape", () => {
  openPanel(awsConfig());
  expect(screen.getAllByText("Supports small and medium notebooks").length).toBeGreaterThan(0);
});

test("a Spot change on AWS is confirmed as replacing the pipeline node group", () => {
  openPanel(awsConfig());
  const spot = screen.getByText("Spot Instances").parentElement as HTMLElement;
  fireEvent.click(within(spot).getAllByRole("button")[1]);
  fireEvent.click(screen.getByRole("button", { name: "Apply and redeploy" }));
  expect(screen.getByText("Replace pool nodes and redeploy?")).toBeInTheDocument();
  expect(screen.getByText(/The pipeline node group is replaced/)).toBeInTheDocument();
});

test("a disk change on a template-managed AWS group is confirmed as recycling its nodes", () => {
  openPanel(awsConfig({ pipeline_disk_change: "recycle_nodes", k8s_pipeline_disk_type: "gp3", unresolved_settings: [] }));
  fireEvent.change(screen.getByLabelText("Node Disk (GiB)"), { target: { value: "200" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply and redeploy" }));
  expect(screen.getByText(/The pipeline nodes are replaced with new ones/)).toBeInTheDocument();
  expect(screen.queryByText(/work already running continues/)).not.toBeInTheDocument();
});

test("a disk managed by an outside launch template cannot be edited here", () => {
  openPanel(awsConfig({ pipeline_disk_change: "unsupported", k8s_pipeline_disk_type: "io1", unresolved_settings: [] }));
  expect(screen.getByLabelText("Node Disk (GiB)")).toBeDisabled();
  expect(screen.getByLabelText("Node Disk Type")).toBeDisabled();
  expect(screen.getByTestId("disk-managed-elsewhere")).toBeInTheDocument();
});

test("GCP keeps its confirmation for a machine change", () => {
  const gcp: ClusterConfig = {
    k8s_pipeline_machine_type: "n2-highmem-16",
    k8s_pipeline_max_nodes: 20,
    k8s_pipeline_use_spot: true,
    k8s_pipeline_disk_size_gb: 100,
    k8s_pipeline_disk_type: "pd-standard",
    k8s_interactive_machine_type: "e2-standard-8",
    k8s_interactive_max_nodes: 5,
  };
  render(
    <ClusterStatusCard stackStatus={STATUS} clusterConfig={gcp} configRead={configRead} cloudProvider="gcp" onApplied={jest.fn()} />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Configure" }));
  expect(screen.getByLabelText("Node Disk (GB)")).toBeInTheDocument();
  fireEvent.change(screen.getAllByLabelText("Machine Size")[0], { target: { value: "n2-highmem-32" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply and redeploy" }));
  expect(screen.getByText("Replace the machine type and redeploy?")).toBeInTheDocument();
});
