# Karpenter 自动扩缩 —— .metal 节点按需扩缩，空闲 30 分钟整合
#
# 重要：Karpenter 需要一个专用的 EKS Worker Node IAM Role（非控制器 Role）
# 来启动节点。本文件创建该 Role 并与 EC2NodeClass 关联。
#
# 使用方式：
#   设 install_karpenter=true 时，Terraform 通过 helm 安装 controller，
#   并通过 null_resource local-exec 部署 NodePool/EC2NodeClass CRD。

# ---------- Karpenter Controller IRSA ----------

resource "aws_iam_role" "karpenter_controller" {
  name = "${var.cluster_name}-karpenter"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.oidc_issuer}:sub" = "system:serviceaccount:karpenter:karpenter"
          "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "karpenter_controller_inline" {
  name = "karpenter-controller"
  role = aws_iam_role.karpenter_controller.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ec2:CreateLaunchTemplate", "ec2:DeleteLaunchTemplate",
          "ec2:DescribeLaunchTemplates", "ec2:DescribeInstances",
          "ec2:DescribeInstanceTypes", "ec2:DescribeInstanceTypeOfferings",
          "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups",
          "ec2:DescribeImages", "ec2:DescribeAvailabilityZones",
          "ec2:DescribeSpotPriceHistory", "ec2:DescribeLaunchTemplateVersions",
          "ec2:DescribeKeyPairs", "ec2:CreateFleet",
          "ec2:RunInstances", "ec2:TerminateInstances",
          "ec2:CreateTags", "ec2:DeleteTags",
          "ec2:DescribeCapacityReservations", "ec2:DescribeInstanceStatus",
        ]
        Resource = ["*"]
      },
      {
        Effect = "Allow"
        Action = [
          "iam:PassRole",
          "iam:GetInstanceProfile",
          "iam:ListInstanceProfiles",
          "iam:CreateInstanceProfile",
          "iam:DeleteInstanceProfile",
          "iam:AddRoleToInstanceProfile",
          "iam:RemoveRoleFromInstanceProfile",
          "iam:TagInstanceProfile",
        ]
        Resource = ["*"]
      },
      {
        Effect   = "Allow"
        Action   = ["eks:DescribeCluster", "pricing:GetProducts", "ssm:GetParameter"]
        Resource = ["*"]
      }
    ]
  })
}

# ---------- Karpenter Worker Node IAM Role ----------
# 这是 Karpenter 启动 EC2 实例所用的 IAM 角色（不是控制器自身的角色）
# 需要 EKS Worker Node 的标准策略，节点才能 join 集群

resource "aws_iam_role" "karpenter_node" {
  name = "${var.cluster_name}-karpenter-node"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "karpenter_node_worker" {
  role       = aws_iam_role.karpenter_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"
}

resource "aws_iam_role_policy_attachment" "karpenter_node_cni" {
  role       = aws_iam_role.karpenter_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
}

resource "aws_iam_role_policy_attachment" "karpenter_node_ecr" {
  role       = aws_iam_role.karpenter_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

resource "aws_iam_role_policy_attachment" "karpenter_node_ssm" {
  role       = aws_iam_role.karpenter_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

# 不给 Karpenter 节点角色快照桶权限:node-agent 只用其 IRSA(stage2 main.tf aws_iam_role.node_agent)
# 访问快照,实例角色凭据对节点上任何进程/经 NAT 出网的 guest 都可能可达(V2401449830)。

# Karpenter controller 需要 PassRole 到 worker node role
resource "aws_iam_role_policy" "karpenter_controller_node_role" {
  name = "karpenter-grant-node-role"
  role = aws_iam_role.karpenter_controller.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["iam:PassRole"]
      Resource = [aws_iam_role.karpenter_node.arn]
    }]
  })
}

# ---------- EKS Access Entry —— Karpenter 节点 Role 授权 ----------
# Karpenter 启动的新节点使用 karpenter_node role。
# 没有这条 Access Entry，节点虽然有 IAM 权限，但 EKS 控制面不认它，
# kubelet 无法 join 集群（TLS bootstrap 会被拒绝）。
#
# EKS 1.28+ 推荐用 Access Entry API（不需要手改 aws-auth ConfigMap）。
# 等价的手动命令（apply 后若节点仍 NotReady 时调试用）：
#   aws eks create-access-entry \
#     --cluster-name claude-sbx \
#     --principal-arn arn:aws:iam::<acct>:role/claude-sbx-karpenter-node \
#     --type EC2_LINUX
resource "aws_eks_access_entry" "karpenter_node" {
  cluster_name  = var.cluster_name
  principal_arn = aws_iam_role.karpenter_node.arn
  # EC2_LINUX 类型自动附加 AmazonEKSWorkerNodePolicy 所需的系统组
  # (system:bootstrappers, system:nodes)，节点才能通过 TLS bootstrap join 集群
  type = "EC2_LINUX"
}

