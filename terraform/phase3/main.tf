# Phase 3 基础设施 —— EKS 集群 + system 节点组 + Firecracker 沙盒节点组 + 持久状态 EBS
#
# 目标:用 Terraform 管理 EKS 控制平面 + On-Demand Graviton system 节点组
#      + 沙盒数据节点组(打 sandbox=true label/taint)。
#       控制面 / node-agent / LiteLLM 等集群内资源由 stage2-control-plane 部署,不归此处。
#
# 架构:由 node_arch 变量控制 —— arm64(Graviton c6g.metal,默认) 或
#       amd64(Intel x86 R8i/M8i/C8i/I7i,显式开启 nested virtualization)。
#       terraform apply -var="node_arch=amd64"  # 切到 Intel x86
#
# ⚠️ 计费:EKS 控制平面 + 沙盒节点按小时计费。用完务必 destroy。
#
# 用法(新部署;变量值先在 shell 里设好,apply 与 destroy 必须传同一组变量):
#   ROOTFS_S3_URI="s3://<bucket>/rootfs/<arch>/min-rootfs.tar.gz"   # 见 docs/deploy.md Step 1.5
#   MY_CIDR="$(curl -s https://checkip.amazonaws.com)/32"
#   terraform init
#   terraform apply \
#     -var="kubernetes_version=1.37" -var="rootfs_s3_uri=${ROOTFS_S3_URI}" \
#     -var="endpoint_public_access_cidrs=[\"${MY_CIDR}\"]"
#   aws eks update-kubeconfig --name claude-sbx --region us-east-1
#   kubectl get nodes
#   (kubernetes_version 必填、无默认值;新部署用当前 standard support 版本,已有集群不要用本模块原地升级)
#
# 私有部署(无公网 API endpoint、节点无公网 IP、仅 SSM 访问):
#   terraform apply \
#     -var="kubernetes_version=1.37" -var="rootfs_s3_uri=${ROOTFS_S3_URI}" \
#     -var="endpoint_public_access=false" -var="nodes_in_private_subnets=true" \
#     -var="enable_nat_gateway=true" -var="create_ssm_jump_host=true"
#   见 docs/deploy.md「Step 2-P: 私有部署」。
#
# 销毁:传与 apply 相同的变量(其余部署变量如 node_arch、sandbox_instance_type 也要与 apply 一致)
#   terraform destroy \
#     -var="kubernetes_version=1.37" -var="rootfs_s3_uri=${ROOTFS_S3_URI}" \
#     -var="endpoint_public_access_cidrs=[\"${MY_CIDR}\"]"
#   私有部署:把最后一行换成 apply 时的 -var="endpoint_public_access=false" -var="nodes_in_private_subnets=true" \
#     -var="enable_nat_gateway=true" -var="create_ssm_jump_host=true"

terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.0, < 7.0"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = var.default_tags
  }
}

