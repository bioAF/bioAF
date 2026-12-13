variable "region" {
  type        = string
  description = "AWS region for the EKS cluster and its node groups."
}

variable "org_slug" {
  type        = string
  description = "Organization slug used in resource naming (matches the GCP module)."
}

variable "stack_uid" {
  type        = string
  default     = "pending"
  description = "Short unique id appended to resource names so a redeploy after teardown does not collide. Defaults to 'pending' so terraform destroy works from state without the original value (mirrors the GCP module)."
}

variable "account_id" {
  type        = string
  default     = ""
  description = "AWS account id (used for tagging / cross-checks; S3 bucket ARNs do not need it)."
}

variable "app_role_arn" {
  type        = string
  default     = ""
  description = "ARN of the bioaf-app IAM role (the EC2 instance profile the backend runs as). Granted an EKS access entry with cluster-admin so the app can drive the cluster out-of-cluster via the ClusterAuth seam (the EKS analog of the GKE OAuth-token path). When empty, no access entry is created and an operator must wire cluster access manually."
}

variable "kubernetes_version" {
  type        = string
  default     = "1.36"
  description = "EKS control-plane Kubernetes version for a new cluster. An existing cluster keeps its version (EKS upgrades one minor at a time; upgrade it with the AWS console or CLI). Keep in step with AUTOSCALER_IMAGES/DEFAULT_IMAGE in app/adapters/compute/cluster_autoscaler.py."
}

variable "vpc_cidr" {
  type        = string
  default     = "10.0.0.0/16"
  description = "CIDR for the dedicated VPC the cluster runs in."
}

variable "work_node_ssh_cidr" {
  type        = string
  default     = "0.0.0.0/0"
  description = "CIDR allowed to SSH to work-node EC2 instances (MVP default open; tighten in Stage 7)."
}

# --- Node group sizing (the AWS analogs of the GCP k8s_* machine types) ---
#
# GCP -> AWS instance mapping keeps vCPU/RAM close so behavior matches:
#   n2-highmem-16 (16/128)  -> r5.4xlarge  (16/128)  pipelines (high-mem genomics)
#   e2-standard-8 (8/32)    -> m5.2xlarge  (8/32)    interactive (notebooks)
#   e2-standard-2 (2/8)     -> t3.large    (2/8)     system addons / pipeline head

variable "pipeline_instance_type" {
  type        = string
  default     = "r5.4xlarge"
  description = "Instance type for the pipelines node group (high-mem, Spot)."
}

variable "pipeline_max_nodes" {
  type        = number
  default     = 20
  description = "Max nodes in the pipelines autoscaler."
}

variable "pipeline_use_spot" {
  type        = bool
  default     = true
  description = "Whether the pipelines node group uses Spot capacity (task pods, cheap + preemptible)."
}

# --- Pipelines node disk (the AWS counterparts of k8s_pipeline_disk_size_gb / _disk_type) ---
#
# The backend decides the representation per installation and passes it explicitly: a fresh group
# and one whose operator edited its disk use the managed launch template below; a group created
# before that template existed keeps EKS's own (disk_size on the group) until its disk is edited,
# because adopting a template replaces the group. The defaults are the safe legacy shape, so a plan
# that sends no settings never replaces an existing group.

variable "pipeline_launch_template" {
  type        = bool
  default     = false
  description = "Whether the pipelines node group uses the module's launch template for its root disk. Adopting it on an existing group replaces the group; the backend sets it for fresh groups and explicit disk edits only."
}

variable "pipeline_disk_size_gb" {
  type        = number
  default     = 100
  description = "Root (boot and ephemeral) volume size of each pipelines node, in GiB."

  validation {
    condition     = var.pipeline_disk_size_gb >= 1 && floor(var.pipeline_disk_size_gb) == var.pipeline_disk_size_gb
    error_message = "The pipelines disk size must be a whole number of GiB."
  }
}

variable "pipeline_disk_type" {
  type        = string
  default     = "gp3"
  description = "EBS volume type of each pipelines node's root volume when the launch template is used. The application offers gp2 and gp3; other root-capable types an existing template already uses are preserved."

  validation {
    condition     = contains(["gp2", "gp3", "io1", "io2", "standard"], var.pipeline_disk_type)
    error_message = "The pipelines disk type must be an EBS root volume type (gp2, gp3, io1, io2 or standard)."
  }
}

variable "pipeline_metadata_options" {
  type = object({
    http_endpoint               = optional(string, "enabled")
    http_tokens                 = optional(string, "required")
    http_put_response_hop_limit = optional(number, 1)
    instance_metadata_tags      = optional(string, "disabled")
  })
  default     = {}
  description = "Instance metadata settings of the pipelines launch template. Explicit because EKS gives a group with a custom template a hop limit of 2 when the template leaves them unset, which lets ordinary pods reach the node's credentials. The defaults are EKS's own settings for a group without a template; the backend passes an adopting group's observed settings."
}