# ---------- Karpenter Helm（安装 controller）----------

variable "install_karpenter" {
  type    = bool
  default = false
  # Karpenter Helm OCI 在许多环境下需要 docker-credential-desktop，
  # 会导致 apply 报错。默认关闭，通过 README Step 7 手动安装。
  # 已验证可用命令：python3 -c "..." && helm upgrade --install karpenter oci://...
}

variable "karpenter_chart_version" {
  type        = string
  default     = null
  description = "Karpenter Helm chart 的精确版本(形如 1.15.3),install_karpenter=true 时必须显式传入;留空/null/范围写法(如 ~> 1.15)都会在 plan 阶段报错。须与 phase3 kubernetes_version 兼容:k8s 1.35 需 Karpenter >= 1.9,1.36 需 >= 1.13,1.37 需 >= 1.15;旧的 1.3.3 最高只支持 k8s 1.32。本变更面向新部署(k8s 1.37 + Karpenter 1.15.3);已有集群不要用它原地升级 Kubernetes/Karpenter。https://karpenter.sh/docs/upgrading/compatibility/"
  validation {
    condition     = var.karpenter_chart_version == null || can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.karpenter_chart_version))
    error_message = "karpenter_chart_version 必须是精确版本,形如 1.15.3(不接受空串、范围或前缀)。"
  }
}

variable "retain_karpenter_crds" {
  type        = bool
  default     = false
  description = "install_karpenter=false 时仍把 karpenter-crd release 留在 Terraform 里(不卸载它)。CRD 本身带 helm.sh/resource-policy: keep,即使 release 被卸载也不会被删除;这个开关让关闭 install_karpenter 时 CRD release 与控制器的开关解耦,什么都不动。"
}

# Karpenter CRD 单独用 karpenter-crd chart 安装:helm 只在首次安装时创建 chart 内的 CRD。
# 新部署用它管理 CRD,必须先于控制器 release,版本与控制器一致。
# 通过 chart 自带的 additionalAnnotations 值给每个 CRD 加 helm.sh/resource-policy: keep:卸载 release
# (含 install_karpenter 改为 false、terraform destroy)不会删除 CRD,也就不会连带删除集群里的
# NodePool/NodeClaim/EC2NodeClass 对象。(terraform destroy 整个集群时 CRD 随集群一起消失,无需单独清理。)
# 用 chart 的值而不是 post-renderer,不再自己解析 YAML;tests/karpenter-crd-keep.test.sh 会渲染真实 chart 并逐个 CRD 校验。
# 本变更面向新部署;已有安装请勿用它原地接管/升级(升级指南见后续 issue)。
resource "helm_release" "karpenter_crd" {
  count            = var.install_karpenter || var.retain_karpenter_crds ? 1 : 0
  name             = "karpenter-crd"
  repository       = "oci://public.ecr.aws/karpenter"
  chart            = "karpenter-crd"
  version          = var.karpenter_chart_version
  namespace        = "karpenter"
  create_namespace = true

  # karpenter-crd chart 的 additionalAnnotations 会渲染进每个 CRD 的 metadata.annotations
  values = [yamlencode({
    additionalAnnotations = { "helm.sh/resource-policy" = "keep" }
  })]

  lifecycle {
    precondition {
      condition     = var.karpenter_chart_version != null && can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.karpenter_chart_version))
      error_message = "安装 Karpenter(或 retain_karpenter_crds=true)必须显式传入精确的 karpenter_chart_version,形如 1.15.3(不接受空串/范围)。新部署 k8s 1.37 用 1.15.3。"
    }
  }
}

resource "helm_release" "karpenter" {
  count            = var.install_karpenter ? 1 : 0
  name             = "karpenter"
  repository       = "oci://public.ecr.aws/karpenter"
  chart            = "karpenter"
  version          = var.karpenter_chart_version
  namespace        = "karpenter"
  create_namespace = true
  skip_crds        = true # CRD 由 helm_release.karpenter_crd 管理
  depends_on       = [helm_release.karpenter_crd]

  lifecycle {
    precondition {
      condition     = var.karpenter_chart_version != null && can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.karpenter_chart_version))
      error_message = "install_karpenter=true 必须显式传入精确的 karpenter_chart_version,形如 1.15.3(不接受空串/范围)。"
    }
  }

  set {
    name  = "settings.clusterName"
    value = var.cluster_name
  }
  set {
    name  = "settings.clusterEndpoint"
    value = data.aws_eks_cluster.main.endpoint
  }
  set {
    name  = "serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn"
    value = aws_iam_role.karpenter_controller.arn
  }
  set {
    name  = "controller.resources.requests.cpu"
    value = "250m"
  }
  set {
    name  = "controller.resources.requests.memory"
    value = "256Mi"
  }
  set {
    name  = "controller.resources.limits.cpu"
    value = "1"
  }
  set {
    name  = "controller.resources.limits.memory"
    value = "1Gi"
  }
  set {
    name  = "nodeSelector.workload-tier"
    value = "system"
  }
}