variable "default_tags" {
  type        = map(string)
  default     = {}
  description = "附加到本栈所有支持 tag 的 AWS 资源上的默认标签(provider default_tags),如 {Project=\"x\",Owner=\"y\"}。资源自身同名 tag 优先。"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "cluster_name" {
  type    = string
  default = "claude-sbx"
}

variable "kubernetes_version" {
  type        = string
  default     = null
  description = "EKS 集群与所有托管节点组的 Kubernetes 版本(major.minor,形如 1.37),必须显式传入、没有默认值。本变更面向新部署:用当前 standard support 的版本(撰写时 1.37;查询:aws eks describe-cluster-versions --region us-east-1)。已有集群不要用本模块原地升级 Kubernetes(EKS 只能逐个小版本升级,升级指南见后续 issue)。Karpenter(stage2,可选)须使用与之兼容的版本,见 karpenter_chart_version。"
  validation {
    condition     = var.kubernetes_version != null && can(regex("^[0-9]+\\.[0-9]+$", var.kubernetes_version))
    error_message = "必须显式传入精确的 kubernetes_version(major.minor,形如 1.37,不接受空串/补丁号/范围):本变更面向新部署,用当前 standard support 版本;已有集群不要用它原地升级(只能逐个小版本升级,见后续升级指南 issue)。"
  }
}

variable "node_arch" {
  type        = string
  default     = "amd64"
  description = "节点 CPU 架构:amd64(Intel x86,默认,r8i.8xlarge) 或 arm64(Graviton c6g.metal)。决定 AMI、默认实例、Firecracker/内核下载架构以及是否开启嵌套虚拟化。"
  validation {
    condition     = contains(["arm64", "amd64"], var.node_arch)
    error_message = "node_arch 仅支持 \"arm64\" 或 \"amd64\"。"
  }
}

variable "firecracker_version" {
  type        = string
  default     = "v1.16.1"
  description = "固定的 Firecracker/jailer release。宿主 helper 另会拒绝低于 v1.16.0 的版本：既避开已知的 jailer chroot 安全缺陷，也保证 resume 所需的 vsock_override 可用。"
  validation {
    condition     = can(regex("^v[0-9]+\\.[0-9]+\\.[0-9]+$", var.firecracker_version))
    error_message = "firecracker_version 必须是 vMAJOR.MINOR.PATCH，例如 v1.16.1。"
  }
}

variable "sandbox_instance_type" {
  type        = string
  default     = ""
  description = "Firecracker 沙盒节点实例类型。留空时 arm64=c6g.metal,amd64=r8i.8xlarge；x86 支持启用 nested virtualization 的 R8i/M8i/C8i/I7i。"
  validation {
    condition = (
      var.sandbox_instance_type == "" ||
      (var.node_arch == "arm64" && var.sandbox_instance_type == "c6g.metal") ||
      (
        var.node_arch == "amd64" &&
        can(regex("^(r8i|m8i|c8i|i7i)\\.", var.sandbox_instance_type))
      )
    )
    error_message = "arm64 当前仅支持 c6g.metal；amd64 实例必须属于 R8i/M8i/C8i/I7i 系列。"
  }
}

variable "sandbox_node_count" {
  type        = number
  default     = 1
  description = "沙盒节点常驻台数(min=max=desired)。成本优先默认 1 台；跨机快照/spot 疏散演示需设为 2。"
}

variable "system_instance_type" {
  type        = string
  default     = "m7g.large"
  description = "承载业务控制面、LiteLLM、Ingress 和集群系统 Pod 的 On-Demand Graviton 实例类型。"
  validation {
    condition     = can(regex("^(m|c|r)[0-9]+g[a-z]*\\.", var.system_instance_type))
    error_message = "system_instance_type 必须是 Graviton 实例，例如 m7g.large。"
  }
}

variable "system_node_count" {
  type        = number
  default     = 2
  description = "On-Demand system 节点数。POC/测试默认 2；生产建议 3 并跨 3 AZ。"
  validation {
    condition     = var.system_node_count >= 2
    error_message = "system_node_count 至少为 2，避免业务控制面与系统组件形成单节点故障域。"
  }
}

# M2:沙盒节点组计费类型。默认 ON_DEMAND(非破坏,行为不变)。
# 设 SPOT → 沙盒节点变抢占实例,node-agent 经 IMDS instance-life-cycle 自动上报 pool=spot,
# 控制面据此做受保护/抢占池放置(见 sandbox-api/app.py _placement_pool)。
# 注:要"受保护池 + 抢占池并存"需运行两个沙盒节点组(一 ON_DEMAND 一 SPOT);
# 当前受方案C(单 AZ 持久状态 EBS)约束,双节点组拓扑留作后续设计对齐项。
variable "sandbox_capacity_type" {
  type        = string
  default     = "ON_DEMAND"
  description = "沙盒节点组计费类型:ON_DEMAND(默认)或 SPOT。SPOT 时 node-agent 上报 pool=spot,控制面按池放置。"
  validation {
    condition     = contains(["ON_DEMAND", "SPOT"], var.sandbox_capacity_type)
    error_message = "sandbox_capacity_type 仅支持 \"ON_DEMAND\" 或 \"SPOT\"。"
  }
}

variable "sandbox_az_index" {
  type        = number
  default     = 0
  description = "沙盒节点所在单一可用区索引:0/1/2 分别对应 VPC 的 region-a/b/c。遇到实例容量不足时切换索引。"
  validation {
    condition     = contains([0, 1, 2], var.sandbox_az_index)
    error_message = "sandbox_az_index 仅支持 0、1 或 2。"
  }
}

variable "sandbox_ebs_bandwidth_weighting" {
  type        = string
  default     = "default"
  description = "实验项：支持该能力的 x86 实例使用的带宽权重。default 保持默认配比；ebs-1 在裸 EC2 有效，但 2026-09-02 实测 EKS Managed Node Group 最终实例仍为 default，生产必须检查实例实际值，不能只信 Terraform 配置。"
  validation {
    condition = contains(
      ["default", "ebs-1"],
      var.sandbox_ebs_bandwidth_weighting,
    )
    error_message = "sandbox_ebs_bandwidth_weighting 仅支持 default 或 ebs-1。"
  }
}

variable "recovery_standby_enabled" {
  type        = bool
  default     = false
  description = "是否创建同 AZ EBS 接管用的 On-Demand warm standby 节点组。默认关闭，避免改变现网成本。"
}

variable "recovery_standby_az_indices" {
  type        = set(number)
  default     = [0]
  description = "需要保留 warm standby 的 AZ 索引集合。生产三 AZ 可设 [0,1,2]；必须覆盖所有 Spot 数据节点所在 AZ。"
  validation {
    condition = alltrue([
      for index in var.recovery_standby_az_indices :
      contains([0, 1, 2], index)
    ])
    error_message = "recovery_standby_az_indices 仅支持 0、1、2。"
  }
}

variable "recovery_standby_count_per_az" {
  type        = number
  default     = 1
  description = "每个目标 AZ 常驻的空闲恢复节点数。"
  validation {
    condition     = var.recovery_standby_count_per_az >= 1
    error_message = "recovery_standby_count_per_az 至少为 1。"
  }
}

variable "recovery_max_claimed_hosts_per_az" {
  type        = number
  default     = 4
  description = "每个 standby 节点组允许同时承载的已接管主机数；为恢复后补充新 standby 预留 max_size。"
  validation {
    condition     = var.recovery_max_claimed_hosts_per_az >= 1
    error_message = "recovery_max_claimed_hosts_per_az 至少为 1。"
  }
}

locals {
  # 架构派生:AMI、默认实例、Firecracker/内核架构。
  arch_cfg = {
    arm64 = {
      ami_type         = "AL2023_ARM_64_STANDARD"
      default_instance = "c6g.metal"
      fc_arch          = "aarch64"
      rootfs_key       = "rootfs/rootfs-juicefs.tar.gz"
    }
    amd64 = {
      ami_type         = "AL2023_x86_64_STANDARD"
      default_instance = "r8i.8xlarge"
      fc_arch          = "x86_64"
      rootfs_key       = "rootfs/rootfs-juicefs-x86_64.tar.gz"
    }
  }
  node_arch_cfg         = local.arch_cfg[var.node_arch]
  sandbox_instance_type = var.sandbox_instance_type != "" ? var.sandbox_instance_type : local.node_arch_cfg.default_instance
  sandbox_network_performance_options = (
    var.node_arch == "amd64" &&
    var.sandbox_ebs_bandwidth_weighting != "default"
    ? {
      bandwidth_weighting = var.sandbox_ebs_bandwidth_weighting
    }
    : null
  )
  recovery_standby_az_indices = (
    var.recovery_standby_enabled
    ? var.recovery_standby_az_indices
    : toset([])
  )
}

variable "endpoint_public_access_cidrs" {
  type        = list(string)
  default     = null
  description = "允许访问 EKS 公网 API endpoint 的来源 CIDR。endpoint_public_access=true(默认)时必须显式传入(与原来的必填变量一致;不传会在 plan 阶段报错),收窄到自己的 IP:terraform apply -var='endpoint_public_access_cidrs=[\"'$(curl -s https://checkip.amazonaws.com)'/32\"]'。沿用原有行为接受任何列表,但宽于 /8(含 0.0.0.0/0)或空列表会触发 check.wide_public_allowlist 警告。endpoint_public_access=false 时忽略。"
}

# ---------- 私有部署(Private deployment)开关 ----------
# 默认值保持原有行为:公网 EKS endpoint(按 CIDR 收窄)+ 节点在公有子网带公网 IP + 无 NAT。
# 私有部署:endpoint_public_access=false + nodes_in_private_subnets=true + enable_nat_gateway=true
# (+ create_ssm_jump_host=true,可选 enable_vpc_endpoints=true)。见 docs/deploy.md「Step 2-P」。
# 私有部署的出网必须经 NAT Gateway(带 1 个出网 EIP,只出不进);不支持纯 VPC endpoints 的无 NAT 模式。
variable "endpoint_public_access" {
  type        = bool
  default     = true
  description = "是否开启 EKS 公网 API endpoint。false 时 API 只能在 VPC 内访问(经 SSM 跳板端口转发或 VPC 内主机运行 kubectl/stage2)。"
}

variable "endpoint_private_access" {
  type        = bool
  default     = true
  description = "是否开启 EKS 私网 API endpoint(VPC 内解析到私网 ENI)。endpoint_public_access=false、nodes_in_private_subnets=true 或 create_ssm_jump_host=true 时必须为 true。"
}

variable "nodes_in_private_subnets" {
  type        = bool
  default     = false
  description = "true 时 system / sandbox / recovery standby 节点组全部放私有子网(无公网 IP),VPC 不再给公有子网自动分配公网 IP,并自动给节点角色挂 AmazonSSMManagedInstanceCore。要求 enable_nat_gateway=true(出网经 NAT 的 EIP,只出不进;节点 bootstrap 要从 GitHub 下载 Firecracker、dnf 装包)与 endpoint_private_access=true。现有集群从 false 改为 true 会替换全部节点组。"
}

variable "enable_nat_gateway" {
  type        = bool
  default     = false
  description = "为私有子网创建单个 NAT Gateway(占用 1 个出网 EIP,无入站暴露;按小时 + 流量计费)。nodes_in_private_subnets=true 时必须开启。"
}

variable "enable_vpc_endpoints" {
  type        = bool
  default     = false
  description = "在 NAT 之外,为私有子网创建 S3/DynamoDB gateway endpoint 和 vpc_interface_endpoint_services 列出的 interface endpoint(私有 DNS,只允许 VPC CIDR 访问 443)。AWS API 流量(ECR 拉镜像、S3 快照、SSM、STS…)不出 VPC,减少 NAT 流量费;不能替代 NAT。每个 interface endpoint 每 AZ 按小时计费。"
}

variable "vpc_interface_endpoint_services" {
  type = list(string)
  default = [
    "ecr.api", "ecr.dkr", "sts", "eks", "eks-auth",
    "ssm", "ssmmessages", "ec2", "logs", "autoscaling",
  ]
  description = "enable_vpc_endpoints=true 时创建的 interface endpoint 服务短名(com.amazonaws.<region>.<name>)。只建在该服务实际提供的 AZ 中。ec2messages 默认不建(新版 SSM agent 用 ssmmessages;2024 年后开放的 Region 不提供),旧 agent 需要时自行加入。"
}

variable "vpc_interface_endpoint_az_indices" {
  type        = set(number)
  default     = [0, 1, 2]
  description = "interface endpoint 放在哪些 AZ 的私有子网(0/1/2)。测试环境可只放 [sandbox_az_index] 以省钱(其他 AZ 跨 AZ 访问)。"
  validation {
    condition = length(var.vpc_interface_endpoint_az_indices) > 0 && alltrue([
      for index in var.vpc_interface_endpoint_az_indices : contains([0, 1, 2], index)
    ])
    error_message = "vpc_interface_endpoint_az_indices 至少 1 个,且仅支持 0、1、2。"
  }
}

variable "node_ssm_access" {
  type        = bool
  default     = false
  description = "给所有节点组角色挂 AmazonSSMManagedInstanceCore(SSM Session Manager / RunCommand)。nodes_in_private_subnets=true 时自动开启。"
}

variable "create_ssm_jump_host" {
  type        = bool
  default     = false
  description = "在私有子网创建一台无公网 IP、无入站规则的 SSM 跳板(仅挂 AmazonSSMManagedInstanceCore),并允许它访问 EKS 私网 endpoint 443。用于 SSM 端口转发 kubectl/terraform 到私有 API endpoint。要求 nodes_in_private_subnets=true 与 endpoint_private_access=true。"
}

# 组合校验。放在 data source 的 precondition 里而不是跨变量 validation(后者需要 Terraform 1.9+),
# 并由 module.eks 的输入引用它:terraform apply -target=module.eks 也会先读这个 data source,
# 校验不会被 -target 绕过。data source 在 plan 时读取,不产生资源变更。
data "aws_partition" "deploy_guard" {
  lifecycle {
    precondition {
      condition     = var.endpoint_public_access || var.endpoint_private_access
      error_message = "endpoint_public_access 与 endpoint_private_access 不能同时为 false。"
    }
    precondition {
      condition     = !var.endpoint_public_access || var.endpoint_public_access_cidrs != null
      error_message = "endpoint_public_access=true 时必须显式传入 endpoint_public_access_cidrs(原来就是必填变量);若不需要公网 API,设 endpoint_public_access=false。"
    }
    precondition {
      condition     = !var.nodes_in_private_subnets || var.enable_nat_gateway
      error_message = "nodes_in_private_subnets=true 需要 enable_nat_gateway=true:私有部署经 NAT Gateway(1 个出网 EIP,无入站暴露)出网,节点 bootstrap 要从 GitHub 下载 Firecracker、从 dnf/juicefs.com 装包;不支持只用 VPC endpoints。"
    }
    precondition {
      condition     = !(var.nodes_in_private_subnets || var.create_ssm_jump_host) || var.endpoint_private_access
      error_message = "nodes_in_private_subnets=true 或 create_ssm_jump_host=true 需要 endpoint_private_access=true,否则节点/跳板的 API 流量经 NAT EIP 走公网 endpoint,被 endpoint_public_access_cidrs 拦截。"
    }
    precondition {
      condition     = !var.create_ssm_jump_host || var.nodes_in_private_subnets
      error_message = "create_ssm_jump_host=true 需要 nodes_in_private_subnets=true(并因此 enable_nat_gateway=true),否则跳板所在私有子网没有出网路径,SSM agent 无法注册。"
    }
  }
}

# 公网 API allowlist 过宽只警告、不拒绝(兼容原有行为):check 块失败只产生 warning,不阻断 plan/apply。
locals {
  # null(未传)按空列表处理,避免 check 里对 null 求 length;未传由 deploy_guard 拒绝
  public_allowlist = var.endpoint_public_access_cidrs == null ? [] : var.endpoint_public_access_cidrs
}

check "wide_public_allowlist" {
  assert {
    condition = (
      !var.endpoint_public_access ||
      var.endpoint_public_access_cidrs == null ||
      (
        length(local.public_allowlist) > 0 &&
        alltrue([
          for c in local.public_allowlist :
          try(tonumber(split("/", c)[1]) >= 8, false)
        ])
      )
    )
    error_message = "endpoint_public_access_cidrs 为空或含宽于 /8 的网段(如 0.0.0.0/0):EKS 公网 API endpoint 将对大范围/全网开放(仍受 IAM 鉴权)。建议收窄到自己的出口 IP(/32),或设 endpoint_public_access=false 使用私有部署。"
  }
}

variable "ssm_jump_host_instance_type" {
  type        = string
  default     = "t4g.nano"
  description = "SSM 跳板实例类型(Graviton,AL2023 arm64)。"
}

# B2(FirecrackerDriver): 节点 userData 从此 S3 URI 拉取最小可启动 rootfs.tar.gz
variable "rootfs_s3_uri" {
  type        = string
  description = "S3 URI of the minimal bootable rootfs tarball matching node_arch (B2 FC mode)"
  default     = ""
}

# 自定义镜像:额外的命名 rootfs 模板(逗号分隔 name 列表)。节点从 rootfs_s3_uri 同目录拉
# rootfs-{name}.tar.gz 造 /opt/sbx/rootfs-{name}.ext4。用 build-rootfs-image.sh <name> 构建上传。
# 默认含 web(自带 demo 站点)。min 无需列出(即默认 rootfs)。
variable "rootfs_images" {
  type        = string
  default     = "web"
  description = "逗号分隔的命名 rootfs 模板列表(除 min 外),节点会各拉一份造 ext4 模板。"
}

# ---------- 方案C:持久状态 EBS(挂 /var/lib/sbx,存快照+rootfs,spot 幸存) ----------
variable "state_ebs_size_gb" {
  type        = number
  default     = 400
  description = "每节点持久状态 EBS 容量(GB)。resume 时每 sandbox 峰值需 base(2G)+merged(2G)≈4G,50 个约 200G,再加 diff/rootfs/余量 → 400G。"
  validation {
    condition = (
      var.state_ebs_size_gb >= 1 &&
      var.state_ebs_size_gb <= 65536
    )
    error_message = "state_ebs_size_gb 必须在 gp3 支持的 1..65536 GiB。"
  }
}
variable "state_ebs_iops" {
  type        = number
  default     = 40000
  description = "状态 EBS 的 IOPS。gp3 支持 3000..80000；吞吐需满足 IOPS:MiB/s 至少 4:1。真机实测 4000 IOPS 时 Spot checkpoint 先撞卷 IOPS 上限(平均 I/O 约 227KiB);r8i.8xlarge 实例上限 40000,再高无收益。"
  validation {
    condition = (
      var.state_ebs_iops >= 3000 &&
      var.state_ebs_iops <= 80000
    )
    error_message = "state_ebs_iops 必须在 gp3 支持的 3000..80000。"
  }
}
variable "state_ebs_throughput" {
  type        = number
  default     = 2000
  description = "状态 EBS 吞吐(MiB/s)。当前 gp3 支持 125..2000；2000 MiB/s 至少需要 8000 IOPS。r8i.8xlarge 实例级 EBS 上限 1250MB/s 才是实际天花板。"
  validation {
    condition = (
      var.state_ebs_throughput >= 125 &&
      var.state_ebs_throughput <= 2000 &&
      var.state_ebs_throughput <= var.state_ebs_iops / 4
    )
    error_message = "state_ebs_throughput 必须在 125..2000 MiB/s，且不能超过 state_ebs_iops / 4。"
  }
}

# ---------- VPC(EKS 专用,3 AZ) ----------
variable "sandbox_zram_size_gib" {
  type        = number
  default     = 64
  description = "沙盒节点 zram(zstd)压缩 swap 容量(GiB,按换入原始数据计),0 关闭。内存超分越过 sbx.slice 上限时冷页换入 zram 而不是 OOM 杀 VM;真机实测 19GiB 换出只占 0.81GB 物理内存,0 次 OOM,交互 p99 4ms→40ms。kubelet 相应设 failSwapOn=false(swapBehavior=NoSwap,Pod 不使用 swap)。"
  validation {
    condition     = var.sandbox_zram_size_gib >= 0 && var.sandbox_zram_size_gib <= 512
    error_message = "sandbox_zram_size_gib 必须在 0..512。"
  }
}

locals {
  # zram 做成 systemd unit,重启后依然生效(user-data 只在首次启动执行)
  sandbox_zram_script = <<-EOT
    cat >/etc/systemd/system/sbx-zram.service <<'UNIT'
    [Unit]
    Description=Sandbox zram swap (zstd)
    Before=kubelet.service
    [Service]
    Type=oneshot
    RemainAfterExit=yes
    ExecStart=/bin/bash -c 'modprobe zram num_devices=1 && echo zstd > /sys/block/zram0/comp_algorithm && echo ${var.sandbox_zram_size_gib}G > /sys/block/zram0/disksize && mkswap /dev/zram0 && swapon -p 100 /dev/zram0 && sysctl -w vm.swappiness=100'
    ExecStop=/bin/bash -c 'swapoff /dev/zram0 || true'
    [Install]
    WantedBy=multi-user.target
    UNIT
    systemctl daemon-reload && systemctl enable --now sbx-zram.service || echo "[pre-bootstrap] zram setup failed (non-fatal)"
  EOT
  sandbox_zram_setup  = var.sandbox_zram_size_gib > 0 ? local.sandbox_zram_script : ""
  # nodeadm NodeConfig:允许宿主有 swap(zram),Pod 本身不使用 swap
  sandbox_kubelet_swap_nodeconfig = <<-EOT
      ---
      apiVersion: node.eks.aws/v1alpha1
      kind: NodeConfig
      spec:
        kubelet:
          config:
            failSwapOn: false
            memorySwap:
              swapBehavior: NoSwap
  EOT
  sandbox_kubelet_swap_part = var.sandbox_zram_size_gib > 0 ? [{
    content_type = "application/node.eks.aws"
    content      = local.sandbox_kubelet_swap_nodeconfig
  }] : []
}

locals {
  # 节点组子网:默认公有子网(原行为);私有部署放私有子网。
  node_subnet_ids = (
    var.nodes_in_private_subnets
    ? module.vpc.private_subnets
    : module.vpc.public_subnets
  )
  # 私有部署时节点角色自动获得 SSM,保证无公网 IP 时仍可 Session Manager 排障。
  node_ssm_enabled = var.node_ssm_access || var.nodes_in_private_subnets
  node_ssm_policy = local.node_ssm_enabled ? {
    ssm_core = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  } : {}
  vpc_cidr = "10.0.0.0/16"
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 6.0"

  name = "${var.cluster_name}-vpc"
  cidr = local.vpc_cidr

  azs             = local.vpc_azs
  private_subnets = ["10.0.1.0/24", "10.0.2.0/24", "10.0.3.0/24"]
  public_subnets  = ["10.0.101.0/24", "10.0.102.0/24", "10.0.103.0/24"]

  # 默认(POC):禁用 NAT(此共享账号 EIP 配额已被占满,AllocateAddress 会失败)。
  # 节点组放公有子网 + 自动分配公网 IP,直接出网,无需 NAT。
  # 私有部署(nodes_in_private_subnets=true):单 NAT 出网,公有子网不再自动分配公网 IP。
  enable_nat_gateway      = var.enable_nat_gateway
  single_nat_gateway      = var.enable_nat_gateway
  enable_dns_hostnames    = true
  map_public_ip_on_launch = !var.nodes_in_private_subnets

  # EKS + NLB(ingress)所需子网标签。私有部署去掉 role/elb,减少控制器自动选中公有子网的机会;
  # 这只是辅助,不是暴露控制:NAT 拓扑里仍有走 IGW 的公有子网。真正的 LB 暴露控制在 stage2
  # 私有模式的 admission policy(见 stage2 internal_lb_only_policy)。
  public_subnet_tags = merge(
    var.nodes_in_private_subnets ? {} : { "kubernetes.io/role/elb" = "1" },
    { "kubernetes.io/cluster/${var.cluster_name}" = "shared" },
  )
  private_subnet_tags = {
    "kubernetes.io/role/internal-elb"           = "1"
    "kubernetes.io/cluster/${var.cluster_name}" = "shared"
  }
}

# ---------- EKS 集群 + Firecracker 沙盒节点组 ----------
module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 21.0"

  name               = var.cluster_name
  kubernetes_version = var.kubernetes_version

  # EKS module v21 disables legacy self-managed add-on bootstrap. Declare the
  # managed add-ons explicitly so a new node has CNI before it joins.
  addons = {
    coredns    = {}
    kube-proxy = {}
    vpc-cni = {
      before_compute = true
      # 沙盒节点组钉在单 AZ 的一个 /24 子网(EBS 只能同 AZ 接管)。默认
      # WARM_ENI_TARGET=1 让每台 r8i/m8i 节点各预占一整块 ENI(实测 50 个 IP),
      # 7 台节点就把子网耗尽,节点组滚动报 InsufficientFreeAddressesInSubnet。
      # 沙盒节点上几乎都是 hostNetwork Pod,只需保留少量 IP。
      configuration_values = jsonencode({
        env = {
          WARM_IP_TARGET    = "2"
          MINIMUM_IP_TARGET = "4"
        }
      })
    }
  }

  # 默认公网 endpoint(按 CIDR 收窄)+ 私网 endpoint;私有部署设 endpoint_public_access=false。
  # 引用 deploy_guard 让组合校验先于 EKS 执行(含 -target=module.eks);值恒等于 var.endpoint_public_access。
  endpoint_public_access  = data.aws_partition.deploy_guard.partition != "" && var.endpoint_public_access
  endpoint_private_access = var.endpoint_private_access
  # 收窄到指定 CIDR;留空时模块默认 0.0.0.0/0(对全网开放)——不传(null)由 data.aws_partition.deploy_guard 拒绝;过宽网段由 check.wide_public_allowlist 警告。
  # 公网 endpoint 关闭时不传(AWS 忽略该字段)。
  endpoint_public_access_cidrs             = var.endpoint_public_access ? var.endpoint_public_access_cidrs : null
  enable_cluster_creator_admin_permissions = true

  # 把 phase3 的节点拓扑写进集群 tag,供 stage2 读取(Karpenter 子网选择、私有模式判断)。
  # 仅私有节点时添加,默认部署不新增 tag。
  cluster_tags = var.nodes_in_private_subnets ? { "sandbox.memorion.ai/node-subnets" = "private" } : {}

  vpc_id = module.vpc.vpc_id
  # 控制平面 ENI 放私有子网;节点组单独指定公有子网(见 node group subnet_ids)
  subnet_ids = module.vpc.private_subnets

  # system 与 sandbox 数据面分组:
  # - system_arm64:固定 On-Demand Graviton，承载业务控制面和集群系统 Pod。
  # - sandbox_*:只承载 node-agent + Firecracker microVM，带 NoSchedule 污点。
  eks_managed_node_groups = merge({
    system_arm64 = {
      kubernetes_version = var.kubernetes_version
      ami_type           = "AL2023_ARM_64_STANDARD"
      instance_types     = [var.system_instance_type]
      capacity_type      = "ON_DEMAND"

      min_size     = var.system_node_count
      max_size     = var.system_node_count
      desired_size = var.system_node_count

      # 默认 POC VPC 没有 NAT，system 节点放三个公有子网；nodes_in_private_subnets=true 时放私有子网。
      subnet_ids = local.node_subnet_ids

      iam_role_additional_policies = local.node_ssm_policy

      labels = {
        role            = "system"
        "workload-tier" = "system"
      }

      block_device_mappings = {
        xvda = {
          device_name = "/dev/xvda"
          ebs = {
            volume_size = 50
            volume_type = "gp3"
          }
        }
      }
    }

    "sandbox_${var.node_arch}" = {
      kubernetes_version = var.kubernetes_version
      ami_type           = local.node_arch_cfg.ami_type
      instance_types     = [local.sandbox_instance_type]
      # M2:默认 ON_DEMAND(非破坏);设 var.sandbox_capacity_type=SPOT 让沙盒池变抢占实例。
      capacity_type = var.sandbox_capacity_type

      # Intel R8i/M8i/C8i/I7i 虚拟实例必须显式打开 Nitro nested
      # virtualization 才会暴露 /dev/kvm。
      # c6g.metal 直接使用宿主 KVM，不设置该选项。
      cpu_options = var.node_arch == "amd64" ? {
        nested_virtualization = "enabled"
      } : {}

      network_performance_options = local.sandbox_network_performance_options

      # Firecracker 跨机快照演示需两台常驻(min=2);x86/arm64 由 node_arch 参数化。
      # 成本优先的单机 demo:降到 1 台(单机可测 create/exec/suspend/resume/destroy 全流程,
      # 仅跨机快照/spot 疏散演示需要 2 台)。由 sandbox_node_count 变量控制,默认 1。
      min_size     = var.sandbox_node_count
      max_size     = var.sandbox_node_count
      desired_size = var.sandbox_node_count

      # 方案C:两台节点必须【同一 AZ】—— EBS 状态卷不能跨 AZ attach。
      # 钉死到 sandbox_az_index 指定的单个 AZ,否则 EKS 会把两台分散到不同 AZ,
      # 导致 spot 疏散后状态卷无法 attach 到另一 AZ 的新节点。默认 0=region-a;
      # 若所选 i7i 规格暂时无容量,可切到 1=region-b 或 2=region-c。
      subnet_ids = [local.node_subnet_ids[var.sandbox_az_index]]

      # B2: 节点 userData 需从 S3 拉 rootfs.tar.gz —— 只授予 rootfs_s3_uri 所在目录的只读权限,
      # 不再挂 AmazonS3ReadOnlyAccess(全账号桶可读)。快照读写走 node-agent 的 IRSA。
      iam_role_additional_policies = merge(
        var.rootfs_s3_uri != "" ? {
          rootfs_read = aws_iam_policy.sandbox_node_rootfs_read[0].arn
        } : {},
        local.node_ssm_policy,
      )

      # IMDSv2 强制 + hop limit 1:经 tap NAT 转发的 guest 流量多一跳,拿不到 token 响应
      # (宿主 iptables 另行丢弃 guest→169.254.169.254,双保险)。node-agent 为 hostNetwork 不受影响。
      metadata_options = {
        http_endpoint               = "enabled"
        http_tokens                 = "required"
        http_put_response_hop_limit = 1
      }

      block_device_mappings = {
        xvda = {
          device_name = "/dev/xvda"
          ebs = {
            volume_size = 200
            volume_type = "gp3"
          }
        }
        # 方案C:独立状态 EBS 挂 /var/lib/sbx,存快照与 rootfs。
        # 默认随普通终止删除，避免 bootstrap/健康检查失败留下孤儿卷；收到
        # Spot 回收信号后 node-agent 会在 checkpoint 前原子改成 false。
        sbxdata = {
          device_name = "/dev/sdf"
          ebs = {
            volume_size           = var.state_ebs_size_gb
            volume_type           = "gp3"
            iops                  = var.state_ebs_iops
            throughput            = var.state_ebs_throughput
            delete_on_termination = true
          }
        }
      }

      # AL2023(nodeadm)下用 cloudinit_pre_nodeadm 注入 shell 脚本 MIME 分段,
      # 在 nodeadm 引导前执行(pre_bootstrap_user_data 是 AL2 时代机制,AL2023 会静默忽略)。
      # Firecracker + Redis + JuiceFS + rootfs 预装,不重启 containerd → 不触发节点替换循环。
      cloudinit_pre_nodeadm = concat([{
        content_type = "text/x-shellscript; charset=\"us-ascii\""
        content      = <<-EOT
        #!/bin/bash
        # pre_bootstrap: kubelet 시작 전 실행
        # ⚠️ 긴 작업 금지 (docker/dnf 설치 금지 → kubelet heartbeat 중단 → 노드 교체 사이클)
        # 최소한만 — Firecracker 바이너리 + 커널 + 디렉토리만 설치
        exec >> /var/log/userdata-pre.log 2>&1
        echo "[pre-bootstrap] START $(date)"

        mkdir -p /opt/sbx /var/lib/sbx

        # 方案C:挂载【持久状态 EBS】到 /var/lib/sbx —— sandbox 快照(base+diff)+ rootfs 都落这块盘。
        # 正常情况下随实例删除；Spot checkpoint 开始时 node-agent 会先把
        # 当前 attachment 改成 delete_on_termination=false。
        # 识别:只选择 Amazon EBS,避免 i7i 上把本地 NVMe instance store 误当状态盘格式化。
        # EBS NVMe 盘的 MODEL 为 "Amazon Elastic Block Store"。首次为空盘 → mkfs;
        # 已有文件系统(从旧节点迁移来的幸存卷)→ 直接挂,不格式化(否则抹掉数据!)。
        SBX_DISK=""
        for dev in /dev/nvme*n1 /dev/sd[b-z] /dev/xvd[b-z]; do
          [ -b "$dev" ] || continue
          model=$(lsblk -ndo MODEL "$dev" 2>/dev/null | xargs)
          case "$model" in
            *"Elastic Block Store"*) ;;
            *) continue ;;
          esac
          # 跳过根盘及其分区(有挂载点的)
          if lsblk -no MOUNTPOINT "$dev" 2>/dev/null | grep -q .; then continue; fi
          # 跳过有分区表的(根盘通常有 p1/p128)
          parts=$(lsblk -no NAME "$dev" 2>/dev/null | wc -l)
          [ "$parts" -gt 1 ] && continue
          SBX_DISK="$dev"; break
        done
        if [ -n "$SBX_DISK" ]; then
          # 已有 xfs 文件系统?幸存卷迁移场景 → 直接挂,保数据。空盘 → mkfs。
          if blkid "$SBX_DISK" 2>/dev/null | grep -q 'TYPE="xfs"'; then
            echo "[pre-bootstrap] state EBS $SBX_DISK has xfs, mounting (preserve data)"
          else
            echo "[pre-bootstrap] state EBS $SBX_DISK blank, mkfs.xfs"
            mkfs.xfs -f -m reflink=1 "$SBX_DISK" 2>/dev/null
          fi
          # cloud-init shell parts may run in a transient mount namespace on AL2023.
          # Ask PID 1 to own the mount so it persists after this script exits.
          SBX_UUID=$(blkid -s UUID -o value "$SBX_DISK")
          cat >/etc/systemd/system/var-lib-sbx.mount <<UNIT
        [Unit]
        Description=Sandbox persistent state EBS
        Before=kubelet.service

        [Mount]
        What=UUID=$${SBX_UUID}
        Where=/var/lib/sbx
        Type=xfs
        Options=noatime

        [Install]
        WantedBy=multi-user.target
        UNIT
          systemctl daemon-reload
          systemctl enable --now var-lib-sbx.mount 2>/dev/null && \
            echo "[pre-bootstrap] state EBS $SBX_DISK -> /var/lib/sbx OK (systemd)" || \
            echo "[pre-bootstrap] state EBS systemd mount failed (non-fatal)"
        else
          echo "[pre-bootstrap] no state EBS found, /var/lib/sbx on root disk"
        fi

        # Firecracker (바이너리만, 빠름) —— 架构由 Terraform node_arch 注入
        ARCH=${local.node_arch_cfg.fc_arch}
        VER="${var.firecracker_version}"
        curl -sfL "https://github.com/firecracker-microvm/firecracker/releases/download/$${VER}/firecracker-$${VER}-$${ARCH}.tgz" \
          -o /tmp/fc.tgz 2>/dev/null && \
        tar -xzf /tmp/fc.tgz -C /tmp 2>/dev/null && \
        mv "/tmp/release-$${VER}-$${ARCH}/firecracker-$${VER}-$${ARCH}" /usr/local/bin/firecracker 2>/dev/null && \
        mv "/tmp/release-$${VER}-$${ARCH}/jailer-$${VER}-$${ARCH}" /usr/local/bin/firecracker-jailer 2>/dev/null && \
        chmod +x /usr/local/bin/firecracker && \
        chmod +x /usr/local/bin/firecracker-jailer && \
        echo "[pre-bootstrap] Firecracker+jailer OK" || echo "[pre-bootstrap] Firecracker install failed (non-fatal)"

        # 宿主 helper 从 S3 拉取并按 sha256 校验(内嵌会让 user-data 逼近 16KB 上限)
        for H in sbx-vmm-runtime sbx-state-volume; do
          aws s3 cp "${local.host_helper_s3_prefix}/$H" "/usr/local/sbin/$H.new" --region ${var.region} --only-show-errors
        done
        printf '%s  %s\n' ${local.host_helper_sha256["sbx-vmm-runtime"]} /usr/local/sbin/sbx-vmm-runtime.new \
          ${local.host_helper_sha256["sbx-state-volume"]} /usr/local/sbin/sbx-state-volume.new | sha256sum -c --quiet && \
          for H in sbx-vmm-runtime sbx-state-volume; do mv /usr/local/sbin/$H.new /usr/local/sbin/$H; done
        chmod 0755 /usr/local/sbin/sbx-vmm-runtime /usr/local/sbin/sbx-state-volume

        # 커널 (16MB, 빠름) —— 架构由 Terraform node_arch 注入
        curl -sfL "https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/v1.10/${local.node_arch_cfg.fc_arch}/vmlinux-5.10.223" \
          -o /opt/sbx/vmlinux 2>/dev/null && echo "[pre-bootstrap] Kernel OK" || true

        # rootfs: S3 에서 tar.gz 다운로드 → ext4 생성
        # (Firecracker 快照方案: 最小可启动 rootfs, 由 build-min-rootfs.sh 构建上传到用户桶,
        #  路径经 var.rootfs_s3_uri 传入; node_arch 决定构建时的 --platform)
        aws s3 cp ${var.rootfs_s3_uri} \
          /tmp/rootfs.tar.gz --region ${var.region} 2>/dev/null && \
        dd if=/dev/zero of=/opt/sbx/rootfs.ext4 bs=1M count=2048 status=none 2>/dev/null && \
        mkfs.ext4 /opt/sbx/rootfs.ext4 -q 2>/dev/null && \
        mkdir -p /tmp/rootfs_mount && \
        mount /opt/sbx/rootfs.ext4 /tmp/rootfs_mount 2>/dev/null && \
        tar -xzf /tmp/rootfs.tar.gz -C /tmp/rootfs_mount 2>/dev/null && \
        umount /tmp/rootfs_mount 2>/dev/null && \
        echo "[pre-bootstrap] rootfs OK" || echo "[pre-bootstrap] rootfs setup failed (non-fatal)"

        # 命名 rootfs 模板(自定义镜像):从 min-rootfs 同目录拉 rootfs-{name}.tar.gz,
        # 造 /opt/sbx/rootfs-{name}.ext4。node-agent 按沙盒 image 选模板(见 _rootfs_template_path)。
        # 由 build-rootfs-image.sh 构建上传;未列出的 name 沙盒会回退默认 min,不影响启动。
        ROOTFS_PREFIX=$(dirname ${var.rootfs_s3_uri})   # s3://bucket/rootfs
        for IMG in $(echo "${var.rootfs_images}" | tr ',' ' '); do
          [ "$IMG" = "min" ] && continue   # min 即默认,上面已造
          aws s3 cp "$ROOTFS_PREFIX/rootfs-$IMG.tar.gz" /tmp/rootfs-$IMG.tar.gz --region ${var.region} 2>/dev/null && \
          dd if=/dev/zero of=/opt/sbx/rootfs-$IMG.ext4 bs=1M count=2048 status=none 2>/dev/null && \
          mkfs.ext4 /opt/sbx/rootfs-$IMG.ext4 -q 2>/dev/null && \
          mkdir -p /tmp/rmnt-$IMG && mount /opt/sbx/rootfs-$IMG.ext4 /tmp/rmnt-$IMG 2>/dev/null && \
          tar -xzf /tmp/rootfs-$IMG.tar.gz -C /tmp/rmnt-$IMG 2>/dev/null && \
          umount /tmp/rmnt-$IMG 2>/dev/null && \
          echo "[pre-bootstrap] rootfs template '$IMG' OK" || echo "[pre-bootstrap] rootfs template '$IMG' skipped (non-fatal)"
        done

        # Redis + JuiceFS 클라이언트 (설치 실패해도 계속)
        dnf install -y redis6 fuse3 2>/dev/null || true
        systemctl enable --now redis6 2>/dev/null || true
        curl -sSL https://d.juicefs.com/install | sh - 2>/dev/null || true

        # NAT
        sysctl -w net.ipv4.ip_forward=1 2>/dev/null || true

        # guest 隔离(V2401449830):guest 不得访问宿主任何端口(含 node-agent :8002)、IMDS、
        # 其他 guest、其他节点的 node-agent。与 node-agent 启动时安装的链同名同内容(幂等重建)。
        for CH in SBX-GUEST-IN SBX-GUEST-FWD; do iptables -N "$CH" 2>/dev/null || true; iptables -F "$CH" || true; done
        iptables -A SBX-GUEST-IN -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT || true
        iptables -A SBX-GUEST-IN -p tcp --dport 8002 -m limit --limit 6/min --limit-burst 10 -j LOG --log-prefix "sbx-guest-agent-probe " || true
        iptables -A SBX-GUEST-IN -j DROP || true
        iptables -A SBX-GUEST-FWD -o fctap+ -j DROP || true
        iptables -A SBX-GUEST-FWD -d 169.254.169.254/32 -j DROP || true
        iptables -A SBX-GUEST-FWD -d 169.254.170.23/32 -j DROP || true
        iptables -A SBX-GUEST-FWD -p tcp --dport 8002 -m limit --limit 6/min --limit-burst 10 -j LOG --log-prefix "sbx-guest-agent-probe " || true
        iptables -A SBX-GUEST-FWD -p tcp --dport 8002 -j DROP || true
        iptables -A SBX-GUEST-FWD -j RETURN || true
        iptables -C INPUT -i fctap+ -j SBX-GUEST-IN 2>/dev/null || iptables -I INPUT 1 -i fctap+ -j SBX-GUEST-IN || true
        iptables -C FORWARD -i fctap+ -j SBX-GUEST-FWD 2>/dev/null || iptables -I FORWARD 1 -i fctap+ -j SBX-GUEST-FWD || true

        ${local.sandbox_zram_setup}
        touch /opt/sbx/.bootstrap-complete
        echo "[pre-bootstrap] DONE $(date)"
      EOT
      }], local.sandbox_kubelet_swap_part)

      # 本组只承载 node-agent + 宿主 systemd/jailer Firecracker microVM。NoSchedule 防止控制面、
      # CoreDNS、LiteLLM 等普通 Pod 在数据节点上落盘。
      labels = {
        role                                    = "sandbox"
        sandbox                                 = "true"
        "workload-tier"                         = "data"
        "sandbox.memorion.ai/recovery-role"     = "active"
        "sandbox.memorion.ai/recovery-group"    = "${var.cluster_name}-recovery-${var.sandbox_az_index}"
        "sandbox.memorion.ai/recovery-az-index" = tostring(var.sandbox_az_index)
      }
      taints = {
        dedicated_sandbox = {
          key    = "dedicated"
          value  = "sandbox"
          effect = "NO_SCHEDULE"
        }
      }
    }
    }, {
    for az_index in local.recovery_standby_az_indices :
    "sandbox_standby_${az_index}" => {
      name               = "${var.cluster_name}-recovery-${az_index}"
      use_name_prefix    = false
      kubernetes_version = var.kubernetes_version
      ami_type           = local.node_arch_cfg.ami_type
      instance_types     = [local.sandbox_instance_type]
      capacity_type      = "ON_DEMAND"

      cpu_options = var.node_arch == "amd64" ? {
        nested_virtualization = "enabled"
      } : {}

      network_performance_options = local.sandbox_network_performance_options

      min_size = var.recovery_standby_count_per_az
      max_size = (
        var.recovery_standby_count_per_az +
        var.recovery_max_claimed_hosts_per_az
      )
      desired_size = var.recovery_standby_count_per_az
      subnet_ids   = [local.node_subnet_ids[az_index]]

      iam_role_additional_policies = merge({
        s3_readonly = "arn:aws:iam::aws:policy/AmazonS3ReadOnlyAccess"
      }, local.node_ssm_policy)

      # Standby 只有根盘；被认领后由恢复控制器把旧节点幸存的状态 EBS
      # attach 过来，node-agent 再挂载到 /var/lib/sbx。
      block_device_mappings = {
        xvda = {
          device_name = "/dev/xvda"
          ebs = {
            volume_size = 200
            volume_type = "gp3"
          }
        }
      }

      cloudinit_pre_nodeadm = concat([{
        content_type = "text/x-shellscript; charset=\"us-ascii\""
        content      = <<-EOT
        #!/bin/bash
        set -u
        exec >> /var/log/userdata-recovery-standby.log 2>&1
        echo "[recovery-standby] START $(date)"

        mkdir -p /opt/sbx /var/lib/sbx

        ARCH=${local.node_arch_cfg.fc_arch}
        VER="${var.firecracker_version}"
        curl -sfL "https://github.com/firecracker-microvm/firecracker/releases/download/$${VER}/firecracker-$${VER}-$${ARCH}.tgz" \
          -o /tmp/fc.tgz 2>/dev/null && \
        tar -xzf /tmp/fc.tgz -C /tmp 2>/dev/null && \
        mv "/tmp/release-$${VER}-$${ARCH}/firecracker-$${VER}-$${ARCH}" /usr/local/bin/firecracker 2>/dev/null && \
        mv "/tmp/release-$${VER}-$${ARCH}/jailer-$${VER}-$${ARCH}" /usr/local/bin/firecracker-jailer 2>/dev/null && \
        chmod +x /usr/local/bin/firecracker /usr/local/bin/firecracker-jailer || true

        # 宿主 helper 从 S3 拉取并按 sha256 校验(内嵌会让 user-data 逼近 16KB 上限)
        for H in sbx-vmm-runtime sbx-state-volume; do
          aws s3 cp "${local.host_helper_s3_prefix}/$H" "/usr/local/sbin/$H.new" --region ${var.region} --only-show-errors
        done
        printf '%s  %s\n' ${local.host_helper_sha256["sbx-vmm-runtime"]} /usr/local/sbin/sbx-vmm-runtime.new \
          ${local.host_helper_sha256["sbx-state-volume"]} /usr/local/sbin/sbx-state-volume.new | sha256sum -c --quiet && \
          for H in sbx-vmm-runtime sbx-state-volume; do mv /usr/local/sbin/$H.new /usr/local/sbin/$H; done
        chmod 0755 /usr/local/sbin/sbx-vmm-runtime /usr/local/sbin/sbx-state-volume

        curl -sfL "https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/v1.10/${local.node_arch_cfg.fc_arch}/vmlinux-5.10.223" \
          -o /opt/sbx/vmlinux 2>/dev/null || true

        aws s3 cp ${var.rootfs_s3_uri} \
          /tmp/rootfs.tar.gz --region ${var.region} 2>/dev/null && \
        dd if=/dev/zero of=/opt/sbx/rootfs.ext4 bs=1M count=2048 status=none 2>/dev/null && \
        mkfs.ext4 /opt/sbx/rootfs.ext4 -q 2>/dev/null && \
        mkdir -p /tmp/rootfs_mount && \
        mount /opt/sbx/rootfs.ext4 /tmp/rootfs_mount 2>/dev/null && \
        tar -xzf /tmp/rootfs.tar.gz -C /tmp/rootfs_mount 2>/dev/null && \
        umount /tmp/rootfs_mount 2>/dev/null || true

        ROOTFS_PREFIX=$(dirname ${var.rootfs_s3_uri})
        for IMG in $(echo "${var.rootfs_images}" | tr ',' ' '); do
          [ "$IMG" = "min" ] && continue
          aws s3 cp "$ROOTFS_PREFIX/rootfs-$IMG.tar.gz" /tmp/rootfs-$IMG.tar.gz --region ${var.region} 2>/dev/null && \
          dd if=/dev/zero of=/opt/sbx/rootfs-$IMG.ext4 bs=1M count=2048 status=none 2>/dev/null && \
          mkfs.ext4 /opt/sbx/rootfs-$IMG.ext4 -q 2>/dev/null && \
          mkdir -p /tmp/rmnt-$IMG && mount /opt/sbx/rootfs-$IMG.ext4 /tmp/rmnt-$IMG 2>/dev/null && \
          tar -xzf /tmp/rootfs-$IMG.tar.gz -C /tmp/rmnt-$IMG 2>/dev/null && \
          umount /tmp/rmnt-$IMG 2>/dev/null || true
        done

        dnf install -y redis6 fuse3 2>/dev/null || true
        systemctl enable --now redis6 2>/dev/null || true
        curl -sSL https://d.juicefs.com/install | sh - 2>/dev/null || true
        sysctl -w net.ipv4.ip_forward=1 2>/dev/null || true
        ${local.sandbox_zram_setup}
        touch /opt/sbx/.bootstrap-complete
        echo "[recovery-standby] DONE $(date)"
      EOT
      }], local.sandbox_kubelet_swap_part)

      labels = {
        role                                    = "sandbox"
        sandbox                                 = "true"
        "workload-tier"                         = "data"
        "sandbox.memorion.ai/recovery-role"     = "standby"
        "sandbox.memorion.ai/recovery-group"    = "${var.cluster_name}-recovery-${az_index}"
        "sandbox.memorion.ai/recovery-az-index" = tostring(az_index)
      }
      taints = {
        dedicated_sandbox = {
          key    = "dedicated"
          value  = "sandbox"
          effect = "NO_SCHEDULE"
        }
      }
    }
  })

  # 节点角色加 Bedrock 调用权限(沙盒走节点凭据链调 Bedrock;生产改 IRSA/出口代理)
  # 保留节点安全组的集群标签，供 Karpenter 安全组选择器使用
  node_security_group_tags = {
    "kubernetes.io/cluster/${var.cluster_name}" = "owned"
  }
}

