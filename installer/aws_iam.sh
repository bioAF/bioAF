#!/usr/bin/env bash
# bioAF AWS IAM documents owned by the installer (security plan 04B).
#
# The app's own permissions and every permission an app-created role can hold are customer-managed
# policies that only the installer (an operator) writes:
#
#   bioaf-app-access-core      bioaf-app: reads, data, and EC2 limited to this installation
#   bioaf-app-access-control   bioaf-app: EKS, instance profiles, OIDC, plus the IAM denials
#   bioaf-app-access-roles     bioaf-app: role creation, per-purpose policy attachment and passing
#   bioaf-app-access-services  bioaf-app: ECR, CodeBuild and logs
#   bioaf-app-created-role-boundary
#                              the permissions boundary on every role the app creates
#   bioaf-role-s3-readwrite / bioaf-role-s3-readonly / bioaf-role-cluster-autoscaler /
#   bioaf-role-image-build / bioaf-role-workload-log-collector
#                              the only customer policies the app may attach to its roles
#
# The app cannot write a role policy itself (no iam:PutRolePolicy): an app-created role can hold
# only AWS's EKS policies and the bioaf-role-* policies above, capped by the boundary, which carries
# the same ownership denials as the app. New roles live under the /bioaf/ path, which only
# CreateRole sets and nothing can change; roles from before (path /) count as the app's only once an
# operator has tagged them during reconciliation, and the app can never add that tag to an IAM
# resource outside /bioaf/.
#
# aws_iam_installation_id ACCOUNT REGION   ownership tag value (backend/app/platform/aws_installation.py)
# aws_iam_policy_arn ACCOUNT NAME          a customer-managed policy ARN
# aws_iam_policy_document NAME ACCOUNT REGION APP_VPC DEFAULT_VPC
#                                          render one of the documents above (compact JSON)
# aws_iam_put_app_policy ACCOUNT REGION APP_VPC DEFAULT_VPC ROLE
#                                          attach the app's managed policies, then remove the app
#                                          role's old inline policies
# aws_iam_ensure_policies ACCOUNT REGION APP_VPC DEFAULT_VPC
#                                          create or update every document (the boundary first)

AWS_IAM_POLICIES="bioaf-app-created-role-boundary bioaf-role-s3-readwrite bioaf-role-s3-readonly bioaf-role-cluster-autoscaler bioaf-role-image-build bioaf-role-workload-log-collector bioaf-app-access-core bioaf-app-access-control bioaf-app-access-roles bioaf-app-access-services"
AWS_IAM_APP_POLICIES="bioaf-app-access-core bioaf-app-access-control bioaf-app-access-roles bioaf-app-access-services"

aws_iam_installation_id() { printf '%s-%s' "$1" "$2"; }
aws_iam_policy_arn() { printf 'arn:aws:iam::%s:policy/%s' "$1" "$2"; }
aws_iam_boundary_name() { printf 'bioaf-app-created-role-boundary'; }
aws_iam_boundary_arn() { aws_iam_policy_arn "$1" "$(aws_iam_boundary_name)"; }
# aws_iam_log_group ACCOUNT REGION KIND: this installation's application or workload log group
# (backend/app/platform/aws_installation.py log_group_name).
aws_iam_log_group() {
    case "$3" in application | workload) ;; *) return 1 ;; esac
    printf '/bioaf/%s/%s' "$(aws_iam_installation_id "$1" "$2")" "$3"
}