# ---------- NodePool / EC2NodeClass ----------
# Karpenter v1 API: amiFamily 已废弃，改用 amiSelectorTerms with alias
# 修复点：
#   - amiFamily → amiSelectorTerms[].alias: al2023@latest
#   - role → 使用 karpenter_node role（EKS worker，非 controller）
#   - standard-arm64 默认使用 public subnet（elb 标签），无 NAT 时节点也能出网；
#     私有部署设 karpenter_private_subnets=true 改用 internal-elb 标签的私有子网
#   - securityGroupSelectorTerms 使用 owned 标签（与 phase3 SG 标签一致）

variable "karpenter_private_subnets" {
  type        = bool
  default     = false
  description = "Karpenter standard-arm64 节点放私有子网(按 kubernetes.io/role/internal-elb 选子网)。以 phase3 写入的集群 tag sandbox.memorion.ai/node-subnets=private 为准自动开启;显式设 true 但集群不是私有节点拓扑(私有子网无 NAT)时 plan 报错。"
}

locals {
  # 只跟随 phase3 的节点拓扑(私有子网是否有 NAT),不跟随 API endpoint 是否私有。
  karpenter_private    = local.private_nodes
  karpenter_subnet_tag = local.karpenter_private ? "kubernetes.io/role/internal-elb" : "kubernetes.io/role/elb"
}

resource "null_resource" "karpenter_nodepools" {
  count = var.install_karpenter ? 1 : 0

  # 私有子网只在私有节点拓扑时进入 triggers,默认部署的 triggers 不变(不触发重建)。
  triggers = merge({
    cluster_name = var.cluster_name
    node_arch    = "arm64"
    node_role    = aws_iam_role.karpenter_node.name
  }, local.karpenter_private ? { subnet_tag = local.karpenter_subnet_tag } : {})

  lifecycle {
    precondition {
      condition     = !var.karpenter_private_subnets || local.private_nodes
      error_message = "karpenter_private_subnets=true,但集群不是 phase3 私有节点拓扑(缺 tag sandbox.memorion.ai/node-subnets=private,私有子网可能没有 NAT 出网)。去掉该变量,或用 phase3 nodes_in_private_subnets=true 部署。"
    }
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      ${local.kubectl_prelude}
      cat <<'NODEPOOL' | kubectl apply -f -
      ---
      # EC2NodeClass for system workloads (non-.metal)
      apiVersion: karpenter.k8s.aws/v1
      kind: EC2NodeClass
      metadata:
        name: standard-arm64
      spec:
        amiSelectorTerms:
          - alias: al2023@latest
        role: ${aws_iam_role.karpenter_node.name}
        subnetSelectorTerms:
          - tags:
              ${local.karpenter_subnet_tag}: "1"
        securityGroupSelectorTerms:
          - tags:
              kubernetes.io/cluster/${var.cluster_name}: owned
        blockDeviceMappings:
          - deviceName: /dev/xvda
            ebs:
              volumeSize: 50Gi
              volumeType: gp3
      ---
      apiVersion: karpenter.sh/v1
      kind: NodePool
      metadata:
        name: standard-arm64
      spec:
        template:
          spec:
            requirements:
              - {key: kubernetes.io/arch, operator: In, values: ["arm64"]}
              - {key: karpenter.sh/capacity-type, operator: In, values: ["on-demand"]}
            nodeClassRef:
              group: karpenter.k8s.aws
              kind: EC2NodeClass
              name: standard-arm64
        disruption:
          consolidationPolicy: WhenEmptyOrUnderutilized
          consolidateAfter: 1m
      ---
      # NOTE: 承载 sandbox 的 Firecracker 节点当前由 phase3 的托管节点组提供
      #       (固定 desired，打 sandbox=true label，node-agent 编排宿主 systemd/jailer Firecracker)。
      #       因此这里【不再】定义 sandbox NodePool。
      #
      #       历史上曾有一个 `kata-metal` NodePool(带 kata-dedicated 污点，供 Kata pod 调度)，
      #       随 Kata 后端移除已删除。
      #
      #       预留位:未来落地 spot 回收自动恢复(见 docs/spot-reclaim-recovery-design.md)时，
      #       可在此新增一个【FC-only】NodePool —— 用于在 spot 节点被回收后，
      #       同 AZ 快速拉起替补沙盒节点承接跨机恢复(无 kata 污点，打 sandbox=true)。
      NODEPOOL
    EOT
  }

  depends_on = [helm_release.karpenter]
}

output "karpenter_role_arn" {
  value = aws_iam_role.karpenter_controller.arn
}

output "karpenter_node_role_name" {
  value       = aws_iam_role.karpenter_node.name
  description = "EC2NodeClass spec.role 的值，Karpenter 用此 Role 启动节点"
}
