/**
 * The cluster configuration form's choices and redeploy impact, per provider.
 *
 * The configuration read carries the provider's catalog (GET /cluster/config). GCP renders the same
 * choices and confirmation it always has; AWS renders native EC2 instance types and EBS volume types
 * and describes what an edit does to its node groups. A configured value outside the list is kept
 * visible as the current setting, never replaced by a different selection.
 */
import {
  INTERACTIVE_MACHINE_OPTIONS,
  PIPELINE_MACHINE_OPTIONS,
  formatMachineOptionLabel,
  type ClusterMachineOption,
} from "@/lib/clusterMachineOptions";
import { machineTypeCapacity } from "@/lib/notebookCapacity";
import { DISK_TYPE_OPTIONS } from "./clusterDiskOptions";
import type { ClusterConfig } from "./infrastructureTypes";

export interface SelectOption {
  value: string;
  label: string;
}

export type PoolKind = "pipeline" | "interactive";

function isAws(config: ClusterConfig): boolean {
  return config.cloud_provider === "aws";
}

function catalogMachines(config: ClusterConfig, kind: PoolKind): ClusterMachineOption[] {
  const catalog = config.catalog;
  if (!catalog || catalog.provider === "gcp") {
    return kind === "pipeline" ? PIPELINE_MACHINE_OPTIONS : INTERACTIVE_MACHINE_OPTIONS;
  }
  const choices = kind === "pipeline" ? catalog.pipeline_machines : catalog.interactive_machines;
  return choices.map((c) => ({
    value: c.value,
    label: c.label,
    description: c.description,
    recommended: c.recommended ?? false,
  }));
}

function memoryUnit(config: ClusterConfig): string {
  return isAws(config) ? "GiB" : "GB";
}

/** The CPU and memory behind a machine name on this installation, or null when unknown. */
export function shapeOf(config: ClusterConfig, name: string): { cpu: number; memory: number } | null {
  const listed = [...(config.catalog?.pipeline_machines ?? []), ...(config.catalog?.interactive_machines ?? [])].find(
    (c) => c.value === name,
  );
  if (listed) return { cpu: listed.cpu, memory: listed.memory_gb };
  const configured =
    name === config.k8s_pipeline_machine_type
      ? config.pipeline_machine_shape
      : name === config.k8s_interactive_machine_type
        ? config.interactive_machine_shape
        : null;
  if (configured) return { cpu: configured.cpu, memory: configured.memory_gb };
  // GCE names follow a parseable family naming; EC2 names are never read as GCE ones.
  return isAws(config) ? null : machineTypeCapacity(name);
}

/** The machine choices for a pool, with the configured value first when it is not one of them. */
export function machineOptions(config: ClusterConfig, kind: PoolKind): SelectOption[] {
  const options = catalogMachines(config, kind).map((o) => ({ value: o.value, label: formatMachineOptionLabel(o) }));
  const current = kind === "pipeline" ? config.k8s_pipeline_machine_type : config.k8s_interactive_machine_type;
  if (current && !options.some((o) => o.value === current)) {
    const shape = shapeOf(config, current);
    const size = shape ? ` - ${shape.cpu} vCPU / ${shape.memory} ${memoryUnit(config)} RAM` : "";
    options.unshift({ value: current, label: `${current}${size} - current setting` });
  }
  return options;
}

/** The disk type choices, with an unread or unoffered current type shown as such. */
export function diskTypeOptions(config: ClusterConfig): SelectOption[] {
  const listed = config.catalog?.disk_types ?? DISK_TYPE_OPTIONS;
  const options = listed.map((o) => ({ value: o.value, label: o.label }));
  const current = config.k8s_pipeline_disk_type;
  if (current === null) {
    options.unshift({ value: "", label: "Current type not read yet" });
  } else if (current && !options.some((o) => o.value === current)) {
    options.unshift({ value: current, label: `${current} - current setting` });
  }
  return options;
}

