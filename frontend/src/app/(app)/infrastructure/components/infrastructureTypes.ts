import type { components } from "../../../../../contracts/internal-api";
import type { QuotaVerdict } from "./clusterQuotaVerdict";

type Schemas = components["schemas"];

/** The provider's configuration choices, as GET /cluster/config reports them. */
export type ClusterCatalog = Schemas["ClusterCatalogResponse"];
export type ClusterMachineChoice = Schemas["ClusterMachineOptionResponse"];
export type MachineShape = Schemas["MachineShapeResponse"];

/** What the infrastructure components page reads from the stack endpoints. */

export interface TerraformStatus {
  terraform_initialized: boolean;
  terraform_state_bucket: string;
  gcp_credentials_configured: boolean;
  // Whether the active cloud's credentials are configured, as the bootstrap endpoint checks them.
  credentials_configured?: boolean;
  active_run_id: number | null;
  active_run_status: string | null;
}

export interface TerraformRun {
  id: number;
  action: string;
  module_name: string | null;
  status: string;
  resources_planned: number | null;
  resources_completed: number;
  triggered_by_user_id: number;
  started_at: string;
  completed_at: string | null;
  error_message: string | null;
  plan_json: object | null;
  terraform_state_url: string | null;
}

export interface NodePoolInfo {
  name: string;
  machine_type: string;
  min_nodes: number;
  max_nodes: number;
  /** Nodes observed running; null when they could not be read. */
  current_nodes: number | null;
  /** The provider's target size, where it reports one (EKS); never shown as the running count. */
  desired_nodes?: number | null;
  spot: boolean;
  status: string;
}

export interface ClusterInfo {
  cluster_name: string;
  status: string;
  node_count: number | null;
  pipeline_pool: NodePoolInfo;
  interactive_pool: NodePoolInfo;
}

export interface StackStatus {
  compute_stack: string | null;
  compute_deployed: boolean;
  storage_deployed: boolean;
  pubsub_configured: boolean;
  cluster: ClusterInfo | null;
  has_orphaned_clusters: boolean;
  /** Compute is deployed but its live status could not be read. */
  cluster_unavailable?: "cluster_location_unknown" | "provider_denied" | "provider_unavailable" | null;
}

export interface ComponentDef {
  key: string;
  name: string;
  category: string;
  description: string;
  cost_estimate: string;
  dependencies: string[];
  status: string;
  configurable: boolean;
}

export interface ComponentsData {
  compute_stack: string | null;
  compute_deployed: boolean;
  storage_deployed: boolean;
  components: ComponentDef[];
}

export interface ClusterConfig {
  k8s_pipeline_machine_type: string;
  k8s_pipeline_max_nodes: number;
  k8s_pipeline_use_spot: boolean;
  k8s_pipeline_disk_size_gb: number;
  /** null while an existing pool's disk type has not been read (AWS); see unresolved_settings. */
  k8s_pipeline_disk_type: string | null;
  k8s_interactive_machine_type: string;
  k8s_interactive_max_nodes: number;
  // What the CURRENT pool can build. Terraform reporting success and GKE reporting
  // RUNNING were both true of a pool with zero capacity; this is what tells them apart.
  pipeline_pool_quota?: QuotaVerdict | null;
  cloud_provider?: Schemas["ClusterConfigResponse"]["cloud_provider"];
  catalog?: ClusterCatalog | null;
  unresolved_settings?: Schemas["ClusterConfigResponse"]["unresolved_settings"];
  /** What a pipeline disk change does here: replace_pool, recycle_nodes or unsupported. */
  pipeline_disk_change?: Schemas["ClusterConfigResponse"]["pipeline_disk_change"];
  pipeline_machine_shape?: MachineShape | null;
  interactive_machine_shape?: MachineShape | null;
}
