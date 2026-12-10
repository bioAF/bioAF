/**
 * A pool's Current count is the nodes observed running. When they could not be read it shows the null marker,
 * never a target size or zero.
 */
import { render, screen } from "@/testing/renderWithProviders";

jest.mock("@/lib/api", () => ({ ...jest.requireActual("@/lib/api"), api: { get: jest.fn(), post: jest.fn() } }));
jest.mock("@/hooks/useCapabilities", () => ({
  useCapabilities: () => ({ has: () => false, capabilities: {}, loading: false }),
}));
jest.mock("@/hooks/useInfrastructureActions", () => ({
  useInfrastructureActions: () => ({
    allowed: () => true,
    stillAllowed: () => true,
    reason: () => null,
  }),
}));

import { NOT_SET } from "@/lib/placeholders";
import { ClusterStatusCard } from "./ClusterStatusCard";
import type { NodePoolInfo, StackStatus } from "./infrastructureTypes";

function pool(name: string, current_nodes: number | null): NodePoolInfo {
  return { name, machine_type: "m5.xlarge", min_nodes: 0, max_nodes: 10, current_nodes, desired_nodes: 2, spot: false, status: "RUNNING" };
}

function status(pipelineCurrent: number | null, interactiveCurrent: number | null): StackStatus {
  return {
    compute_stack: "kubernetes",
    compute_deployed: true,
    storage_deployed: true,
    pubsub_configured: true,
    cluster: {
      cluster_name: "bioaf-x",
      status: "RUNNING",
      node_count: null,
      pipeline_pool: pool("bioaf-pipelines", pipelineCurrent),
      interactive_pool: pool("bioaf-interactive", interactiveCurrent),
    },
    has_orphaned_clusters: false,
    cluster_unavailable: null,
  };
}

const configRead = { loading: false, failed: false, stale: false, retry: jest.fn() };

test("unknown current nodes show the null marker; observed counts show as numbers", () => {
  render(
    <ClusterStatusCard stackStatus={status(null, 0)} clusterConfig={null} configRead={configRead} cloudProvider="aws" onApplied={jest.fn()} />,
  );
  const currents = screen.getAllByText(/^Current:/).map((el) => el.textContent);
  expect(currents).toEqual([`Current: ${NOT_SET}`, "Current: 0"]);
});