# ---------- 沙盒节点 rootfs 模板只读权限(替代 AmazonS3ReadOnlyAccess) ----------
locals {
  # s3://bucket/rootfs/min-rootfs.tar.gz → bucket = "bucket", prefix = "rootfs"
  rootfs_s3_path   = trimprefix(var.rootfs_s3_uri, "s3://")
  rootfs_s3_bucket = split("/", local.rootfs_s3_path)[0]
  rootfs_s3_dir    = try("${regex("^[^/]+/(.*)/[^/]*$", local.rootfs_s3_path)[0]}/", "")
}

resource "aws_iam_policy" "sandbox_node_rootfs_read" {
  count       = var.rootfs_s3_uri != "" ? 1 : 0
  name        = "${var.cluster_name}-sandbox-node-rootfs-read"
  description = "Sandbox node userData: read rootfs templates only"
  policy = jsonencode({
    Version = "2012-10-17"
    # 默认模板(rootfs_s3_uri 本身)+ 同目录命名模板 rootfs-{name}.tar.gz(见 userData)
    Statement = [{
      Sid    = "RootfsTemplatesRead"
      Effect = "Allow"
      Action = ["s3:GetObject"]
      Resource = [
        "arn:aws:s3:::${local.rootfs_s3_path}",
        "arn:aws:s3:::${local.rootfs_s3_bucket}/${local.rootfs_s3_dir}rootfs-*.tar.gz",
        # 宿主 helper(sbx-vmm-runtime / sbx-state-volume),user-data 下载后按 sha256 校验
        "arn:aws:s3:::${local.host_helper_bucket}/${local.host_helper_key_dir}/*",
      ]
    }]
  })
}