aws_iam_policy_document() {
    local name="$1" a="$2" r="$3" vpc="${4:-}" dvpc="${5:-}" legacy="${6:-}" id ec2 owned tagged retag share logdel
    local work_node_roles role
    id="$(aws_iam_installation_id "$a" "$r")"
    # Work Node roles the app may pass to EC2: every role it creates under /bioaf/, plus the exact ARN of each
    # root-path Work Node role an older release created (LEGACY: names from the operator-reviewed reconcile list).
    # AWS does not supply role tags to this check, so ownership is the ARN itself; only well-formed names count.
    work_node_roles="\"arn:aws:iam::${a}:role/bioaf/bioaf-work-node-*\""
    for role in $legacy; do
        case "$role" in
            bioaf-work-node-*) [[ "$role" =~ ^bioaf-work-node-[A-Za-z0-9-]+$ ]] && work_node_roles="${work_node_roles},\"arn:aws:iam::${a}:role/${role}\"" ;;
        esac
    done
    ec2="arn:aws:ec2:${r}:${a}"
    owned="\"StringEquals\":{\"aws:ResourceTag/bioaf:installation\":\"${id}\"}"
    tagged="\"StringEquals\":{\"aws:RequestTag/bioaf:installation\":\"${id}\"}"
    # Denials shared by the app and every role it creates.
    # Ownership and Work Node identity tags (session, owner, launch and the host key fingerprint an operator
    # verifies a node against) are set only at creation: no later change, removal or bulk tag deletion.
    retag='{"Sid":"DenyOwnershipRetag","Effect":"Deny","Action":["ec2:CreateTags","ec2:DeleteTags"],"Resource":"*","Condition":{"Null":{"ec2:CreateAction":"true"},"ForAnyValue:StringEquals":{"aws:TagKeys":["bioaf:installation","bioaf-host-key-sha256","bioaf-session","bioaf-user","bioaf-launch"]}}},{"Sid":"DenyBulkTagDelete","Effect":"Deny","Action":"ec2:DeleteTags","Resource":"*","Condition":{"Null":{"aws:TagKeys":"true"}}}'
    share='{"Sid":"DenySharing","Effect":"Deny","Action":["ec2:ModifyImageAttribute","ec2:ModifySnapshotAttribute"],"Resource":"*"}'
    logdel='{"Sid":"DenyLogHistoryDelete","Effect":"Deny","Action":"logs:DeleteLogGroup","Resource":"*"}'
    case "$name" in
    bioaf-app-created-role-boundary)
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"Read","Effect":"Allow","Action":["ec2:Describe*","ec2:GetInstanceTypesFromInstanceRequirements","elasticloadbalancing:Describe*","autoscaling:Describe*","eks:Describe*","eks:List*","ecr:GetAuthorizationToken","ecr:BatchCheckLayerAvailability","ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:DescribeImages","ecr:DescribeRepositories","ecr:ListImages","ssm:GetParameter","ssm:GetParameters","sts:GetCallerIdentity","kms:DescribeKey"],"Resource":"*"},
{"Sid":"ClusterAndNodes","Effect":"Allow","Action":["ec2:AttachVolume","ec2:DetachVolume","ec2:CreateVolume","ec2:ModifyVolume","ec2:DeleteVolume","ec2:CreateSnapshot","ec2:DeleteSnapshot","ec2:CreateTags","ec2:AuthorizeSecurityGroupIngress","ec2:RevokeSecurityGroupIngress","ec2:CreateSecurityGroup","ec2:DeleteSecurityGroup","ec2:CreateRoute","ec2:DeleteRoute","ec2:ModifyInstanceAttribute","ec2:AssignPrivateIpAddresses","ec2:UnassignPrivateIpAddresses","ec2:AssignIpv6Addresses","ec2:UnassignIpv6Addresses","ec2:AttachNetworkInterface","ec2:DetachNetworkInterface","ec2:CreateNetworkInterface","ec2:DeleteNetworkInterface","ec2:ModifyNetworkInterfaceAttribute","elasticloadbalancing:*","autoscaling:UpdateAutoScalingGroup","autoscaling:SetDesiredCapacity","autoscaling:TerminateInstanceInAutoScalingGroup","iam:CreateServiceLinkedRole"],"Resource":"*"},
{"Sid":"Builder","Effect":"Allow","Action":["ec2:RunInstances","ec2:StopInstances","ec2:TerminateInstances","ec2:CreateImage","ec2:RegisterImage","ec2:DeregisterImage","ec2:CreateKeyPair","ec2:DeleteKeyPair"],"Resource":"*"},
{"Sid":"Keys","Effect":"Allow","Action":["kms:CreateGrant","kms:ListGrants","kms:RevokeGrant","kms:Decrypt","kms:Encrypt","kms:ReEncrypt*","kms:GenerateDataKey*"],"Resource":"*"},
{"Sid":"ImagesPush","Effect":"Allow","Action":["ecr:InitiateLayerUpload","ecr:UploadLayerPart","ecr:CompleteLayerUpload","ecr:PutImage","ecr:CreateRepository"],"Resource":"arn:aws:ecr:${r}:${a}:repository/bioaf-*"},
{"Sid":"Data","Effect":"Allow","Action":"s3:*","Resource":["arn:aws:s3:::bioaf-*","arn:aws:s3:::bioaf-*/*"],"Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"}}},
{"Sid":"BuildLogs","Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":["arn:aws:logs:${r}:${a}:log-group:/aws/codebuild/bioaf-*","arn:aws:logs:${r}:${a}:log-group:/aws/codebuild/bioaf-*:*"]},
{"Sid":"WorkloadLogs","Effect":"Allow","Action":["logs:CreateLogStream","logs:PutLogEvents"],"Resource":["arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/workload","arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/workload:log-stream:*"]},
{"Sid":"DenyUnownedInstances","Effect":"Deny","Action":["ec2:TerminateInstances","ec2:StopInstances"],"Resource":"*","Condition":{"StringNotEquals":{"aws:ResourceTag/bioaf:installation":"${id}"}}},
{"Sid":"DenyUnownedStorage","Effect":"Deny","Action":["ec2:DeleteVolume","ec2:DeleteSnapshot"],"Resource":"*","Condition":{"StringNotEquals":{"aws:ResourceTag/bioaf:installation":"${id}","aws:ResourceTag/ebs.csi.aws.com/cluster":"true"}}},
{"Sid":"DenyUnownedImageRemoval","Effect":"Deny","Action":"ec2:DeregisterImage","Resource":"*","Condition":{"StringNotEquals":{"aws:ResourceTag/bioaf:installation":"${id}"}}},
${retag},${share},${logdel}
]}
JSON
        ;;
    bioaf-role-s3-readwrite)
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"Objects","Effect":"Allow","Action":["s3:GetObject","s3:PutObject","s3:DeleteObject"],"Resource":"arn:aws:s3:::bioaf-*/*","Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"}}},
{"Sid":"WorkNodeObjectVersions","Effect":"Allow","Action":"s3:GetObjectVersion","Resource":"arn:aws:s3:::bioaf-*/*","Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"},"ArnLike":{"aws:PrincipalArn":["arn:aws:iam::${a}:role/bioaf-work-node-??????","arn:aws:iam::${a}:role/bioaf/bioaf-work-node-??????"]}}},
{"Sid":"Buckets","Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation"],"Resource":"arn:aws:s3:::bioaf-*","Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"}}}
]}
JSON
        ;;
    bioaf-role-s3-readonly)
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"Objects","Effect":"Allow","Action":["s3:GetObject","s3:GetObjectVersion"],"Resource":"arn:aws:s3:::bioaf-*/*","Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"}}},
{"Sid":"Buckets","Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation"],"Resource":"arn:aws:s3:::bioaf-*","Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"}}}
]}
JSON
        ;;
    bioaf-role-cluster-autoscaler)
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"Discover","Effect":"Allow","Action":["autoscaling:DescribeAutoScalingGroups","autoscaling:DescribeAutoScalingInstances","autoscaling:DescribeLaunchConfigurations","autoscaling:DescribeScalingActivities","autoscaling:DescribeTags","ec2:DescribeImages","ec2:DescribeInstanceTypes","ec2:DescribeLaunchTemplateVersions","ec2:GetInstanceTypesFromInstanceRequirements"],"Resource":"*"},
{"Sid":"NodeGroups","Effect":"Allow","Action":"eks:DescribeNodegroup","Resource":"arn:aws:eks:${r}:${a}:nodegroup/\${aws:PrincipalTag/bioaf:cluster}/*"},
{"Sid":"Scale","Effect":"Allow","Action":["autoscaling:SetDesiredCapacity","autoscaling:TerminateInstanceInAutoScalingGroup"],"Resource":"*","Condition":{"StringEquals":{"aws:ResourceTag/k8s.io/cluster-autoscaler/enabled":"true","aws:ResourceTag/eks:cluster-name":"\${aws:PrincipalTag/bioaf:cluster}"}}}
]}
JSON
        ;;
    bioaf-role-workload-log-collector)
        # The EKS head-container collector (its own IRSA role): new streams and events in this installation's
        # workload group only. It never creates the group or changes its retention (the installer owns both).
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"WorkloadStreams","Effect":"Allow","Action":["logs:CreateLogStream","logs:PutLogEvents"],"Resource":["arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/workload","arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/workload:log-stream:*"]}
]}
JSON
        ;;
    bioaf-role-image-build)
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"EcrAuth","Effect":"Allow","Action":"ecr:GetAuthorizationToken","Resource":"*"},
{"Sid":"EcrPush","Effect":"Allow","Action":["ecr:BatchCheckLayerAvailability","ecr:InitiateLayerUpload","ecr:UploadLayerPart","ecr:CompleteLayerUpload","ecr:PutImage","ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:DescribeRepositories","ecr:CreateRepository"],"Resource":"arn:aws:ecr:${r}:${a}:repository/bioaf-*"},
{"Sid":"ReadBuildContext","Effect":"Allow","Action":["s3:GetObject","s3:GetObjectVersion"],"Resource":"arn:aws:s3:::bioaf-*/*","Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"}}},
{"Sid":"BuildLogs","Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":["arn:aws:logs:${r}:${a}:log-group:/aws/codebuild/bioaf-image-build","arn:aws:logs:${r}:${a}:log-group:/aws/codebuild/bioaf-image-build:*"]},
{"Sid":"PackerDescribe","Effect":"Allow","Action":["ec2:DescribeImageAttribute","ec2:DescribeImages","ec2:DescribeInstances","ec2:DescribeInstanceStatus","ec2:DescribeRegions","ec2:DescribeSecurityGroups","ec2:DescribeSnapshots","ec2:DescribeSubnets","ec2:DescribeTags","ec2:DescribeVolumes","ec2:DescribeVpcs","ec2:DescribeAvailabilityZones","ec2:DescribeKeyPairs"],"Resource":"*"},
{"Sid":"PackerLaunchOwned","Effect":"Allow","Action":"ec2:RunInstances","Resource":["${ec2}:instance/*","${ec2}:volume/*"],"Condition":{${tagged}}},
{"Sid":"PackerLaunchNetwork","Effect":"Allow","Action":"ec2:RunInstances","Resource":["${ec2}:subnet/*","${ec2}:security-group/*"],"Condition":{"StringEquals":{"ec2:Vpc":"${ec2}:vpc/${dvpc}"}}},
{"Sid":"PackerLaunchSourceImage","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:${r}::image/*","Condition":{"StringEquals":{"ec2:Owner":["099720109477","amazon"]}}},
{"Sid":"PackerLaunchKeyAndInterface","Effect":"Allow","Action":"ec2:RunInstances","Resource":["${ec2}:key-pair/packer_*","${ec2}:network-interface/*"]},
{"Sid":"PackerTemporaryKeyPair","Effect":"Allow","Action":["ec2:CreateKeyPair","ec2:DeleteKeyPair"],"Resource":"${ec2}:key-pair/packer_*"},
{"Sid":"PackerTagKeyPairAtCreate","Effect":"Allow","Action":"ec2:CreateTags","Resource":"${ec2}:key-pair/packer_*","Condition":{"StringEquals":{"ec2:CreateAction":"CreateKeyPair"}}},
{"Sid":"PackerTagAtLaunch","Effect":"Allow","Action":"ec2:CreateTags","Resource":["${ec2}:instance/*","${ec2}:volume/*","${ec2}:network-interface/*"],"Condition":{"StringEquals":{"ec2:CreateAction":"RunInstances"}}},
{"Sid":"PackerOwnedBuilder","Effect":"Allow","Action":["ec2:StopInstances","ec2:TerminateInstances","ec2:CreateImage","ec2:AttachVolume","ec2:DetachVolume","ec2:DeleteVolume"],"Resource":["${ec2}:instance/*","${ec2}:volume/*"],"Condition":{${owned}}},
{"Sid":"PackerNewImage","Effect":"Allow","Action":["ec2:CreateImage","ec2:RegisterImage"],"Resource":["arn:aws:ec2:${r}::image/*","arn:aws:ec2:${r}::snapshot/*"]},
{"Sid":"PackerTagAtCreateImage","Effect":"Allow","Action":"ec2:CreateTags","Resource":["arn:aws:ec2:${r}::image/*","arn:aws:ec2:${r}::snapshot/*"],"Condition":{"StringEquals":{"ec2:CreateAction":["CreateImage","RegisterImage"]}}},
{"Sid":"PackerCleanupOwned","Effect":"Allow","Action":["ec2:DeregisterImage","ec2:DeleteSnapshot"],"Resource":["arn:aws:ec2:${r}::image/*","arn:aws:ec2:${r}::snapshot/*"],"Condition":{${owned}}},
{"Sid":"PackerTagImage","Effect":"Allow","Action":"ec2:CreateTags","Resource":["arn:aws:ec2:${r}::image/*","arn:aws:ec2:${r}::snapshot/*"],"Condition":{"ForAllValues:StringNotEquals":{"aws:TagKeys":["bioaf:installation"]}}},
${retag},${share}
]}
JSON
        ;;
    bioaf-app-access-core)
        # Ec2LaunchViaOwnedTemplate: EKS validates a managed node group's launch template by authorizing
        # RunInstances as the caller, untagged, with ec2:LaunchTemplate set. The template resource itself
        # must carry this installation's tag (Ec2ChangeOwned), so only bioAF's own templates qualify.
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"Read","Effect":"Allow","Action":["ec2:Describe*","ec2:GetInstanceTypesFromInstanceRequirements","ec2:GetManagedPrefixListEntries","eks:Describe*","eks:List*","autoscaling:Describe*","iam:Get*","iam:List*","logs:Describe*","ecr:GetAuthorizationToken","ecr:Describe*","codebuild:BatchGet*","ce:GetCostAndUsage","s3:ListAllMyBuckets","sts:GetCallerIdentity"],"Resource":"*"},
{"Sid":"Data","Effect":"Allow","Action":"s3:*","Resource":["arn:aws:s3:::bioaf-*","arn:aws:s3:::bioaf-*/*"],"Condition":{"StringEquals":{"aws:ResourceAccount":"${a}"}}},
{"Sid":"Ec2CreateOwnedNetwork","Effect":"Allow","Action":["ec2:CreateVpc","ec2:CreateInternetGateway","ec2:CreateLaunchTemplate"],"Resource":["${ec2}:vpc/*","${ec2}:internet-gateway/*","${ec2}:launch-template/*"],"Condition":{${tagged}}},
{"Sid":"Ec2CreateOwnedPeering","Effect":"Allow","Action":"ec2:CreateVpcPeeringConnection","Resource":"${ec2}:vpc-peering-connection/*","Condition":{${tagged}}},
{"Sid":"Ec2CreateOwnedInVpc","Effect":"Allow","Action":["ec2:CreateSubnet","ec2:CreateRouteTable","ec2:CreateSecurityGroup"],"Resource":["${ec2}:subnet/*","${ec2}:route-table/*","${ec2}:security-group/*"],"Condition":{${tagged}}},
{"Sid":"Ec2LaunchOwned","Effect":"Allow","Action":"ec2:RunInstances","Resource":["${ec2}:instance/*","${ec2}:volume/*","${ec2}:network-interface/*"],"Condition":{${tagged}}},
{"Sid":"Ec2ChangeOwned","Effect":"Allow","Action":["ec2:Create*","ec2:Delete*","ec2:Modify*","ec2:Attach*","ec2:Detach*","ec2:Associate*","ec2:Disassociate*","ec2:Replace*","ec2:Authorize*","ec2:Revoke*","ec2:Update*","ec2:AcceptVpcPeeringConnection","ec2:RunInstances","ec2:TerminateInstances","ec2:StopInstances","ec2:StartInstances","ec2:RebootInstances"],"Resource":"${ec2}:*","Condition":{${owned}}},
{"Sid":"Ec2RuleObjects","Effect":"Allow","Action":["ec2:Authorize*","ec2:Revoke*","ec2:ModifySecurityGroupRules"],"Resource":"${ec2}:security-group-rule/*"},
{"Sid":"Ec2WorkNodeImages","Effect":"Allow","Action":"ec2:RunInstances","Resource":"arn:aws:ec2:${r}::image/*","Condition":{"StringEquals":{"ec2:Owner":"${a}"}}},
{"Sid":"Ec2LaunchViaOwnedTemplate","Effect":"Allow","Action":"ec2:RunInstances","Resource":["${ec2}:instance/*","${ec2}:volume/*","${ec2}:network-interface/*","${ec2}:security-group/*","arn:aws:ec2:${r}::image/*"],"Condition":{"ArnLike":{"ec2:LaunchTemplate":"${ec2}:launch-template/*"}}},
{"Sid":"AppNetwork","Effect":"Allow","Action":["ec2:CreateSecurityGroup","ec2:DeleteSecurityGroup","ec2:Authorize*","ec2:Revoke*","ec2:ModifySecurityGroupRules","ec2:UpdateSecurityGroupRuleDescriptions*","ec2:ModifyInstanceAttribute","ec2:CreateRoute","ec2:ReplaceRoute","ec2:DeleteRoute"],"Resource":["${ec2}:security-group/*","${ec2}:route-table/*"],"Condition":{"StringEquals":{"ec2:Vpc":"${ec2}:vpc/${vpc}"}}},
{"Sid":"AppVpc","Effect":"Allow","Action":["ec2:CreateSecurityGroup","ec2:CreateVpcPeeringConnection","ec2:AcceptVpcPeeringConnection"],"Resource":"${ec2}:vpc/${vpc}"},
{"Sid":"ClusterSecurityGroup","Effect":"Allow","Action":["ec2:AuthorizeSecurityGroupIngress","ec2:RevokeSecurityGroupIngress"],"Resource":"${ec2}:security-group/*","Condition":{"StringLike":{"aws:ResourceTag/aws:eks:cluster-name":"bioaf-*"}}},
{"Sid":"Ec2TagAtCreate","Effect":"Allow","Action":"ec2:CreateTags","Resource":"${ec2}:*","Condition":{"StringEquals":{"ec2:CreateAction":["CreateVpc","CreateInternetGateway","CreateVpcPeeringConnection","CreateLaunchTemplate","CreateSubnet","CreateRouteTable","CreateSecurityGroup","RunInstances","AuthorizeSecurityGroupIngress","AuthorizeSecurityGroupEgress"]}}},
${retag},${share}
]}
JSON
        ;;
    bioaf-app-access-control)
        local iam="arn:aws:iam::${a}" boundary bounded
        boundary="$(aws_iam_boundary_arn "$a")"
        bounded="\"StringEquals\":{\"iam:PermissionsBoundary\":\"${boundary}\"}"
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"Eks","Effect":"Allow","Action":"eks:*","Resource":["arn:aws:eks:${r}:${a}:cluster/bioaf-*","arn:aws:eks:${r}:${a}:nodegroup/bioaf-*","arn:aws:eks:${r}:${a}:addon/bioaf-*","arn:aws:eks:${r}:${a}:access-entry/bioaf-*"]},
{"Sid":"NodeGroupTags","Effect":"Allow","Action":["autoscaling:CreateOrUpdateTags","autoscaling:DeleteTags"],"Resource":"*","Condition":{"StringLike":{"aws:ResourceTag/eks:cluster-name":"bioaf-*"}}},
{"Sid":"PassToEc2","Effect":"Allow","Action":"iam:PassRole","Resource":[${work_node_roles}],"Condition":{"StringEquals":{"iam:PassedToService":"ec2.amazonaws.com"}}},
{"Sid":"ProfilesNew","Effect":"Allow","Action":["iam:CreateInstanceProfile","iam:DeleteInstanceProfile","iam:AddRoleToInstanceProfile","iam:RemoveRoleFromInstanceProfile","iam:TagInstanceProfile","iam:UntagInstanceProfile"],"Resource":"${iam}:instance-profile/bioaf/*"},
{"Sid":"ProfilesOwned","Effect":"Allow","Action":["iam:DeleteInstanceProfile","iam:AddRoleToInstanceProfile","iam:RemoveRoleFromInstanceProfile","iam:TagInstanceProfile","iam:UntagInstanceProfile"],"Resource":"${iam}:instance-profile/bioaf-*","Condition":{${owned}}},
{"Sid":"ClusterIdentity","Effect":"Allow","Action":["iam:CreateOpenIDConnectProvider","iam:DeleteOpenIDConnectProvider","iam:TagOpenIDConnectProvider","iam:UntagOpenIDConnectProvider","iam:UpdateOpenIDConnectProviderThumbprint","iam:AddClientIDToOpenIDConnectProvider"],"Resource":"${iam}:oidc-provider/oidc.eks.${r}.amazonaws.com/*"},
{"Sid":"ServiceLinkedRoles","Effect":"Allow","Action":"iam:CreateServiceLinkedRole","Resource":"*","Condition":{"StringEquals":{"iam:AWSServiceName":["eks.amazonaws.com","eks-nodegroup.amazonaws.com","autoscaling.amazonaws.com","elasticloadbalancing.amazonaws.com","spot.amazonaws.com"]}}},
{"Sid":"DenySelfAndPolicies","Effect":"Deny","Action":["iam:Put*","iam:Delete*","iam:Attach*","iam:Detach*","iam:Update*","iam:Tag*","iam:Untag*","iam:Create*","iam:Add*","iam:Remove*","iam:SetDefaultPolicyVersion","iam:PassRole"],"Resource":["${iam}:role/bioaf-app","${iam}:instance-profile/bioaf-app","${iam}:policy/bioaf-*"]},
{"Sid":"DenyProtected","Effect":"Deny","Action":["iam:Put*","iam:Delete*","iam:Attach*","iam:Detach*","iam:Update*","iam:Tag*","iam:Untag*","iam:PassRole","iam:AddRoleToInstanceProfile"],"Resource":"*","Condition":{"StringEquals":{"aws:ResourceTag/bioaf:protected":"true"}}},
{"Sid":"DenyProtectedPass","Effect":"Deny","Action":"iam:PassRole","Resource":"*","Condition":{"StringEquals":{"iam:ResourceTag/bioaf:protected":"true"}}},
{"Sid":"DenyRolePolicyTrustAndBoundaryChanges","Effect":"Deny","Action":["iam:PutRolePolicy","iam:UpdateAssumeRolePolicy","iam:PutRolePermissionsBoundary","iam:DeleteRolePermissionsBoundary"],"Resource":"*"},
{"Sid":"DenyIamOwnershipOutsidePath","Effect":"Deny","Action":["iam:TagRole","iam:UntagRole","iam:TagInstanceProfile","iam:UntagInstanceProfile"],"NotResource":["${iam}:role/bioaf/*","${iam}:instance-profile/bioaf/*"],"Condition":{"ForAnyValue:StringEquals":{"aws:TagKeys":["bioaf:installation","bioaf:protected"]}}},
${logdel}
]}
JSON
        ;;
    bioaf-app-access-roles)
        local iam="arn:aws:iam::${a}" boundary bounded
        boundary="$(aws_iam_boundary_arn "$a")"
        bounded="\"StringEquals\":{\"iam:PermissionsBoundary\":\"${boundary}\"}"
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"RoleCreate","Effect":"Allow","Action":"iam:CreateRole","Resource":"${iam}:role/bioaf/*","Condition":{${bounded}}},
{"Sid":"AttachCluster","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":["${iam}:role/bioaf/bioaf-*-cluster","${iam}:role/bioaf-*-cluster"],"Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"]}}},
{"Sid":"AttachNode","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":["${iam}:role/bioaf/bioaf-*-node","${iam}:role/bioaf-*-node"],"Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy","arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy","arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly","${iam}:policy/bioaf-role-s3-readwrite"]}}},
{"Sid":"AttachEbsCsi","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":["${iam}:role/bioaf/bioaf-*-ebs-csi","${iam}:role/bioaf-*-ebs-csi"],"Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"]}}},
{"Sid":"AttachRunner","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":["${iam}:role/bioaf/bioaf-*-runner-*","${iam}:role/bioaf-*-runner-*"],"Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["${iam}:policy/bioaf-role-s3-readwrite","${iam}:policy/bioaf-role-s3-readonly"]}}},
{"Sid":"AttachWorkNode","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":["${iam}:role/bioaf/bioaf-work-node-*","${iam}:role/bioaf-work-node-*"],"Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["${iam}:policy/bioaf-role-s3-readwrite"]}}},
{"Sid":"AttachAutoscaler","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":["${iam}:role/bioaf/bioaf-*-cluster-autoscaler","${iam}:role/bioaf-*-cluster-autoscaler"],"Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["${iam}:policy/bioaf-role-cluster-autoscaler"]}}},
{"Sid":"AttachLogCollector","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":"${iam}:role/bioaf/bioaf-*-workload-log-collector","Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["${iam}:policy/bioaf-role-workload-log-collector"]}}},
{"Sid":"AttachBuild","Effect":"Allow","Action":"iam:AttachRolePolicy","Resource":["${iam}:role/bioaf/bioaf-codebuild-image-build","${iam}:role/bioaf-codebuild-image-build"],"Condition":{${bounded},"ArnEquals":{"iam:PolicyARN":["${iam}:policy/bioaf-role-image-build"]}}},
{"Sid":"RoleManageNew","Effect":"Allow","Action":["iam:DetachRolePolicy","iam:DeleteRolePolicy","iam:DeleteRole","iam:TagRole","iam:UntagRole","iam:UpdateRoleDescription"],"Resource":"${iam}:role/bioaf/*"},
{"Sid":"RoleManageOwned","Effect":"Allow","Action":["iam:DetachRolePolicy","iam:DeleteRolePolicy","iam:DeleteRole","iam:TagRole","iam:UntagRole","iam:UpdateRoleDescription"],"Resource":"${iam}:role/bioaf-*","Condition":{${owned}}},
{"Sid":"PassToEks","Effect":"Allow","Action":"iam:PassRole","Resource":["${iam}:role/bioaf/bioaf-*-cluster","${iam}:role/bioaf-*-cluster","${iam}:role/bioaf/bioaf-*-node","${iam}:role/bioaf-*-node","${iam}:role/bioaf/bioaf-*-ebs-csi","${iam}:role/bioaf-*-ebs-csi"],"Condition":{"StringEquals":{"iam:ResourceTag/bioaf:installation":"${id}","iam:PassedToService":"eks.amazonaws.com"}}},
{"Sid":"PassToCodeBuild","Effect":"Allow","Action":"iam:PassRole","Resource":["${iam}:role/bioaf/bioaf-codebuild-image-build","${iam}:role/bioaf-codebuild-image-build"],"Condition":{"StringEquals":{"iam:ResourceTag/bioaf:installation":"${id}","iam:PassedToService":"codebuild.amazonaws.com"}}}
]}
JSON
        ;;
    bioaf-app-access-services)
        id="$(aws_iam_installation_id "$a" "$r")"
        cat <<JSON
{"Version":"2012-10-17","Statement":[
{"Sid":"Images","Effect":"Allow","Action":["ecr:CreateRepository","ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:ListImages","ecr:TagResource"],"Resource":"arn:aws:ecr:${r}:${a}:repository/bioaf-*"},
{"Sid":"Builds","Effect":"Allow","Action":["codebuild:CreateProject","codebuild:UpdateProject","codebuild:DeleteProject","codebuild:StartBuild","codebuild:StopBuild"],"Resource":"arn:aws:codebuild:${r}:${a}:project/bioaf-*"},
{"Sid":"BuildLogs","Effect":"Allow","Action":["logs:GetLogEvents","logs:FilterLogEvents"],"Resource":["arn:aws:logs:${r}:${a}:log-group:/aws/codebuild/bioaf-*","arn:aws:logs:${r}:${a}:log-group:/aws/codebuild/bioaf-*:*"]},
{"Sid":"ApplicationLogs","Effect":"Allow","Action":["logs:CreateLogStream","logs:PutLogEvents"],"Resource":["arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/application","arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/application:log-stream:*"]},
{"Sid":"WorkloadLogsRead","Effect":"Allow","Action":"logs:FilterLogEvents","Resource":["arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/workload","arn:aws:logs:${r}:${a}:log-group:/bioaf/${id}/workload:*"]},
{"Sid":"ControlPlaneLogGroup","Effect":"Allow","Action":["logs:CreateLogGroup","logs:PutRetentionPolicy","logs:DeleteRetentionPolicy","logs:TagResource","logs:UntagResource","logs:ListTagsForResource","logs:TagLogGroup","logs:UntagLogGroup","logs:ListTagsLogGroup"],"Resource":["arn:aws:logs:${r}:${a}:log-group:/aws/eks/bioaf-*/cluster","arn:aws:logs:${r}:${a}:log-group:/aws/eks/bioaf-*/cluster:*"]},
{"Sid":"QuotaObservation","Effect":"Allow","Action":"servicequotas:GetServiceQuota","Resource":["arn:aws:servicequotas:${r}:${a}:ec2/L-1216C47A","arn:aws:servicequotas:${r}:${a}:ec2/L-34B43A08","arn:aws:servicequotas:${r}:${a}:ebs/L-7A658B76","arn:aws:servicequotas:${r}:${a}:ebs/L-D18FCD1D"]},
{"Sid":"UsageMetrics","Effect":"Allow","Action":"cloudwatch:GetMetricData","Resource":"*","Condition":{"StringEquals":{"aws:RequestedRegion":"${r}"}}},
${logdel}
]}
JSON
        ;;
    *) return 1 ;;
    esac | tr -d ' \n'
}

