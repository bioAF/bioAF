/**
 * The cluster configuration form's provider-aware choices and redeploy impact (step 06).
 *
 * GCP keeps exactly the choices and confirmation wording it has today. AWS shows its native EC2 and
 * EBS choices from the configuration's catalog, a configured value that is not in the list stays
 * visible as the current setting, and the confirmation describes what the change does to the pools.
 */
import {
  diskSizeLabel,
  diskTypeOptions,
  machineOptions,
  redeployImpact,
  shapeOf,
} from "./clusterConfigOptions";
import { PIPELINE_MACHINE_OPTIONS, INTERACTIVE_MACHINE_OPTIONS, formatMachineOptionLabel } from "@/lib/clusterMachineOptions";
import { DISK_TYPE_OPTIONS } from "./clusterDiskOptions";
import type { ClusterCatalog, ClusterConfig } from "./infrastructureTypes";

const AWS_CATALOG: ClusterCatalog = {
  provider: "aws",
  pipeline_machines: [
    { value: "r5.2xlarge", label: "8 vCPU / 64 GiB RAM", description: "Small pipelines", recommended: false, cpu: 8, memory_gb: 64 },
    { value: "r5.4xlarge", label: "16 vCPU / 128 GiB RAM", description: "Standard pipelines", recommended: true, cpu: 16, memory_gb: 128 },
  ],
  interactive_machines: [
    { value: "m5.xlarge", label: "4 vCPU / 16 GiB RAM", description: "Light analysis", recommended: false, cpu: 4, memory_gb: 16 },
    { value: "m5.2xlarge", label: "8 vCPU / 32 GiB RAM", description: "General-purpose analysis", recommended: true, cpu: 8, memory_gb: 32 },
  ],
  disk_types: [
    { value: "gp3", label: "General Purpose SSD (gp3) - baseline 3000 IOPS" },
    { value: "gp2", label: "General Purpose SSD (gp2) - IOPS scale with size" },
  ],
  disk_unit: "GiB",
};

function config(overrides: Partial<ClusterConfig> = {}): ClusterConfig {
  return {
    k8s_pipeline_machine_type: "n2-highmem-16",
    k8s_pipeline_max_nodes: 20,
    k8s_pipeline_use_spot: true,
    k8s_pipeline_disk_size_gb: 100,
    k8s_pipeline_disk_type: "pd-standard",
    k8s_interactive_machine_type: "e2-standard-8",
    k8s_interactive_max_nodes: 5,
    ...overrides,
  };
}

function awsConfig(overrides: Partial<ClusterConfig> = {}): ClusterConfig {
  return config({
    cloud_provider: "aws",
    catalog: AWS_CATALOG,
    k8s_pipeline_machine_type: "r5.4xlarge",
    k8s_pipeline_disk_type: "gp3",
    k8s_interactive_machine_type: "m5.2xlarge",
    pipeline_disk_change: "replace_pool",
    ...overrides,
  });
}

describe("machine choices", () => {
  test("GCP offers its existing lists with their existing labels", () => {
    const pipeline = machineOptions(config(), "pipeline");
    expect(pipeline.map((o) => o.value)).toEqual(PIPELINE_MACHINE_OPTIONS.map((o) => o.value));
    expect(pipeline.map((o) => o.label)).toEqual(PIPELINE_MACHINE_OPTIONS.map(formatMachineOptionLabel));
    expect(machineOptions(config(), "interactive").map((o) => o.label)).toEqual(
      INTERACTIVE_MACHINE_OPTIONS.map(formatMachineOptionLabel),
    );
  });

  test("AWS offers the catalog's EC2 types", () => {
    const pipeline = machineOptions(awsConfig(), "pipeline");
    expect(pipeline.map((o) => o.value)).toEqual(["r5.2xlarge", "r5.4xlarge"]);
    expect(pipeline[1].label).toBe("r5.4xlarge - 16 vCPU / 128 GiB RAM - Standard pipelines (recommended)");
  });

  test("a configured value outside the list stays visible as the current setting", () => {
    const gcp = machineOptions(config({ k8s_interactive_machine_type: "n2-standard-16" }), "interactive");
    expect(gcp[0]).toEqual({ value: "n2-standard-16", label: "n2-standard-16 - 16 vCPU / 64 GB RAM - current setting" });
    const aws = machineOptions(
      awsConfig({ k8s_pipeline_machine_type: "r6i.4xlarge", pipeline_machine_shape: { cpu: 16, memory_gb: 128 } }),
      "pipeline",
    );
    expect(aws[0]).toEqual({ value: "r6i.4xlarge", label: "r6i.4xlarge - 16 vCPU / 128 GiB RAM - current setting" });
  });

  test("an edit in progress is not duplicated as a current setting", () => {
    expect(machineOptions(awsConfig(), "pipeline").filter((o) => o.value === "r5.4xlarge")).toHaveLength(1);
  });
});