# Bedrock 权限已迁移到 LiteLLM IRSA(terraform/stage2-control-plane/litellm.tf)
# 节点角色不再持有 Bedrock 权限 —— 沙盒内代码无法直接调 Bedrock(R8 凭据隔离落地)
# 沙盒走: Claude Code → ANTHROPIC_BASE_URL=http://litellm.litellm:4000 → LiteLLM Pod → Bedrock

# ---------- 沙盒 ASG health check grace period 加长(防冷启动替换循环) ----------
# 根因:c6g.metal 裸金属过 EC2 status check 需 5-10 分钟,而 EKS 托管节点组建的 ASG
# 默认 grace period 仅 15s → 节点刚起就被判 unhealthy 替换 → 无限替换循环,节点永远
# 收敛不到全部 Ready(实测 07-07 重建时踩到,老 memory 误判为"暂态自愈")。
# EKS 托管节点组的 API/模块不暴露 ASG grace period,只能在节点组创建后 patch ASG。
# ---------- 宿主 helper 分发(S3 + sha256 校验) ----------
# 首次引入时先 terraform apply -target=aws_s3_object.host_helper,再全量 apply:
# 否则节点组滚动可能先于对象上传,新节点拉不到 helper。
locals {
  # dirname() 会把 "s3://" 折叠成 "s3:/",用正则去掉最后一段
  host_helper_bucket    = regex("^s3://([^/]+)/", var.rootfs_s3_uri)[0]
  host_helper_key_dir   = "${replace(trimprefix(var.rootfs_s3_uri, "s3://${local.host_helper_bucket}/"), "/[/][^/]+$/", "")}/bin"
  host_helper_s3_prefix = "s3://${local.host_helper_bucket}/${local.host_helper_key_dir}"
  host_helpers          = ["sbx-vmm-runtime", "sbx-state-volume"]
  host_helper_sha256 = {
    for h in local.host_helpers : h => filesha256("${path.module}/../../scripts/${h}")
  }
}