# aws_iam_ensure_policy ACCOUNT NAME DOCFILE
#     Create the customer-managed policy, or make DOCFILE its default version (pruning the oldest
#     version when IAM's five-version limit is reached).
aws_iam_ensure_policy() {
    local a="$1" name="$2" doc="$3" arn oldest
    arn="$(aws_iam_policy_arn "$a" "$name")"
    if aws iam get-policy --policy-arn "$arn" >/dev/null 2>&1; then
        oldest="$(aws iam list-policy-versions --policy-arn "$arn" \
            --query 'Versions[?IsDefaultVersion==`false`].VersionId' --output text 2>/dev/null | awk '{ if (NF >= 4) print $NF }')"
        [ -z "$oldest" ] || aws iam delete-policy-version --policy-arn "$arn" --version-id "$oldest" || return 1
        aws iam create-policy-version --policy-arn "$arn" --policy-document "file://${doc}" --set-as-default >/dev/null
    else
        aws iam create-policy --policy-name "$name" --policy-document "file://${doc}" \
            --description "bioAF installer-managed policy (installer/aws_iam.sh)" >/dev/null
    fi
}

# aws_iam_legacy_work_node_roles ACCOUNT REGION [ROLES_FILE]
#     Root-path Work Node roles an older release created for this installation, space-separated: from
#     ROLES_FILE (the reconcile list the operator reviewed) when given, else the root-path bioaf-work-node-*
#     roles already tagged as this installation's (reconcile tags them). The tag only selects roles here, with the
#     operator's credentials; the policy names each role's exact ARN.
aws_iam_legacy_work_node_roles() {
    local a="$1" r="$2" roles="${3:-}" id name names count out=""
    if [ -n "$roles" ]; then
        while IFS= read -r name; do
            case "$name" in bioaf-work-node-*) out="${out:+$out }${name}" ;; esac
        done < "$roles"
        printf '%s' "$out"
        return 0
    fi
    id="$(aws_iam_installation_id "$a" "$r")"
    # A failed lookup fails the caller: a policy rendered from a partial list would drop a legacy role's launch grant.
    names="$(aws iam list-roles --path-prefix / --query "Roles[?Path=='/' && starts_with(RoleName, 'bioaf-work-node-')].RoleName" --output text)" || return 1
    for name in $names; do
        case "$name" in bioaf-work-node-*) ;; *) continue ;; esac
        count="$(aws iam list-role-tags --role-name "$name" \
            --query "Tags[?Key=='bioaf:installation' && Value=='${id}'] | length(@)" --output text)" || return 1
        [ "$count" = 1 ] && out="${out:+$out }${name}"
    done
    printf '%s' "$out"
}