variable "pipeline_launch_template_override" {
  type = object({
    id      = string
    version = string
  })
  default     = null
  description = "A launch template the pipelines group already uses that this module did not create (attached outside bioAF). The backend passes it back unchanged so unrelated plans keep it rather than replacing the group; it is never created or edited here."
}

variable "pipeline_root_volume" {
  type = object({
    device_name           = optional(string, "/dev/xvda")
    delete_on_termination = optional(bool, true)
    encrypted             = optional(bool)
    kms_key_id            = optional(string)
  })
  default     = {}
  description = "Root-volume facts carried into the launch template when a group adopts it: the device the AMI boots from, and the deletion and encryption settings the previous template set explicitly (unset: the account's EBS defaults apply, as before)."
}

variable "pipeline_head_instance_type" {
  type        = string
  default     = "t3.large"
  description = "Instance type for the pipeline-head node group. On-demand: the Nextflow head pod must survive the whole run (Spot preemption would kill the workflow)."
}

variable "pipeline_head_max_nodes" {
  type        = number
  default     = 5
  description = "Max nodes in the pipeline-head autoscaler."
}

variable "interactive_instance_type" {
  type        = string
  default     = "m5.2xlarge"
  description = "Instance type for the interactive (notebook) node group. On-demand."
}

variable "interactive_max_nodes" {
  type        = number
  default     = 5
  description = "Max nodes in the interactive autoscaler."
}

variable "system_instance_type" {
  type        = string
  default     = "t3.large"
  description = "Instance type for the always-on system node group (CoreDNS, EBS CSI controller, etc.)."
}

variable "system_max_nodes" {
  type        = number
  default     = 2
  description = "Max nodes in the system node group (min is 1 so addons always have a home)."
}

variable "app_vpc_id" {
  type        = string
  default     = ""
  description = "The application VM's VPC, recorded by the backend; peered for private backend sync (plan 03B). Empty: no peering."
}

variable "app_security_group_id" {
  type        = string
  default     = ""
  description = "The application VM's security group, the only source the backend-sync group admits on tcp:22."
}

# --- EKS API endpoint access (plan 04C) ------------------------------------------
#
# The backend chooses these per installation (private-only, restricted public, or an existing
# cluster's preserved settings) and always passes them explicitly. The defaults are the fresh-install
# private-only shape.

variable "endpoint_public_access" {
  type        = bool
  default     = false
  description = "Whether the Kubernetes API is reachable from the internet (restricted by public_access_cidrs)."
}

variable "endpoint_private_access" {
  type        = bool
  default     = true
  description = "Whether the Kubernetes API is reachable from inside the VPC and peered networks."

  validation {
    condition     = var.endpoint_public_access || var.endpoint_private_access
    error_message = "At least one of the public or private Kubernetes API endpoints must be enabled."
  }
}

variable "public_access_cidrs" {
  type        = list(string)
  default     = []
  description = "Source CIDRs allowed to reach the public endpoint. Empty when the public endpoint is off."
}

# --- EKS control-plane logging (plan 04C) ----------------------------------------

variable "control_plane_log_types" {
  type        = list(string)
  default     = ["api", "audit", "authenticator", "controllerManager", "scheduler"]
  description = "EKS control-plane log types exported to CloudWatch."
}

variable "control_plane_log_retention_days" {
  type        = number
  default     = 30
  description = "How long CloudWatch keeps control-plane logs. Bounds storage time, not ingestion cost."

  validation {
    condition = contains(
      [1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653],
      var.control_plane_log_retention_days
    )
    error_message = "Retention must be a CloudWatch Logs retention value (for example 30, 90 or 365 days)."
  }
}

variable "adopt_control_plane_log_group" {
  type        = bool
  default     = false
  description = "Set by the backend when the cluster's log group already exists outside this state, so it is imported instead of created."
}

variable "role_paths" {
  type        = map(string)
  default     = {}
  description = "IAM path of each existing role in state, by name. The backend reads it from state and drops roles deleted in AWS, so existing roles never move and a missing one is recreated under new_role_path (plan 04B)."
}

variable "profile_paths" {
  type        = map(string)
  default     = {}
  description = "IAM path of each existing instance profile in state, by name, kept apart from role_paths because a Work Node role and its profile share a name (plan 04B)."
}

variable "new_role_path" {
  type        = string
  default     = "/"
  description = "IAM path for roles and instance profiles not yet in state. The backend passes /bioaf/; the default only matters when it does not (destroy, output reads)."
}