resource "aws_s3_object" "host_helper" {
  for_each = toset(local.host_helpers)
  bucket   = local.host_helper_bucket
  key      = "${local.host_helper_key_dir}/${each.key}"
  source   = "${path.module}/../../scripts/${each.key}"
  etag     = filemd5("${path.module}/../../scripts/${each.key}")
}

resource "null_resource" "sandbox_asg_grace_period" {
  # 节点组变化(如换机型/架构)时重新 patch
  triggers = {
    asg_name = module.eks.eks_managed_node_groups["sandbox_${var.node_arch}"].node_group_autoscaling_group_names[0]
  }

  provisioner "local-exec" {
    command = <<-EOT
      aws autoscaling update-auto-scaling-group \
        --auto-scaling-group-name ${self.triggers.asg_name} \
        --health-check-grace-period 900 \
        --region ${var.region}
    EOT
  }
}

# ---------- 私有部署:VPC endpoints(可选) ----------
# Gateway endpoint(S3 / DynamoDB)免费;interface endpoint 按小时 × AZ 计费。
resource "aws_vpc_endpoint" "gateway" {
  for_each = var.enable_vpc_endpoints ? toset(["s3", "dynamodb"]) : toset([])

  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${var.region}.${each.key}"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = concat(module.vpc.private_route_table_ids, module.vpc.public_route_table_ids)

  tags = { Name = "${var.cluster_name}-${each.key}" }
}