# aws_iam_ensure_policies ACCOUNT REGION APP_VPC DEFAULT_VPC [ROLES_FILE]
#     Create or update every installer-owned policy (the boundary first). ROLES_FILE is reconcile's reviewed list of
#     the installation's older root-path roles (see aws_iam_legacy_work_node_roles).
aws_iam_ensure_policies() {
    local a="$1" r="$2" vpc="$3" dvpc="$4" roles="${5:-}" name doc legacy
    legacy="$(aws_iam_legacy_work_node_roles "$a" "$r" "$roles")" || return 1
    for name in $AWS_IAM_POLICIES; do
        doc="$(mktemp -t bioaf-policy-XXXXXX)"
        aws_iam_policy_document "$name" "$a" "$r" "$vpc" "$dvpc" "$legacy" > "$doc" || { rm -f "$doc"; return 1; }
        aws_iam_ensure_policy "$a" "$name" "$doc" || { rm -f "$doc"; return 1; }
        rm -f "$doc"
    done
}

# aws_iam_put_app_policy ACCOUNT REGION APP_VPC DEFAULT_VPC ROLE
#     After aws_iam_ensure_policies: attach the app's managed policies, then delete the role's old
#     inline policies. Managed policies do not count toward the 10,240-character inline quota, so
#     the starter policy stays in place until the new ones are attached.
aws_iam_put_app_policy() {
    local a="$1" role="$5" name
    for name in $AWS_IAM_APP_POLICIES; do
        aws iam attach-role-policy --role-name "$role" --policy-arn "$(aws_iam_policy_arn "$a" "$name")" || return 1
    done
    for name in bioaf-app-starter bioaf-app; do
        if aws iam get-role-policy --role-name "$role" --policy-name "$name" >/dev/null 2>&1; then
            aws iam delete-role-policy --role-name "$role" --policy-name "$name" || return 1
        fi
    done
}