export function diskSizeLabel(config: ClusterConfig): string {
  return `Node Disk (${config.catalog?.disk_unit ?? "GB"})`;
}

export interface RedeployImpact {
  danger: boolean;
  title: string;
  paragraphs: string[];
}

type Edits = Partial<ClusterConfig>;

function changed<K extends keyof ClusterConfig>(config: ClusterConfig, edits: Edits, key: K): boolean {
  return edits[key] !== undefined && edits[key] !== config[key];
}

const UNCHANGED_IF_CANCELLED = "Nothing changes if you cancel.";

function gcpImpact(edits: Edits): RedeployImpact {
  // A change in a pool's node_config (machine type, node disk) is what forces GKE to recreate it.
  const recreates =
    edits.k8s_pipeline_machine_type !== undefined ||
    edits.k8s_pipeline_disk_size_gb !== undefined ||
    edits.k8s_pipeline_disk_type !== undefined ||
    edits.k8s_interactive_machine_type !== undefined;
  return recreates
    ? {
        danger: true,
        title: "Replace the machine type and redeploy?",
        paragraphs: [
          "Replacing a machine type recreates its node pool. Pipelines and notebooks running on that pool stop immediately and are not resumed.",
          UNCHANGED_IF_CANCELLED,
        ],
      }
    : {
        danger: false,
        title: "Redeploy the cluster now?",
        paragraphs: [
          "Applying these changes redeploys the cluster now. The node pools are kept, so work already running continues.",
          UNCHANGED_IF_CANCELLED,
        ],
      };
}

function awsImpact(config: ClusterConfig, edits: Edits): RedeployImpact {
  const effects: string[] = [];
  const pipelineDisk = changed(config, edits, "k8s_pipeline_disk_size_gb") || changed(config, edits, "k8s_pipeline_disk_type");
  const pipelineReplaced =
    changed(config, edits, "k8s_pipeline_machine_type") ||
    changed(config, edits, "k8s_pipeline_use_spot") ||
    (pipelineDisk && config.pipeline_disk_change !== "recycle_nodes");
  if (pipelineReplaced) {
    effects.push(
      "The pipeline node group is replaced. Pipeline tasks running on it stop immediately and are not resumed.",
    );
  } else if (pipelineDisk) {
    effects.push(
      "The pipeline nodes are replaced with new ones that have the new disk. Pipeline tasks running on them stop and are not resumed.",
    );
  }
  if (changed(config, edits, "k8s_interactive_machine_type")) {
    effects.push(
      "The interactive node group is replaced. Notebooks running on it stop immediately and are not resumed.",
    );
  }
  const lowered = (["k8s_pipeline_max_nodes", "k8s_interactive_max_nodes"] as const).some(
    (key) => changed(config, edits, key) && Number(edits[key]) < Number(config[key]),
  );
  if (lowered) {
    effects.push("Allowing fewer nodes than are running can remove nodes, which stops the work on them.");
  }
  if (effects.length === 0) {
    return {
      danger: false,
      title: "Redeploy the cluster now?",
      paragraphs: [
        "Applying these changes redeploys the cluster now. The node groups and their nodes are kept, so work already running continues.",
        UNCHANGED_IF_CANCELLED,
      ],
    };
  }
  return {
    danger: true,
    title: "Replace pool nodes and redeploy?",
    paragraphs: [...effects, UNCHANGED_IF_CANCELLED],
  };
}

/** What applying the pending edits does to running work, for the redeploy confirmation. */
export function redeployImpact(config: ClusterConfig, edits: Edits): RedeployImpact {
  return isAws(config) ? awsImpact(config, edits) : gcpImpact(edits);
}

/** The standing note under the form. */
export function redeployNote(config: ClusterConfig): string {
  return isAws(config)
    ? "Applying these changes redeploys the cluster immediately. Changing a machine type, Spot or the node disk replaces nodes, which stops pipelines and notebooks running on them."
    : "Applying these changes redeploys the cluster immediately. Replacing a machine type recreates its node pool, which stops pipelines and notebooks running on it.";
}