resource "aws_security_group" "vpc_endpoints" {
  count = var.enable_vpc_endpoints ? 1 : 0

  name_prefix = "${var.cluster_name}-vpce-"
  description = "Interface VPC endpoints: HTTPS from inside the VPC only"
  vpc_id      = module.vpc.vpc_id

  ingress {
    description = "HTTPS from VPC"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [local.vpc_cidr]
  }

  tags = { Name = "${var.cluster_name}-vpce" }

  lifecycle {
    create_before_destroy = true
  }
}

# 只在服务实际提供的 AZ 建 ENI(部分服务/新 Region 并非每个 AZ 都有);服务在该 Region
# 不存在时 data source 直接报错,应从 vpc_interface_endpoint_services 中去掉它。
data "aws_vpc_endpoint_service" "interface" {
  for_each     = var.enable_vpc_endpoints ? toset(var.vpc_interface_endpoint_services) : toset([])
  service_name = "com.amazonaws.${var.region}.${each.key}"
  service_type = "Interface"
}

locals {
  vpc_azs = ["${var.region}a", "${var.region}b", "${var.region}c"]
  vpc_endpoint_subnets = {
    for svc, info in data.aws_vpc_endpoint_service.interface : svc => [
      for index in sort(tolist(var.vpc_interface_endpoint_az_indices)) :
      module.vpc.private_subnets[index]
      if contains(info.availability_zones, local.vpc_azs[index])
    ]
  }
}