# aws_iam_owned_roles ROLE
#     The roles the app created before the /bioaf/ path (bioaf-* at path / tagged managed_by=bioaf),
#     one per line, excluding ROLE.
#     Fails, printing nothing usable, if any lookup fails: a partial list would leave roles out of the policies.
aws_iam_owned_roles() {
    local app_role="$1" names name count
    names="$(aws iam list-roles --path-prefix / --query "Roles[?Path=='/' && starts_with(RoleName, 'bioaf-')].RoleName" --output text)" || return 1
    for name in $names; do
        [ "$name" = "$app_role" ] && continue
        [ "$name" = None ] && continue
        count="$(aws iam list-role-tags --role-name "$name" \
            --query "Tags[?Key=='managed_by' && Value=='bioaf'] | length(@)" --output text)" || return 1
        [ "$count" = 1 ] && printf '%s\n' "$name"
    done
    return 0
}

# aws_iam_owned_profiles ROLE
#     Instance profiles at path / that hold one of the owned roles, one per line.
aws_iam_owned_profiles() {
    local roles="$1" name found all=""
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        found="$(aws iam list-instance-profiles-for-role --role-name "$name" \
            --query "InstanceProfiles[?Path=='/'].InstanceProfileName" --output text)" || return 1
        all="${all}${found}"$'\n'
    done < "$roles"
    printf '%s' "$all" | tr '\t' '\n' | sed '/^$/d; /^None$/d' | sort -u
}

