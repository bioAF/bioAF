# Outputs mirror the GKE compute module's contract so the shared deploy flow can
# read cluster_name / cluster_endpoint / cluster_ca_cert the same way on both
# clouds. The runner "identity" values are IAM role ARNs on AWS (vs GCP SA
# emails); they are surfaced under the SAME keys the GCP module uses so the
# stack-deploy output mapping needs no per-cloud special-casing, PLUS explicit
# *_role_arn names for the AWS pod-identity (IRSA) wiring.

output "cluster_name" {
  value       = aws_eks_cluster.this.name
  description = "Name of the EKS cluster."
}

output "cluster_endpoint" {
  value       = aws_eks_cluster.this.endpoint
  description = "EKS cluster API server endpoint URL."
}

output "cluster_ca_cert" {
  value       = aws_eks_cluster.this.certificate_authority[0].data
  description = "EKS cluster CA certificate (base64), as for GKE."
  sensitive   = true
}

output "notebook_runner_sa_email" {
  value       = aws_iam_role.runner["notebook"].arn
  description = "IRSA role ARN for notebook pods (GCP key name reused; value is an ARN)."
}

output "cellxgene_runner_sa_email" {
  value       = aws_iam_role.runner["cellxgene"].arn
  description = "IRSA role ARN for cellxgene pods (GCP key name reused; value is an ARN)."
}

output "notebook_runner_role_arn" {
  value       = aws_iam_role.runner["notebook"].arn
  description = "IRSA role ARN for notebook pods."
}

output "pipeline_runner_role_arn" {
  value       = aws_iam_role.runner["pipeline"].arn
  description = "IRSA role ARN for Nextflow pipeline pods."
}

output "cellxgene_runner_role_arn" {
  value       = aws_iam_role.runner["cellxgene"].arn
  description = "IRSA role ARN for cellxgene viewer pods."
}

output "oidc_provider_arn" {
  value       = aws_iam_openid_connect_provider.oidc.arn
  description = "ARN of the cluster IRSA OIDC provider."
}

output "cluster_autoscaler_role_arn" {
  value       = aws_iam_role.cluster_autoscaler.arn
  description = "IRSA role ARN for the in-cluster Cluster Autoscaler (the kube-system cluster-autoscaler SA is annotated with this so the CA can call the EC2/ASG/EKS APIs)."
}

output "oidc_provider_url" {
  value       = aws_eks_cluster.this.identity[0].oidc[0].issuer
  description = "OIDC issuer URL of the cluster (for IRSA trust policies)."
}

output "cluster_security_group_id" {
  value       = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
  description = "EKS-managed cluster security group id."
}

output "vpc_id" {
  value       = aws_vpc.this.id
  description = "VPC the cluster runs in."
}

# --- Work-node (EC2) wiring (cleanup item 8b) ---------------------------------
# The app's EC2 work-node provider reads these to launch standalone analysis VMs
# into the cluster VPC. read_module_outputs maps them to the aws_work_node_*
# platform_config keys the provider's load_config reads.

output "work_node_subnet_id" {
  value       = aws_subnet.public[0].id
  description = "Public subnet work-node EC2 instances launch into."
}

# Every deployed public subnet a Work Node may be placed in, in index order (index zero first, the same subnet
# work_node_subnet_id names), as one versioned JSON document so a reader can refuse a mixed or partial value.
output "work_node_subnets" {
  value = jsonencode({
    version = 1
    vpc_id  = aws_vpc.this.id
    subnets = [for subnet in aws_subnet.public : { id = subnet.id, availability_zone = subnet.availability_zone }]
  })
  description = "Ordered Work Node placement candidates (versioned JSON: vpc_id and each subnet's id and availability zone)."
}

output "work_node_security_group_id" {
  value       = aws_security_group.work_node.id
  description = "Security group for work-node EC2 instances (SSH ingress)."
}

output "work_node_instance_profile" {
  value       = aws_iam_instance_profile.work_node.name
  description = "IAM instance profile (S3 access) attached to work-node EC2 instances."
}

output "backend_sync_security_group_id" {
  value       = local.backend_sync_private ? aws_security_group.backend_sync[0].id : ""
  description = "Security group Work Nodes join so the backend can save their outputs over VPC peering (empty: public sync)."
}

output "control_plane_log_reader_policy_json" {
  value       = data.aws_iam_policy_document.control_plane_log_reader.json
  description = "IAM policy document granting read access to this cluster's control-plane logs. An operator creates it and attaches it to designated operator roles."
}

output "control_plane_log_group_name" {
  value       = aws_cloudwatch_log_group.control_plane.name
  description = "CloudWatch log group receiving the EKS control-plane logs."
}

output "workload_log_collector_role_arn" {
  description = "IRSA role of the EKS workload log collector (its own service account in bioaf-logging)"
  value       = aws_iam_role.workload_log_collector.arn
}

output "workload_log_group_name" {
  description = "This installation's CloudWatch Logs workload group (installer-created; the collector writes it)"
  value       = local.workload_log_group
}