resource "aws_vpc_endpoint" "interface" {
  for_each = local.vpc_endpoint_subnets

  vpc_id              = module.vpc.vpc_id
  service_name        = data.aws_vpc_endpoint_service.interface[each.key].service_name
  vpc_endpoint_type   = "Interface"
  private_dns_enabled = true
  subnet_ids          = each.value
  security_group_ids  = [aws_security_group.vpc_endpoints[0].id]

  tags = { Name = "${var.cluster_name}-${each.key}" }

  lifecycle {
    precondition {
      condition     = length(each.value) > 0
      error_message = "interface endpoint ${each.key} 在 vpc_interface_endpoint_az_indices 选中的 AZ 中都不提供;换 AZ 或从 vpc_interface_endpoint_services 中去掉它。"
    }
  }
}

# ---------- 私有部署:SSM 跳板(可选) ----------
# 无公网 IP、无入站规则;只经 SSM Session Manager 访问。用于
# AWS-StartPortForwardingSessionToRemoteHost 把本机端口转发到 EKS 私网 endpoint:443。
data "aws_ssm_parameter" "jump_host_ami" {
  count = var.create_ssm_jump_host ? 1 : 0
  name  = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_iam_role" "jump_host" {
  count       = var.create_ssm_jump_host ? 1 : 0
  name_prefix = "${var.cluster_name}-ssm-jump-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "jump_host_ssm" {
  count      = var.create_ssm_jump_host ? 1 : 0
  role       = aws_iam_role.jump_host[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "jump_host" {
  count       = var.create_ssm_jump_host ? 1 : 0
  name_prefix = "${var.cluster_name}-ssm-jump-"
  role        = aws_iam_role.jump_host[0].name
}

resource "aws_security_group" "jump_host" {
  count       = var.create_ssm_jump_host ? 1 : 0
  name_prefix = "${var.cluster_name}-ssm-jump-"
  description = "SSM jump host: no inbound; HTTPS egress only"
  vpc_id      = module.vpc.vpc_id

  egress {
    description = "HTTPS egress (SSM via NAT/VPC endpoints, EKS private endpoint)"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Name = "${var.cluster_name}-ssm-jump" }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_security_group_rule" "cluster_api_from_jump_host" {
  count                    = var.create_ssm_jump_host ? 1 : 0
  description              = "EKS private API endpoint from SSM jump host"
  type                     = "ingress"
  from_port                = 443
  to_port                  = 443
  protocol                 = "tcp"
  security_group_id        = module.eks.cluster_security_group_id
  source_security_group_id = aws_security_group.jump_host[0].id
}

resource "aws_instance" "jump_host" {
  count                       = var.create_ssm_jump_host ? 1 : 0
  ami                         = data.aws_ssm_parameter.jump_host_ami[0].value
  instance_type               = var.ssm_jump_host_instance_type
  subnet_id                   = module.vpc.private_subnets[var.sandbox_az_index]
  associate_public_ip_address = false
  iam_instance_profile        = aws_iam_instance_profile.jump_host[0].name
  vpc_security_group_ids      = [aws_security_group.jump_host[0].id]

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 8
    encrypted   = true
  }

  tags = { Name = "${var.cluster_name}-ssm-jump" }

  # 组合校验(见 deploy_guard),-target=aws_instance.jump_host 时也执行
  depends_on = [data.aws_partition.deploy_guard]

  lifecycle {
    ignore_changes = [ami]
  }
}

# ---------- ECR 仓库(直接创建,不依赖 phase1) ----------
resource "aws_ecr_repository" "sbx" {
  name                 = "claude-sbx"
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  tags = { Project = "claude-sbx-poc" }
}

data "aws_ecr_repository" "sbx" {
  name       = aws_ecr_repository.sbx.name
  depends_on = [aws_ecr_repository.sbx]
}

# ---------- 输出 ----------
output "cluster_name" {
  value = module.eks.cluster_name
}

output "configure_kubectl" {
  value = "aws eks update-kubeconfig --name ${module.eks.cluster_name} --region ${var.region}"
}

output "ecr_repo_url" {
  value = data.aws_ecr_repository.sbx.repository_url
}

output "system_node_group_name" {
  value = module.eks.eks_managed_node_groups["system_arm64"].node_group_id
}

output "sandbox_node_group_name" {
  value = module.eks.eks_managed_node_groups["sandbox_${var.node_arch}"].node_group_id
}

output "recovery_standby_node_group_names" {
  value = {
    for az_index in local.recovery_standby_az_indices :
    tostring(az_index) => module.eks.eks_managed_node_groups[
      "sandbox_standby_${az_index}"
    ].node_group_id
  }
}

# 仅私有 API / 跳板模式输出(默认部署不新增 output,plan 无 output 变化)
output "cluster_endpoint" {
  value = (!var.endpoint_public_access || var.create_ssm_jump_host) ? module.eks.cluster_endpoint : null
}

output "ssm_jump_host_id" {
  value = var.create_ssm_jump_host ? aws_instance.jump_host[0].id : null
}

# 私有 endpoint:本机经 SSM 跳板转发到 EKS 私网 endpoint:443(另开终端常驻)
output "ssm_port_forward_command" {
  value = var.create_ssm_jump_host ? join(" ", [
    "aws ssm start-session --region ${var.region}",
    "--target ${aws_instance.jump_host[0].id}",
    "--document-name AWS-StartPortForwardingSessionToRemoteHost",
    "--parameters '{\"host\":[\"${trimprefix(module.eks.cluster_endpoint, "https://")}\"],\"portNumber\":[\"443\"],\"localPortNumber\":[\"8443\"]}'",
  ]) : null
}