# aws_iam_owned_ec2 REGION
#     EC2 resource ARNs bioAF created in REGION (managed_by=bioaf or bioaf-managed=true), one per line,
#     including work-node AMIs and snapshots, so an existing AMI's rebuild cleanup keeps working.
aws_iam_owned_ec2() {
    local r="$1" managed tagged
    managed="$(aws resourcegroupstaggingapi get-resources --region "$r" --resource-type-filters ec2 \
        --tag-filters Key=managed_by,Values=bioaf --query 'ResourceTagMappingList[].ResourceARN' --output text)" || return 1
    tagged="$(aws resourcegroupstaggingapi get-resources --region "$r" --resource-type-filters ec2 \
        --tag-filters Key=bioaf-managed,Values=true --query 'ResourceTagMappingList[].ResourceARN' --output text)" || return 1
    printf '%s\n%s\n' "$managed" "$tagged" | tr '\t' '\n' | sed '/^$/d; /^None$/d' | sort -u
}

# aws_iam_tag_resources REGION ID ARN...
#     Tag up to 20 ARNs with the ownership tag. TagResources reports per-resource failures in
#     FailedResourcesMap with a successful exit, so any entry there is a failure: it is printed and
#     the call fails, and the caller stops before the old app permissions are removed. The one
#     exception is a resource that no longer exists (an error code ending in .NotFound): the tagging
#     index keeps listing short-lived resources (Packer builders, node volumes) after they are
#     deleted, and a deleted resource needs no tag. Those are reported and skipped.
aws_iam_tag_resources() {
    local r="$1" id="$2" failed gone real
    shift 2
    failed="$(aws resourcegroupstaggingapi tag-resources --region "$r" --resource-arn-list "$@" \
        --tags "bioaf:installation=${id}" --query 'FailedResourcesMap' --output json)" || return 1
    case "$(printf '%s' "$failed" | tr -d ' \t\r\n')" in
        "" | "{}" | "null") return 0 ;;
    esac
    # One "ARN<TAB>ErrorCode" line per failed resource (the CLI prints one key or field per line).
    gone="$(printf '%s\n' "$failed" | awk '
        /^    "[^"]+": \{/ { arn = $0; sub(/^    "/, "", arn); sub(/": \{.*/, "", arn) }
        /"ErrorCode": / { code = $0; sub(/.*"ErrorCode": "/, "", code); sub(/".*/, "", code); print arn "\t" code }')"
    real="$(printf '%s\n' "$gone" | awk -F '\t' 'NF && $2 !~ /\.NotFound$/')"
    if [ -z "$real" ] && [ -n "$gone" ]; then
        echo "  These resources no longer exist, so they need no tag:" >&2
        printf '%s\n' "$gone" | awk -F '\t' '{ print "    " $1 " (" $2 ")" }' >&2
        return 0
    fi
    echo "  These resources were not tagged, so nothing else was changed:" >&2
    printf '%s\n' "$failed" | sed 's/^/    /' >&2
    return 1
}