describe("disk choices", () => {
  test("GCP keeps its GCE disk types and GB", () => {
    expect(diskTypeOptions(config())).toEqual(DISK_TYPE_OPTIONS.map((o) => ({ value: o.value, label: o.label })));
    expect(diskSizeLabel(config())).toBe("Node Disk (GB)");
  });

  test("AWS offers EBS types in GiB", () => {
    expect(diskTypeOptions(awsConfig()).map((o) => o.value)).toEqual(["gp3", "gp2"]);
    expect(diskSizeLabel(awsConfig())).toBe("Node Disk (GiB)");
  });

  test("a disk type not read yet is shown as unknown, not as a default", () => {
    const options = diskTypeOptions(awsConfig({ k8s_pipeline_disk_type: null }));
    expect(options[0]).toEqual({ value: "", label: "Current type not read yet" });
    expect(options.slice(1).map((o) => o.value)).toEqual(["gp3", "gp2"]);
  });

  test("an existing type bioAF does not offer stays visible", () => {
    expect(diskTypeOptions(awsConfig({ k8s_pipeline_disk_type: "io1" }))[0]).toEqual({
      value: "io1",
      label: "io1 - current setting",
    });
  });
});

describe("machine shapes", () => {
  test("GCP reads shapes from GCE names; AWS from the catalog or the configuration", () => {
    expect(shapeOf(config(), "n2-highmem-16")).toEqual({ cpu: 16, memory: 128 });
    expect(shapeOf(awsConfig(), "m5.2xlarge")).toEqual({ cpu: 8, memory: 32 });
    expect(shapeOf(awsConfig({ interactive_machine_shape: { cpu: 32, memory_gb: 256 }, k8s_interactive_machine_type: "r6i.8xlarge" }), "r6i.8xlarge")).toEqual({ cpu: 32, memory: 256 });
    // An EC2 name is never parsed as a GCE one.
    expect(shapeOf(awsConfig(), "x2iedn.metal")).toBeNull();
  });
});

describe("redeploy impact", () => {
  test("GCP keeps today's confirmation for a machine or disk change", () => {
    for (const edit of [{ k8s_pipeline_machine_type: "n2-highmem-32" }, { k8s_pipeline_disk_size_gb: 200 }]) {
      const impact = redeployImpact(config(), edit);
      expect(impact.danger).toBe(true);
      expect(impact.title).toBe("Replace the machine type and redeploy?");
      expect(impact.paragraphs[0]).toBe(
        "Replacing a machine type recreates its node pool. Pipelines and notebooks running on that pool stop immediately and are not resumed.",
      );
    }
  });

  test("GCP keeps today's confirmation for a node-limit or Spot change", () => {
    for (const edit of [{ k8s_pipeline_max_nodes: 3 }, { k8s_pipeline_use_spot: false }]) {
      const impact = redeployImpact(config(), edit);
      expect(impact.danger).toBe(false);
      expect(impact.title).toBe("Redeploy the cluster now?");
      expect(impact.paragraphs[0]).toBe(
        "Applying these changes redeploys the cluster now. The node pools are kept, so work already running continues.",
      );
    }
  });

  test("on AWS a Spot change replaces the pipeline node group", () => {
    const impact = redeployImpact(awsConfig(), { k8s_pipeline_use_spot: false });
    expect(impact.danger).toBe(true);
    expect(impact.paragraphs.join(" ")).toMatch(/pipeline node group is replaced/);
  });

  test("on AWS an interactive machine change replaces the interactive node group", () => {
    const impact = redeployImpact(awsConfig(), { k8s_interactive_machine_type: "m5.xlarge" });
    expect(impact.danger).toBe(true);
    expect(impact.paragraphs.join(" ")).toMatch(/interactive node group is replaced/);
  });

  test("on AWS a disk change on a template-managed group recycles its nodes", () => {
    const impact = redeployImpact(awsConfig({ pipeline_disk_change: "recycle_nodes" }), { k8s_pipeline_disk_size_gb: 200 });
    expect(impact.danger).toBe(true);
    expect(impact.paragraphs.join(" ")).toMatch(/pipeline nodes are replaced with new ones/);
    expect(impact.paragraphs.join(" ")).not.toMatch(/continues/);
  });

  test("on AWS the first disk change replaces the pipeline node group", () => {
    const impact = redeployImpact(awsConfig({ pipeline_disk_change: "replace_pool" }), { k8s_pipeline_disk_type: "gp2" });
    expect(impact.danger).toBe(true);
    expect(impact.paragraphs.join(" ")).toMatch(/pipeline node group is replaced/);
  });

  test("on AWS a lower node limit does not promise running work continues", () => {
    const impact = redeployImpact(awsConfig(), { k8s_pipeline_max_nodes: 4 });
    expect(impact.danger).toBe(true);
    expect(impact.paragraphs.join(" ")).toMatch(/fewer nodes/);
    expect(impact.paragraphs.join(" ")).not.toMatch(/continues/);
  });

  test("on AWS a higher node limit keeps the node groups and running work", () => {
    const impact = redeployImpact(awsConfig(), { k8s_pipeline_max_nodes: 40 });
    expect(impact.danger).toBe(false);
    expect(impact.paragraphs[0]).toBe(
      "Applying these changes redeploys the cluster now. The node groups and their nodes are kept, so work already running continues.",
    );
  });
});