# aws_iam_claim ACCOUNT REGION ROLES_FILE PROFILES_FILE EC2_FILE [INSTANCE_ID]
#     Put the boundary on each listed role and tag it, the listed instance profiles, the EC2 ARNs and
#     the application VM with this installation's ownership tag. Uses the operator's credentials,
#     never the app's: the app cannot add this tag to IAM resources outside /bioaf/.
aws_iam_claim() {
    local a="$1" r="$2" roles="$3" profiles="$4" arns="$5" vm="${6:-}" id boundary name batch
    id="$(aws_iam_installation_id "$a" "$r")"
    boundary="$(aws_iam_boundary_arn "$a")"
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        aws iam put-role-permissions-boundary --role-name "$name" --permissions-boundary "$boundary" || return 1
        aws iam tag-role --role-name "$name" --tags "Key=bioaf:installation,Value=${id}" || return 1
    done < "$roles"
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        aws iam tag-instance-profile --instance-profile-name "$name" --tags "Key=bioaf:installation,Value=${id}" || return 1
    done < "$profiles"
    batch=()
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        batch+=("$name")
        if [ "${#batch[@]}" -eq 20 ]; then
            aws_iam_tag_resources "$r" "$id" "${batch[@]}" || return 1
            batch=()
        fi
    done < "$arns"
    if [ "${#batch[@]}" -gt 0 ]; then
        aws_iam_tag_resources "$r" "$id" "${batch[@]}" || return 1
    fi
    if [ -n "$vm" ]; then
        aws ec2 create-tags --region "$r" --resources "$vm" --tags "Key=bioaf:installation,Value=${id}" || return 1
    fi
}

# Retention, in days, of a log group the installer creates. An existing group keeps whatever an operator set.
AWS_IAM_LOG_RETENTION_DAYS=30

# aws_iam_ensure_log_group ACCOUNT REGION KIND
#     Create this installation's KIND log group (application or workload), or verify an existing one is this
#     installation's. A same-named group with another tag (or none) is never adopted: the call fails and nothing is
#     changed. A group is created with bioaf:retention=pending beside its ownership tag, so setup this installer has
#     not finished is told apart from a setting someone made: while the tag is there (this pass, a lost create
#     reply, an interrupted or failed earlier pass) a group with no retention gets the default one and is read back,
#     a retention already set (an operator, a concurrent pass) is kept, and the tag is then removed and read back.
#     A group without the tag is never given a retention, and a failed create is never taken for this pass's.
aws_iam_ensure_log_group() {
    local a="$1" r="$2" kind="$3" id name arn found state retention
    id="$(aws_iam_installation_id "$a" "$r")"
    name="$(aws_iam_log_group "$a" "$r" "$kind")" || return 1
    arn="arn:aws:logs:${r}:${a}:log-group:${name}"
    found="$(aws logs describe-log-groups --region "$r" --log-group-name-prefix "$name" \
        --query "logGroups[?logGroupName=='${name}'].logGroupName" --output text)" || return 1
    if [ -z "$found" ] || [ "$found" = None ]; then
        # A create that races another one fails with ResourceAlreadyExists, and a lost reply may hide a success:
        # the readback below decides in both cases, by the tags the group actually has.
        aws logs create-log-group --region "$r" --log-group-name "$name" \
            --tags "bioaf:installation=${id},bioaf:retention=pending" \
            || echo "  Could not confirm the log group ${name} was created; checking whether it exists." >&2
    fi
    state="$(_aws_iam_log_group_setup "$r" "$arn" "$name" "$id")" || return 1
    [ "$state" = pending ] || return 0
    retention="$(_aws_iam_log_retention "$r" "$name")" || return 1
    if [ "$retention" = None ]; then
        aws logs put-retention-policy --region "$r" --log-group-name "$name" \
            --retention-in-days "$AWS_IAM_LOG_RETENTION_DAYS" \
            || { echo "  The ${AWS_IAM_LOG_RETENTION_DAYS}-day retention of ${name} could not be set; retry the installer." >&2; return 1; }
        retention="$(_aws_iam_log_retention "$r" "$name")" || return 1
        if [ "$retention" != "$AWS_IAM_LOG_RETENTION_DAYS" ]; then
            echo "  The log group ${name} did not report its ${AWS_IAM_LOG_RETENTION_DAYS}-day retention; retry the installer." >&2
            return 1
        fi
    fi
    aws logs untag-resource --region "$r" --resource-arn "$arn" --tag-keys bioaf:retention \
        || { echo "  The log group ${name} has its retention, but its setup could not be marked complete; retry the installer." >&2; return 1; }
    # The readback is the same ownership and setup check as the first read (review round 4, finding 9): the group must
    # still be this installation's, with its setup complete.
    state="$(_aws_iam_log_group_setup "$r" "$arn" "$name" "$id")" || return 1
    if [ "$state" != complete ]; then
        echo "  The log group ${name} still reports its setup unfinished; retry the installer." >&2
        return 1
    fi
}

# _aws_iam_log_group_setup REGION ARN NAME ID: "pending" or "complete" for a group this installation owns
# (bioaf:installation=ID); fails, saying why, when its tags cannot be read, it is another's or untagged, or its setup
# tag has any other value. The one ownership check for the first read, the readback and a retry.
_aws_iam_log_group_setup() {
    local tags tag state
    if ! tags="$(aws logs list-tags-for-resource --region "$1" --resource-arn "$2" \
        --query '[tags."bioaf:installation", tags."bioaf:retention"]' --output text 2>/dev/null)"; then
        echo "  The log group ${3} could not be created or read, so nothing else was changed." >&2
        return 1
    fi
    tag="$(printf '%s' "$tags" | cut -f1)"
    state="$(printf '%s' "$tags" | cut -f2)"
    if [ "$tag" != "$4" ]; then
        echo "  The log group ${3} exists but is not this installation's (bioaf:installation=${tag:-none}), so it was not used and nothing else was changed." >&2
        return 1
    fi
    case "$state" in
        pending) echo pending ;;
        None) echo complete ;;
        *) echo "  The log group ${3} reports an unknown setup state (bioaf:retention=${state:-empty}), so nothing else was changed." >&2; return 1 ;;
    esac
}

# _aws_iam_log_retention REGION NAME: the group's retention in days, or None when it never expires.
_aws_iam_log_retention() {
    local days
    days="$(aws logs describe-log-groups --region "$1" --log-group-name-prefix "$2" \
        --query "logGroups[?logGroupName=='${2}'].retentionInDays" --output text)" || {
        echo "  The retention of the log group ${2} could not be read; retry the installer." >&2; return 1; }
    case "$days" in
        None | '') echo None ;;
        *[!0-9]*) echo "  The log group ${2} reported an unreadable retention (${days}); retry the installer." >&2; return 1 ;;
        *) echo "$days" ;;
    esac
}

# aws_iam_ensure_log_groups ACCOUNT REGION: both of this installation's log groups.
aws_iam_ensure_log_groups() {
    aws_iam_ensure_log_group "$1" "$2" application && aws_iam_ensure_log_group "$1" "$2" workload
}
