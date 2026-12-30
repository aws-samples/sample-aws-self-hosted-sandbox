# Stage 2 — 统一控制面部署
#
# 在 Phase 3 的 EKS 集群上叠加:
#   - DynamoDB 表(引用 stage1-dynamodb 的 outputs)
#   - IRSA IAM 角色(控制面 + node-agent)
#   - Fargate Profile(sandbox-system namespace 用 Fargate 跑控制面)
#   - K8s 资源:Namespace / ConfigMap / Secret / RBAC /
#              控制面 Deployment+Service / node-agent DaemonSet
#
# 前提:
#   1. terraform/phase3 已 apply(EKS 集群存在)
#   2. terraform/stage1-dynamodb 已 apply(DynamoDB 表存在)
#   3. 镜像已推到 ECR:claude-sbx:poc(sandbox), sandbox-control-plane:latest, node-agent:latest
#
# 用法:
#   cd terraform/stage2-control-plane
#   terraform init
#   terraform apply \
#     -var="cluster_name=claude-sbx" \
#     -var="region=us-east-1" \
#     -var="sandbox_image=<acct>.dkr.ecr.us-east-1.amazonaws.com/claude-sbx:poc" \
#     -var="control_plane_image=<acct>.dkr.ecr.us-east-1.amazonaws.com/sandbox-control-plane:latest" \
#     -var="node_agent_image=<acct>.dkr.ecr.us-east-1.amazonaws.com/node-agent:latest" \
#     -var="litellm_url=http://litellm.litellm.svc.cluster.local:4000" \
#     -var="snapshot_s3_bucket=<your-bucket>" \

terraform {
  required_version = ">= 1.5"
  required_providers {
    aws        = { source = "hashicorp/aws", version = ">= 6.0, < 7.0" }
    kubernetes = { source = "hashicorp/kubernetes", version = "~> 2.0" }
    helm       = { source = "hashicorp/helm", version = "~> 2.0" }
    null       = { source = "hashicorp/null", version = "~> 3.0" }
    random     = { source = "hashicorp/random", version = "~> 3.0" }
  }
}

# ---------- Variables ----------

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "cluster_name" {
  type    = string
  default = "claude-sbx"
}

variable "sandbox_image" {
  type        = string
  description = "ECR URL for claude-sbx sandbox image"
}

variable "control_plane_image" {
  type        = string
  description = "ECR URL for sandbox-control-plane image"
}

variable "node_agent_image" {
  type        = string
  description = "ECR URL for node-agent image"
}

# 控制面访问 node-agent 的节点内网 IP(逗号分隔)
variable "fc_nodes" {
  type        = string
  description = "Comma-separated private IPs of Firecracker sandbox nodes running node-agent"
  default     = ""
}

# node-agent 受保护路由的来源白名单(逗号分隔 CIDR)。留空 = 集群 VPC CIDR
# (控制面 Pod 走 VPC CNI 拿 VPC 内地址)。node-agent 对空白名单 fail closed,
# 因此这里始终下发非空值;guest tap 网段 172.18.0.0/16 另由 DENIED_CALLER_CIDR 永久拒绝。
variable "node_agent_allowed_caller_cidrs" {
  type        = string
  default     = ""
  description = "Comma-separated CIDRs allowed to call node-agent protected routes (default: cluster VPC CIDR). Authentication (HMAC) is always required in addition."
}

variable "nlb_hostname" {
  type        = string
  description = "端口暴露对外前缀(共享 NLB 的域名,如 xxx.elb.us-east-1.amazonaws.com)。Portal 用它拼 http://<nlb>/s/<id>/<port>/。留空则前端回退相对路径(仅本地 port-forward 可访问)。部署完 ingress-nginx 后用 kubectl 取 NLB hostname 再回填。"
  default     = ""
}

variable "litellm_url" {
  type    = string
  default = "http://litellm.litellm.svc.cluster.local:4000"
}

variable "snapshot_s3_bucket" {
  type    = string
  default = ""
}

variable "snapshot_to_s3" {
  type        = bool
  default     = true
  description = "默认把 suspend 快照上传 S3 作权威副本(节点/状态卷丢失后可跨机恢复)。false=只保留在节点持久状态 EBS。需配合 snapshot_s3_bucket 才实际上传。"
}

variable "sandbox_domain" {
  type    = string
  default = "sbx.example.com"
}

variable "warm_pool_size" {
  type    = number
  default = 3
}

variable "reclaim_auto_evacuate" {
  type        = bool
  default     = true
  description = "收到 Spot interruption/rebalance 信号后是否真实并发快照。2026-10-16 FIS 真实中断实测 20/20 checkpoint + 20/20 恢复且内存校验一致,默认开启;关闭则只做 DRY-RUN。"
}

variable "reclaim_snapshot_concurrency" {
  type        = number
  default     = 8
  description = "单节点 Spot 疏散时并发 Firecracker snapshot 数。真机实测 r8i.8xlarge 上 8 与 12/16 总吞吐相同而单任务尾延迟更低,再高只会排队;不会突破实例级 EBS 上限。"
  validation {
    condition     = var.reclaim_snapshot_concurrency >= 1 && var.reclaim_snapshot_concurrency <= 64
    error_message = "reclaim_snapshot_concurrency 必须在 1..64。"
  }
}

variable "reclaim_budget_s" {
  type        = number
  default     = 120
  description = "无明确 termination time 时从检测开始计算的 Spot 疏散总预算。"
}

variable "reclaim_commit_reserve_s" {
  type        = number
  default     = 8
  description = "120 秒窗口尾部预留给 journal/fsync/状态传播的秒数。"
}

variable "balloon_free_page_reporting" {
  type        = bool
  default     = true
  description = "新建 microVM 默认挂 virtio-balloon 并开启 free page reporting,让 guest 释放的内存还给宿主(内存超分的前提)。真机实测:关闭时 guest 释放 3GiB 后宿主 RSS 不回落,开启后 10s 内降回 240MiB。"
}

variable "balloon_stats_interval_s" {
  type        = number
  default     = 5
  description = "virtio-balloon 统计上报周期(秒),0 关闭。guest 上报 MemAvailable/page cache/major fault,是气球控制器决策与 fc_balloon_* 指标的输入。只能在 VM boot 前开启,改动只影响之后新建的 microVM。"
  validation {
    condition     = var.balloon_stats_interval_s >= 0 && var.balloon_stats_interval_s <= 60
    error_message = "balloon_stats_interval_s must be within 0..60."
  }
}

variable "balloon_auto_reclaim" {
  type        = bool
  default     = true
  description = "开启宿主内存压力驱动的气球控制器:sbx.slice 使用率越过 balloon_reclaim_high(或 PSI 越过阈值)时按 guest 自报可用内存充气,回收 free page reporting 拿不走的 page cache;降到 balloon_reclaim_low 以下再慢慢放气。关闭时只采集统计、不调整气球。"
}

variable "balloon_reclaim_high" {
  type        = number
  default     = 0.80
  description = "气球控制器进入回收模式的 sbx.slice working set / memory.max 比例(高水位)。"
  validation {
    condition     = var.balloon_reclaim_high > 0 && var.balloon_reclaim_high < 1
    error_message = "balloon_reclaim_high must be within (0, 1)."
  }
}

variable "balloon_reclaim_low" {
  type        = number
  default     = 0.65
  description = "气球控制器退出回收、开始归还内存的比例(低水位);与高水位之间保持不动(滞回)。"
  # 只校验自身范围:引用其他变量的 validation 需要 Terraform >= 1.9,本栈声明 >= 1.5。
  # "低水位 < 高水位"由 kubernetes_daemon_set_v1.node_agent 的 precondition 保证。
  validation {
    condition     = var.balloon_reclaim_low > 0 && var.balloon_reclaim_low < 1
    error_message = "balloon_reclaim_low must be within (0, 1)."
  }
}

variable "vmm_pin_vcpus" {
  type        = bool
  default     = true
  description = "把每个 microVM 的 vCPU 线程固定到单个宿主 CPU。嵌套虚拟化(r8i/m8i/c8i)下 vCPU 跨 CPU 迁移会随机触发 KVM_EXIT_FAIL_ENTRY,不绑核时 guest vCPU 上限约 9×宿主 vCPU;绑核后 r8i.8xlarge 实测 60:1 0 失败(报告 §12)。"
}

variable "vcpu_overcommit_ratio" {
  type        = number
  default     = 60
  description = "每个宿主 CPU 允许提交的 guest vCPU 数(node-agent 准入,超出返回 409,控制面换节点);0 = 不限。关闭 vmm_pin_vcpus 时请改为 8。"
}

variable "spot_recovery_enabled" {
  type        = bool
  default     = false
  description = "启用 operator 的同 AZ standby claim + EBS attach/mount + 批量 resume 状态机。"
}

variable "spot_recovery_poll_s" {
  type        = number
  default     = 2
  description = "Spot 恢复状态机轮询周期。"
}

variable "spot_recovery_attach_timeout_s" {
  type        = number
  default     = 120
  description = "等待 EBS attach 和 standby mount 的超时。"
}

variable "spot_recovery_resume_concurrency" {
  type        = number
  default     = 12
  description = "恢复节点批量 resume 并发度。"
}

variable "spot_recovery_replenish_enabled" {
  type        = bool
  default     = true
  description = "恢复完成后是否扩容对应 EKS standby 节点组，以继续保留空闲接管节点。"
}

variable "spot_recovery_min_standby_per_az" {
  type        = number
  default     = 1
  description = "每个已启用恢复节点组需要维持的未认领 standby 数。"
}

variable "spot_recovery_od_recycle_enabled" {
  type        = bool
  default     = false
  description = "恢复完成后把状态 EBS 迁回同 AZ 空闲 Spot 节点，并精确缩容被认领的 OD 实例。2026-10-16 FIS 实测卷交接阶段循环 spot_recovery_od_recycle_failed,已恢复沙盒再次离线;修复前默认关闭。"
}

variable "control_plane_replicas" {
  type    = number
  default = 2
}

# ---------- 自动休眠 / 唤醒(auto-sleep / auto-wake,对齐 fly.io)----------
# 空闲沙盒自动打快照进 slept 状态释放 RAM;请求打到网关透明 resume。opt-in:仅对声明了
# autostop/autostart(或 meta.auto_sleep/auto_wake)的沙盒生效,默认关。这里是【全局阈值】。
variable "auto_sleep_enabled" {
  type        = string
  default     = "1"
  description = "自动休眠总开关(1=开,仅作用于 opt-in 沙盒;0=整体关闭自动休眠扫描)。"
}

variable "auto_sleep_idle_s" {
  type        = number
  default     = 300
  description = "沙盒空闲多久(秒)后自动休眠。实际入睡 = 该值 + 最多一个扫描周期。生产建议 300+。"
}

variable "auto_sleep_scan_s" {
  type        = number
  default     = 30
  description = "自动休眠后台扫描间隔(秒)。leader 门控,多副本只有 leader 扫描。"
}

variable "auto_wake_timeout_s" {
  type        = number
  default     = 30
  description = "网关透明唤醒等待上限(秒):slept 沙盒被请求触发 resume 后,网关等其回 running 的超时。"
}

variable "activity_touch_min_s" {
  type        = number
  default     = 15
  description = "活跃时间(last_active_at)写节流下限(秒):热路径(proxy/exec)最多每这么久写一次 DynamoDB,防写放大。"
}

variable "node_arch" {
  type        = string
  default     = "amd64"
  description = "节点 CPU 架构:amd64(Intel x86,默认) 或 arm64(Graviton)。需与 phase3 的 node_arch 一致。"
  validation {
    condition     = contains(["arm64", "amd64"], var.node_arch)
    error_message = "node_arch 仅支持 \"arm64\" 或 \"amd64\"。"
  }
}

# ---------- Providers ----------

provider "aws" {
  region = var.region
  default_tags {
    tags = var.default_tags
  }
}

variable "default_tags" {
  type        = map(string)
  default     = {}
  description = "附加到本栈所有支持 tag 的 AWS 资源上的默认标签(provider default_tags)。资源自身同名 tag 优先。"
}

# 私有 EKS endpoint(phase3 endpoint_public_access=false)时,从 VPC 外运行 stage2 需先用
# SSM 端口转发把本机端口接到私网 endpoint:443,再把这里设为 https://127.0.0.1:<本机端口>。
# TLS 仍按集群真实主机名校验(tls_server_name),CA 仍取自集群。留空 = 直连集群 endpoint(默认)。
variable "kube_api_server_override" {
  type        = string
  default     = ""
  description = "覆盖 kubernetes/helm provider 的 API server 地址(如 https://127.0.0.1:8443,配合 SSM 端口转发访问私有 EKS endpoint)。留空则使用集群 endpoint。"
  validation {
    condition     = var.kube_api_server_override == "" || can(regex("^https://(127\\.0\\.0\\.1|localhost)(:[0-9]+)?$", var.kube_api_server_override))
    error_message = "kube_api_server_override 只允许 https://127.0.0.1[:port] 或 https://localhost[:port](本机 SSM 端口转发)。"
  }
}

data "aws_eks_cluster" "main" { name = var.cluster_name }

locals {
  kube_host = (
    var.kube_api_server_override != ""
    ? var.kube_api_server_override
    : data.aws_eks_cluster.main.endpoint
  )
  # 走本机转发时按真实 endpoint 主机名做 TLS SNI/证书校验;直连时不设置。
  kube_tls_server_name = (
    var.kube_api_server_override != ""
    ? trimprefix(data.aws_eks_cluster.main.endpoint, "https://")
    : null
  )

  # phase3 节点拓扑以集群 tag 为准(phase3 nodes_in_private_subnets=true 时写入),与 state backend 无关。
  private_nodes = try(data.aws_eks_cluster.main.tags["sandbox.memorion.ai/node-subnets"], "") == "private"

  # 私有部署(LB 暴露控制):显式开启、phase3 私有节点,或 phase3 关闭了公网 API endpoint 时自动开启。
  private_deployment = (
    var.private_deployment ||
    local.private_nodes ||
    !data.aws_eks_cluster.main.vpc_config[0].endpoint_public_access
  )

  # local-exec 里的 kubectl 不继承 provider 配置:为本集群生成一次性 kubeconfig,
  # 不依赖调用者当前 context;设置了 kube_api_server_override 时同样改走本机转发 + 真实主机名 TLS 校验。
  kubectl_prelude = join("\n", compact([
    "set -euo pipefail",
    "KUBECONFIG=\"$(mktemp)\"; export KUBECONFIG; trap 'rm -f \"$KUBECONFIG\"' EXIT",
    "aws eks update-kubeconfig --name '${var.cluster_name}' --region '${var.region}' --kubeconfig \"$KUBECONFIG\" >/dev/null",
    var.kube_api_server_override != "" ? "kubectl config set-cluster \"$(kubectl config current-context)\" --server='${var.kube_api_server_override}' --tls-server-name='${local.kube_tls_server_name}' >/dev/null" : "",
  ]))
}

variable "private_deployment" {
  type        = bool
  default     = false
  description = "私有部署的 LB 暴露控制。开启后:默认不装 ingress-nginx(访问走 SSM 端口转发 + kubectl port-forward),并安装 ValidatingAdmissionPolicy 只允许 internal、源网段限于 VPC CIDR 的负载均衡。phase3 nodes_in_private_subnets=true(集群 tag)或关闭公网 API endpoint 时自动开启。"
}

variable "private_ingress_nginx" {
  type        = bool
  default     = false
  description = "私有部署下仍安装 ingress-nginx(opt-in)。此时只建 internal NLB,loadBalancerSourceRanges 固定为 VPC CIDR(不会给节点 SG 加 0.0.0.0/0 NodePort 规则)。非私有部署忽略。"
}

# 私有部署时 LB 源网段只允许集群 VPC 的 CIDR(含附加 CIDR;data.aws_vpc.cluster 见下文)
locals {
  lb_allowed_cidrs = local.private_deployment ? distinct(concat(
    [data.aws_vpc.cluster.cidr_block],
    [for a in data.aws_vpc.cluster.cidr_block_associations : a.cidr_block],
  )) : []
  # CEL 列表字面量,如 ['10.0.0.0/16']
  lb_allowed_cidrs_cel = "[${join(", ", [for c in local.lb_allowed_cidrs : "'${c}'"])}]"
}

# 私有部署:集群内强制只允许 internal、只对 VPC 开放的负载均衡(子网标签只是辅助,不是暴露控制)。
# - Service type=LoadBalancer:必须同时声明 in-tree(aws-load-balancer-internal)与 AWS Load Balancer
#   Controller(aws-load-balancer-scheme)的 internal 注解;spec.loadBalancerSourceRanges 必填且只能是 VPC CIDR
#   (省略时 in-tree NLB 会给节点 SG 加 0.0.0.0/0 的 NodePort 入站规则);禁止用注解覆盖源网段或安全组。
# - ALB Ingress(class alb 或带 alb.ingress.kubernetes.io/ 注解):scheme 只能 internal,inbound-cidrs 必填且只能是
#   VPC CIDR(LBC 默认对 0.0.0.0/0 开放 ALB SG),禁止 security-groups 覆盖。
# - IngressClassParams:scheme 只能 internal,inboundCIDRs 必填且只能是 VPC CIDR。
# 正在删除(deletionTimestamp)的对象放行,避免控制器移除 finalizer 被拒导致删除卡住。
# 只约束之后的 CREATE/UPDATE:启用前已存在的 LB 不会被回收,需先清理(见 docs/deploy.md)。
# 未覆盖:Gateway API(LoadBalancerConfiguration)、IngressClass 名不为 alb 且无注解的 ALB Ingress 等;
# 本平台不安装 AWS Load Balancer Controller / Gateway API。
resource "kubernetes_manifest" "internal_lb_only_policy" {
  count = local.private_deployment ? 1 : 0
  manifest = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "ValidatingAdmissionPolicy"
    metadata   = { name = "sbx-internal-load-balancers-only" }
    spec = {
      failurePolicy = "Fail"
      matchConstraints = {
        resourceRules = [
          {
            apiGroups   = [""]
            apiVersions = ["v1"]
            operations  = ["CREATE", "UPDATE"]
            resources   = ["services"]
          },
          {
            apiGroups   = ["networking.k8s.io"]
            apiVersions = ["v1"]
            operations  = ["CREATE", "UPDATE"]
            resources   = ["ingresses"]
          },
          {
            apiGroups   = ["elbv2.k8s.aws"]
            apiVersions = ["*"]
            operations  = ["CREATE", "UPDATE"]
            resources   = ["ingressclassparams"]
          },
        ]
      }
      variables = [
        { name = "deleting", expression = "has(object.metadata.deletionTimestamp)" },
        { name = "ann", expression = "has(object.metadata.annotations) ? object.metadata.annotations : {}" },
        { name = "allowed", expression = local.lb_allowed_cidrs_cel },
        { name = "isService", expression = "request.resource.resource == 'services'" },
        { name = "isLB", expression = "variables.isService && has(object.spec.type) && object.spec.type == 'LoadBalancer'" },
        {
          name = "isALBIngress"
          expression = join(" ", [
            "request.resource.resource == 'ingresses' && (",
            "(has(object.spec.ingressClassName) && object.spec.ingressClassName == 'alb') ||",
            "('kubernetes.io/ingress.class' in variables.ann && variables.ann['kubernetes.io/ingress.class'] == 'alb') ||",
            "variables.ann.exists(k, k.startsWith('alb.ingress.kubernetes.io/')))",
          ])
        },
        { name = "isICP", expression = "request.resource.resource == 'ingressclassparams'" },
      ]
      validations = [
        {
          expression = join(" ", [
            "variables.deleting || !variables.isLB || (",
            "'service.beta.kubernetes.io/aws-load-balancer-internal' in variables.ann && variables.ann['service.beta.kubernetes.io/aws-load-balancer-internal'] == 'true' &&",
            "'service.beta.kubernetes.io/aws-load-balancer-scheme' in variables.ann && variables.ann['service.beta.kubernetes.io/aws-load-balancer-scheme'] == 'internal')",
          ])
          message = "private deployment: LoadBalancer Services must set service.beta.kubernetes.io/aws-load-balancer-internal=true and service.beta.kubernetes.io/aws-load-balancer-scheme=internal"
        },
        {
          expression = join(" ", [
            "variables.deleting || !variables.isLB || (",
            "has(object.spec.loadBalancerSourceRanges) && size(object.spec.loadBalancerSourceRanges) > 0 &&",
            "object.spec.loadBalancerSourceRanges.all(c, c in variables.allowed))",
          ])
          message = "private deployment: LoadBalancer Services must set spec.loadBalancerSourceRanges to the VPC CIDR only (${join(",", local.lb_allowed_cidrs)})"
        },
        {
          expression = join(" ", [
            "variables.deleting || !variables.isService || !variables.ann.exists(k, k in [",
            "'service.beta.kubernetes.io/load-balancer-source-ranges',",
            "'service.beta.kubernetes.io/aws-load-balancer-security-groups',",
            "'service.beta.kubernetes.io/aws-load-balancer-extra-security-groups',",
            "'service.beta.kubernetes.io/aws-load-balancer-manage-backend-security-group-rules',",
            "'service.beta.kubernetes.io/aws-load-balancer-security-group-prefix-lists'])",
          ])
          message = "private deployment: Services must not override load balancer source ranges or security groups via annotations"
        },
        {
          expression = join(" ", [
            "variables.deleting || !variables.isALBIngress || (",
            "(!('alb.ingress.kubernetes.io/scheme' in variables.ann) || variables.ann['alb.ingress.kubernetes.io/scheme'] == 'internal') &&",
            "!('alb.ingress.kubernetes.io/security-groups' in variables.ann) &&",
            "!('alb.ingress.kubernetes.io/security-group-prefix-lists' in variables.ann) &&",
            "'alb.ingress.kubernetes.io/inbound-cidrs' in variables.ann &&",
            "variables.ann['alb.ingress.kubernetes.io/inbound-cidrs'].split(',').all(c, c.trim() in variables.allowed))",
          ])
          message = "private deployment: ALB Ingresses must be internal, set alb.ingress.kubernetes.io/inbound-cidrs to the VPC CIDR only and not override security groups"
        },
        {
          expression = join(" ", [
            "variables.deleting || !variables.isICP || (has(object.spec) &&",
            "(!has(object.spec.scheme) || object.spec.scheme == 'internal') &&",
            "has(object.spec.inboundCIDRs) && size(object.spec.inboundCIDRs) > 0 &&",
            "object.spec.inboundCIDRs.all(c, c in variables.allowed))",
          ])
          message = "private deployment: IngressClassParams must use scheme internal and inboundCIDRs limited to the VPC CIDR"
        },
      ]
    }
  }
}

resource "kubernetes_manifest" "internal_lb_only_binding" {
  count = local.private_deployment ? 1 : 0
  manifest = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "ValidatingAdmissionPolicyBinding"
    metadata   = { name = "sbx-internal-load-balancers-only" }
    spec = {
      policyName        = "sbx-internal-load-balancers-only"
      validationActions = ["Deny"]
    }
  }
  depends_on = [kubernetes_manifest.internal_lb_only_policy]
}

provider "kubernetes" {
  host                   = local.kube_host
  tls_server_name        = local.kube_tls_server_name
  cluster_ca_certificate = base64decode(data.aws_eks_cluster.main.certificate_authority[0].data)
  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", var.cluster_name, "--region", var.region]
  }
}

provider "helm" {
  kubernetes {
    host                   = local.kube_host
    tls_server_name        = local.kube_tls_server_name
    cluster_ca_certificate = base64decode(data.aws_eks_cluster.main.certificate_authority[0].data)
    exec {
      api_version = "client.authentication.k8s.io/v1beta1"
      command     = "aws"
      args        = ["eks", "get-token", "--cluster-name", var.cluster_name, "--region", var.region]
    }
  }
}

# ---------- Data sources ----------

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

# OIDC provider(EKS 모듈이 자동 생성)
data "aws_iam_openid_connect_provider" "eks" {
  url = data.aws_eks_cluster.main.identity[0].oidc[0].issuer
}

# DynamoDB 表名(直接用变量,不跨 state 引用以降低耦合)
locals {
  account_id        = data.aws_caller_identity.current.account_id
  oidc_provider_arn = data.aws_iam_openid_connect_provider.eks.arn
  # OIDC issuer URL 去掉 https://
  oidc_issuer      = replace(data.aws_eks_cluster.main.identity[0].oidc[0].issuer, "https://", "")
  dynamodb_table   = "${var.cluster_name}-sandboxes"
  dynamodb_events  = "${var.cluster_name}-sandbox-events"
  dynamodb_tap_idx = "${var.cluster_name}-tap-idx"
  dynamodb_nodes   = "${var.cluster_name}-nodes" # P0-3: 节点心跳注册表
  dynamodb_locks   = "${var.cluster_name}-locks" # P1-4: reconcile leader 锁
}

# ---------- Snapshot S3 Bucket(optional, 若未提供则跳过) ----------

resource "aws_s3_bucket" "snapshots" {
  count  = var.snapshot_s3_bucket == "" ? 1 : 0
  bucket = "${var.cluster_name}-snapshots-${local.account_id}"
  tags   = { Project = "claude-sbx-poc" }
}

locals {
  snapshot_bucket_or_placeholder  = local.snapshot_bucket != "" ? local.snapshot_bucket : "placeholder"
  node_agent_allowed_caller_cidrs = var.node_agent_allowed_caller_cidrs != "" ? var.node_agent_allowed_caller_cidrs : data.aws_vpc.cluster.cidr_block
}

locals {
  snapshot_bucket = var.snapshot_s3_bucket != "" ? var.snapshot_s3_bucket : (
    length(aws_s3_bucket.snapshots) > 0 ? aws_s3_bucket.snapshots[0].id : ""
  )
}

resource "aws_s3_bucket_lifecycle_configuration" "snapshots" {
  count  = length(aws_s3_bucket.snapshots)
  bucket = aws_s3_bucket.snapshots[0].id
  rule {
    id     = "expire-old-snapshots"
    status = "Enabled"
    filter { prefix = "sbx/" }
    expiration { days = 30 }
  }
}

# ---------- IRSA: 控制面 IAM 角色 ----------

resource "aws_iam_role" "control_plane" {
  name = "${var.cluster_name}-control-plane"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.oidc_issuer}:sub" = [
            "system:serviceaccount:sandbox-system:sandbox-control-plane",
            "system:serviceaccount:sandbox-system:firecracker-operator",
          ]
          "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "control_plane" {
  name = "control-plane-policy"
  role = aws_iam_role.control_plane.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # DynamoDB 读写
      {
        Effect = "Allow"
        Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
        "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan"]
        Resource = [
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_table}",
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_table}/index/*",
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_events}",
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_tap_idx}",
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_nodes}",
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_locks}",
        ]
      },
      # EC2 恢复编排：只读发现可全局执行；AttachVolume 仅允许本 EKS
      # 集群的实例与卷，避免被伪造心跳诱导去操作账号内其它工作负载。
      {
        Effect = "Allow"
        Action = [
          "ec2:DescribeInstances",
          "ec2:DescribeVolumes",
          "ec2:DescribeVolumeStatus",
        ]
        Resource = ["*"]
      },
      {
        Effect = "Allow"
        Action = [
          "ec2:AttachVolume",
          "ec2:DetachVolume",
          "ec2:DeleteVolume",
        ]
        Resource = [
          "arn:aws:ec2:${var.region}:${local.account_id}:instance/*",
          "arn:aws:ec2:${var.region}:${local.account_id}:volume/*",
        ]
        Condition = {
          StringEquals = {
            "ec2:ResourceTag/eks:cluster-name" = var.cluster_name
          }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["ec2:CreateTags"]
        Resource = ["arn:aws:ec2:${var.region}:${local.account_id}:volume/*"]
        Condition = {
          StringEquals = {
            "ec2:ResourceTag/eks:cluster-name" = var.cluster_name
          }
          "ForAllValues:StringEquals" = {
            "aws:TagKeys" = ["RecoverySession", "RecoveryTarget"]
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "eks:DescribeNodegroup",
          "eks:UpdateNodegroupConfig",
        ]
        Resource = [
          "arn:aws:eks:${var.region}:${local.account_id}:nodegroup/${var.cluster_name}/*/*",
        ]
      },
      {
        Effect = "Allow"
        Action = [
          "autoscaling:TerminateInstanceInAutoScalingGroup",
        ]
        Resource = [
          "arn:aws:autoscaling:${var.region}:${local.account_id}:autoScalingGroup:*:autoScalingGroupName/eks-${var.cluster_name}-recovery-*",
          "arn:aws:autoscaling:${var.region}:${local.account_id}:autoScalingGroup:*:autoScalingGroupName/eks-sbx-standby-test-*",
        ]
      },
      # SSM SendCommand(备用:通过 SSM 调 node-agent)
      {
        Effect   = "Allow"
        Action   = ["ssm:SendCommand", "ssm:GetCommandInvocation"]
        Resource = ["*"]
      },
      # S3 快照读写
      {
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"]
        Resource = local.snapshot_bucket != "" ? [
          "arn:aws:s3:::${local.snapshot_bucket}",
          "arn:aws:s3:::${local.snapshot_bucket}/*",
        ] : ["arn:aws:s3:::placeholder"]
      },
    ]
  })
}

# ---------- IRSA: node-agent IAM 角色(.metal 节点上的 DaemonSet) ----------

resource "aws_iam_role" "node_agent" {
  name = "${var.cluster_name}-node-agent"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = local.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.oidc_issuer}:sub" = "system:serviceaccount:sandbox-system:node-agent"
          "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "node_agent" {
  name = "node-agent-policy"
  role = aws_iam_role.node_agent.id
  # 最小权限:只能读写快照桶的 sbx/ 前缀(与 node-agent 校验的 s3_prefix 约定一致),
  # 读 / 写分开声明,不授予 DeleteObject(aws s3 sync 不带 --delete)。
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "SnapshotList"
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = ["arn:aws:s3:::${local.snapshot_bucket_or_placeholder}"]
        Condition = { StringLike = { "s3:prefix" = ["sbx/*"] } }
      },
      {
        Sid      = "SnapshotRead"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = ["arn:aws:s3:::${local.snapshot_bucket_or_placeholder}/sbx/*"]
      },
      {
        Sid      = "SnapshotWrite"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:AbortMultipartUpload"]
        Resource = ["arn:aws:s3:::${local.snapshot_bucket_or_placeholder}/sbx/*"]
      },
      # 节点心跳 + Spot 疏散实时 journal。主状态表更新带
      # attribute_exists(id) 条件，node-agent 无法凭空创建沙盒记录。
      {
        Effect = "Allow"
        Action = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = [
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_nodes}",
          "arn:aws:dynamodb:${var.region}:${local.account_id}:table/${local.dynamodb_table}",
        ]
      },
      # Spot 回收开始时先把当前状态盘的 DeleteOnTermination 从 true
      # 改成 false。Describe 用于解析并验证精确 attachment；修改权限只
      # 允许本 EKS 集群打过标签的实例。
      {
        Effect = "Allow"
        Action = [
          "ec2:DescribeInstances",
          "ec2:DescribeVolumes",
        ]
        Resource = ["*"]
      },
      {
        Sid      = "NodeHeartbeat"
        Effect   = "Allow"
        Action   = ["ec2:ModifyInstanceAttribute"]
        Resource = ["arn:aws:ec2:${var.region}:${local.account_id}:instance/*"]
        Condition = {
          StringEquals = {
            "ec2:ResourceTag/eks:cluster-name" = var.cluster_name
          }
        }
      },
    ]
  })
}

# ---------- 控制面 ↔ node-agent 鉴权密钥 ----------
# node-agent 只接受带 HMAC 签名的请求(见 node-agent/agent_auth.py)。密钥由 Terraform 生成,
# 存为 sandbox-system 下的 Secret,只注入控制面 Deployment 与 node-agent DaemonSet。
# 轮换:terraform apply -replace=random_password.node_agent_auth 后滚动重启两者。
resource "random_password" "node_agent_auth" {
  length  = 64
  special = false
}

# ---------- Kubernetes: Namespace ----------

resource "kubernetes_namespace" "sandbox_system" {
  metadata {
    name   = "sandbox-system"
    labels = { "app.kubernetes.io/managed-by" = "terraform" }
  }
}

# ---------- Kubernetes: ServiceAccounts ----------

resource "kubernetes_service_account" "control_plane" {
  metadata {
    name      = "sandbox-control-plane"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
    annotations = {
      "eks.amazonaws.com/role-arn" = aws_iam_role.control_plane.arn
    }
  }
}

resource "kubernetes_service_account" "node_agent" {
  metadata {
    name      = "node-agent"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
    annotations = {
      "eks.amazonaws.com/role-arn" = aws_iam_role.node_agent.arn
    }
  }
}

resource "kubernetes_service_account" "firecracker_operator" {
  metadata {
    name      = "firecracker-operator"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
    annotations = {
      # Separate Kubernetes identity/RBAC, shared AWS role because both
      # processes need the same DynamoDB/node-discovery projection.
      "eks.amazonaws.com/role-arn" = aws_iam_role.control_plane.arn
    }
  }
}

# ---------- Kubernetes: RBAC ----------
# 控制面需要操作 default namespace 的 Pod/Service/Ingress

resource "kubernetes_cluster_role" "control_plane" {
  metadata { name = "sandbox-control-plane" }
  rule {
    api_groups = [""]
    resources  = ["pods", "services", "configmaps", "secrets"]
    verbs      = ["get", "list", "watch", "create", "update", "patch", "delete", "deletecollection"]
  }
  rule {
    # pods/exec 是独立子资源,exec 走 websocket 需要 get+create
    api_groups = [""]
    resources  = ["pods/exec"]
    verbs      = ["get", "create"]
  }
  rule {
    api_groups = ["networking.k8s.io"]
    resources  = ["ingresses"]
    verbs      = ["get", "list", "watch", "create", "update", "patch", "delete", "deletecollection"]
  }
  rule {
    api_groups = ["sandbox.memorion.ai"]
    resources  = ["firecrackersandboxes"]
    verbs      = ["get", "list", "watch", "create", "patch", "delete"]
  }
}

resource "kubernetes_cluster_role_binding" "control_plane" {
  metadata { name = "sandbox-control-plane" }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role.control_plane.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account.control_plane.metadata[0].name
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
}

resource "kubernetes_cluster_role" "firecracker_operator" {
  metadata { name = "firecracker-operator" }
  rule {
    api_groups = ["sandbox.memorion.ai"]
    resources  = ["firecrackersandboxes"]
    verbs      = ["get", "list", "watch", "create", "update", "patch"]
  }
  rule {
    api_groups = ["sandbox.memorion.ai"]
    resources  = ["firecrackersandboxes/status", "firecrackersandboxes/finalizers"]
    verbs      = ["get", "update", "patch"]
  }
}

resource "kubernetes_cluster_role_binding" "firecracker_operator" {
  metadata { name = "firecracker-operator" }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role.firecracker_operator.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account.firecracker_operator.metadata[0].name
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
}

resource "kubernetes_cluster_role" "node_agent" {
  metadata { name = "sandbox-node-agent" }
  rule {
    api_groups = [""]
    resources  = ["nodes"]
    verbs      = ["get"]
  }
}

resource "kubernetes_cluster_role_binding" "node_agent" {
  metadata { name = "sandbox-node-agent" }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role.node_agent.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account.node_agent.metadata[0].name
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
}

# ---------- Kubernetes: Fargate Profile(可选,默认关闭) ----------
# 控制面 Pod 默认跑在普通节点(不依赖 Fargate)
# 生产开启:创建 Fargate 执行角色后设 enable_fargate=true

variable "enable_fargate" {
  type        = bool
  default     = false
  description = "是否为 sandbox-system namespace 创建 Fargate Profile"
}

# 从集群 VPC 取公有子网(节点池所在)
data "aws_vpc" "cluster" {
  tags = { Name = "${var.cluster_name}-vpc" }
}

data "aws_subnets" "private" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.cluster.id]
  }
  tags = { "kubernetes.io/role/internal-elb" = "1" }
}

# Fargate 执行角色(enable_fargate=true 时需要存在)
resource "aws_iam_role" "fargate_pod_execution" {
  count = var.enable_fargate ? 1 : 0
  name  = "${var.cluster_name}-fargate"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "eks-fargate-pods.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "fargate_pod_execution" {
  count      = var.enable_fargate ? 1 : 0
  role       = aws_iam_role.fargate_pod_execution[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSFargatePodExecutionRolePolicy"
}

resource "aws_eks_fargate_profile" "sandbox_system" {
  count                  = var.enable_fargate ? 1 : 0
  cluster_name           = var.cluster_name
  fargate_profile_name   = "sandbox-system"
  pod_execution_role_arn = aws_iam_role.fargate_pod_execution[0].arn
  subnet_ids             = data.aws_subnets.private.ids

  selector {
    namespace = "sandbox-system"
    labels    = { "fargate" = "true" }
  }

  tags       = { Project = "claude-sbx-poc" }
  depends_on = [aws_iam_role_policy_attachment.fargate_pod_execution]
}

# ---------- Kubernetes: ConfigMap(控制面配置) ----------

# ---------- API Keys Secret（控制面鉴权）----------
# api_keys 为空字符串时控制面启动后拒绝所有受保护请求（安全失败）
# 格式: 逗号分隔的 "<key>:<tenant_id>" 条目；裸 "<key>" 等价于 "<key>:default"(admin)。
#   - 客户端只发冒号前的 key: "Authorization: Bearer <key>"，绝不发 ":<tenant_id>" 后缀。
#   - tenant_id=default 的 key 为 admin(可跨租户 + /admin/*)，只发给运维/Portal。
#   - 租户 key 只能看/操作自己租户的沙盒，create 时 tenant_id 被强制为 key 绑定的租户。
#   - 空 key / 空 tenant / 同一 key 绑定多个 tenant 的条目会被忽略(fail closed)。
# 生产必须传入真实的随机密钥，例如:
#   -var='api_keys=<admin-key>,<key-a>:tenant-a,<key-b>:tenant-b'
variable "api_keys" {
  type        = string
  default     = ""
  sensitive   = true
  description = "逗号分隔的 <key>:<tenant_id> 列表(裸 <key> = default/admin)，注入控制面 API_KEYS env（生产必填）。客户端只发 key: Authorization: Bearer <key>"
}

variable "node_agent_enable_test_hooks" {
  type        = bool
  default     = false
  description = "开启 node-agent 测试钩子(/reclaim/simulate、/reclaim/reset),仅用于压测/演练;生产保持关闭。"
}

resource "kubernetes_secret" "control_plane_api_keys" {
  metadata {
    name      = "control-plane-api-keys"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
  data = {
    API_KEYS = var.api_keys
  }
  type = "Opaque"
}

resource "kubernetes_secret" "node_agent_auth" {
  metadata {
    name      = "node-agent-auth"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
  data = {
    NODE_AGENT_AUTH_KEY = random_password.node_agent_auth.result
  }
  type = "Opaque"
}

resource "kubernetes_config_map" "control_plane" {
  metadata {
    name      = "sandbox-control-plane"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
  data = {
    DYNAMODB_TABLE        = local.dynamodb_table
    DYNAMODB_EVENTS_TABLE = local.dynamodb_events
    DYNAMODB_TAPIDX_TABLE = local.dynamodb_tap_idx
    DYNAMODB_NODES_TABLE  = local.dynamodb_nodes # P0-3: 节点发现/reconcile
    DYNAMODB_LOCKS_TABLE  = local.dynamodb_locks # P1-4: leader 锁
    AWS_REGION            = var.region
    CRD_CONTROL_ENABLED   = var.crd_control_enabled ? "1" : "0"
    CRD_GROUP             = "sandbox.memorion.ai"
    CRD_VERSION           = "v1alpha1"
    CRD_PLURAL            = "firecrackersandboxes"
    CRD_KIND              = "FirecrackerSandbox"
    CRD_NAMESPACE         = kubernetes_namespace.sandbox_system.metadata[0].name
    CRD_OPERATOR_WORKERS  = tostring(var.crd_operator_workers)
    CRD_OPERATION_LEASE_S = "900"
    CRD_RESYNC_S          = "20"
    CRD_API_WAIT_S        = "700"
    CRD_DELETE_WAIT_S     = "120"
    SANDBOX_IMAGE         = var.sandbox_image
    LITELLM_URL           = var.litellm_url
    SANDBOX_DOMAIN        = var.sandbox_domain
    K8S_NAMESPACE         = "default"
    SNAPSHOT_S3_BUCKET    = local.snapshot_bucket
    # 默认把 suspend 快照上传 S3 作权威副本;false=只保留在节点持久状态 EBS(方案C)。
    SNAPSHOT_TO_S3     = var.snapshot_to_s3 ? "1" : "0"
    WARM_POOL_SIZE     = tostring(var.warm_pool_size)
    WARM_POOL_REFILL_S = "60"
    # Warm entries are created on the protected pool and are only claimed by
    # matching requests, preserving both low latency and pool isolation.
    WARM_POOL_POOL      = "protected"
    DEFAULT_CREATE_POOL = "protected"
    # 自动休眠/唤醒(auto-sleep/auto-wake):opt-in,仅对声明 autostop/autostart 的沙盒生效。
    AUTO_SLEEP_ENABLED               = var.auto_sleep_enabled
    AUTO_SLEEP_IDLE_S                = tostring(var.auto_sleep_idle_s)
    AUTO_SLEEP_SCAN_S                = tostring(var.auto_sleep_scan_s)
    AUTO_WAKE_TIMEOUT_S              = tostring(var.auto_wake_timeout_s)
    ACTIVITY_TOUCH_MIN_S             = tostring(var.activity_touch_min_s)
    SPOT_RECOVERY_ENABLED            = var.spot_recovery_enabled ? "1" : "0"
    SPOT_RECOVERY_POLL_S             = tostring(var.spot_recovery_poll_s)
    SPOT_RECOVERY_ATTACH_TIMEOUT_S   = tostring(var.spot_recovery_attach_timeout_s)
    SPOT_RECOVERY_RESUME_CONCURRENCY = tostring(var.spot_recovery_resume_concurrency)
    SPOT_RECOVERY_REPLENISH_ENABLED  = var.spot_recovery_replenish_enabled ? "1" : "0"
    SPOT_RECOVERY_MIN_STANDBY_PER_AZ = tostring(var.spot_recovery_min_standby_per_az)
    SPOT_RECOVERY_OD_RECYCLE_ENABLED = var.spot_recovery_od_recycle_enabled ? "1" : "0"
    EKS_CLUSTER_NAME                 = var.cluster_name
    LISTEN_PORT                      = "8000"
    LISTEN_HOST                      = "0.0.0.0"
    NODE_AGENT_PORT                  = "8002"
    # 端口暴露:对外访问前缀(NLB 自带域名)。供控制面 /admin/cluster 返回给 Portal 拼
    # 可点击 URL(http://<nlb>/s/<id>/<port>/)。留空则 Portal 回退相对路径(仅本地 port-forward 可访问)。
    NLB_HOSTNAME = var.nlb_hostname
    # B2(FirecrackerDriver): 控制面靠 FC_NODES(逗号分隔的节点内网 IP)找 node-agent
    FC_NODES                    = var.fc_nodes
    FC_KERNEL_PATH              = "/opt/sbx/vmlinux"
    OTEL_SERVICE_NAME           = "sandbox-control-plane"
    OTEL_EXPORTER_OTLP_ENDPOINT = local.p2_enabled ? local.otlp_http_endpoint : ""
  }
}

# ---------- Kubernetes: 控制面 Deployment ----------

resource "kubernetes_deployment" "control_plane" {
  # wait_for_rollout=false: 避免首次拉取 ECR 镜像时 apply 超时
  # 用 kubectl rollout status -n sandbox-system deployment/sandbox-control-plane 确认就绪
  wait_for_rollout = false

  metadata {
    name      = "sandbox-control-plane"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
    labels    = { app = "sandbox-control-plane", fargate = "true" }
  }
  spec {
    replicas = var.control_plane_replicas
    selector { match_labels = { app = "sandbox-control-plane" } }
    template {
      metadata {
        labels = { app = "sandbox-control-plane", fargate = "true" }
        annotations = {
          "sandbox.platform/config-sha256" = sha256(jsonencode(kubernetes_config_map.control_plane.data))
          # 密钥轮换时触发滚动重启
          "sandbox.platform/node-agent-auth-sha256" = sha256(random_password.node_agent_auth.result)
        }
      }
      spec {
        service_account_name = kubernetes_service_account.control_plane.metadata[0].name
        # 默认固定到 On-Demand Graviton system 节点。enable_fargate=true 时由
        # Fargate Profile 接管该 Pod，不能再要求 EC2 节点 label。
        node_selector = var.enable_fargate ? {} : { "workload-tier" = "system" }
        affinity {
          pod_anti_affinity {
            preferred_during_scheduling_ignored_during_execution {
              weight = 100
              pod_affinity_term {
                topology_key = "kubernetes.io/hostname"
                label_selector {
                  match_labels = { app = "sandbox-control-plane" }
                }
              }
            }
          }
        }
        container {
          name    = "api"
          image   = var.control_plane_image
          command = ["python3", "-m", "sandbox_api.app"]
          port { container_port = 8000 }
          env_from {
            config_map_ref { name = kubernetes_config_map.control_plane.metadata[0].name }
          }
          # API_KEYS 从 Secret 注入（不进 ConfigMap 避免明文暴露）
          env_from {
            secret_ref { name = kubernetes_secret.control_plane_api_keys.metadata[0].name }
          }
          # 调用 node-agent 的 HMAC 签名密钥
          env_from {
            secret_ref { name = kubernetes_secret.node_agent_auth.metadata[0].name }
          }
          resources {
            requests = { cpu = "250m", memory = "512Mi" }
            limits   = { cpu = "1", memory = "1Gi" }
          }
          readiness_probe {
            http_get {
              path = "/readyz"
              port = 8000
            }
            initial_delay_seconds = 5
            period_seconds        = 10
            timeout_seconds       = 3
            failure_threshold     = 3
          }
          liveness_probe {
            http_get {
              path = "/livez"
              port = 8000
            }
            initial_delay_seconds = 15
            period_seconds        = 20
            timeout_seconds       = 3
            failure_threshold     = 3
          }
        }
      }
    }
  }

  depends_on = [
    kubernetes_manifest.firecracker_sandbox_crd,
    kubernetes_cluster_role_binding.control_plane,
  ]
}

# ---------- Kubernetes: 控制面 Service ----------

resource "kubernetes_service" "control_plane" {
  metadata {
    name      = "sandbox-control-plane"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
    labels    = { app = "sandbox-control-plane" }
  }
  spec {
    selector = { app = "sandbox-control-plane" }
    port {
      name        = "metrics"
      port        = 80
      target_port = 8000
      protocol    = "TCP"
    }
    type = "ClusterIP"
  }
}

resource "kubernetes_pod_disruption_budget_v1" "control_plane" {
  metadata {
    name      = "sandbox-control-plane"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
  spec {
    min_available = "1"
    selector {
      match_labels = { app = "sandbox-control-plane" }
    }
  }
}

# ---------- Kubernetes: node-agent DaemonSet(Firecracker 沙盒节点专用) ----------

resource "kubernetes_daemon_set_v1" "node_agent" {
  metadata {
    name      = "node-agent"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
  spec {
    selector { match_labels = { app = "node-agent" } }
    # Host-systemd VMMs survive Pod replacement. Keep OnDelete so the first
    # migration from legacy Pod-cgroup VMMs and secret/runtime changes remain
    # an explicit, per-node checkpoint/drain operation.
    strategy {
      type = "OnDelete"
    }
    template {
      metadata {
        labels = { app = "node-agent" }
        annotations = {
          # 密钥轮换时触发滚动重启
          "sandbox.platform/node-agent-auth-sha256" = sha256(random_password.node_agent_auth.result)
        }
      }
      spec {
        service_account_name = kubernetes_service_account.node_agent.metadata[0].name
        # 只调度到 Firecracker 沙盒节点
        node_selector = { sandbox = "true" }
        toleration {
          key      = "dedicated"
          operator = "Equal"
          value    = "sandbox"
          effect   = "NoSchedule"
        }
        # 需要 hostNetwork 才能操作 tap/iptables。
        # hostPID:VMM 由宿主 systemd 托管(sbx.slice 下的 transient service),node-agent 经
        # nsenter -t 1 调用宿主 helper,才能做到 node-agent Pod 重建时 microVM 不中断
        # (2026-10-16 真机实测 Pod 替换 22s 期间 guest 持续运行)。容器本身已是 privileged,
        # hostPID 带来的额外暴露有限;其余宿主执行面隔离(HMAC、来源 CIDR、绑定管理 IP、
        # guest iptables 隔离、路径校验)全部保留。
        host_network = true
        host_pid     = true
        # 需要特权容器操作 KVM/tap/iptables
        container {
          name              = "agent"
          image             = var.node_agent_image
          image_pull_policy = "Always"
          command           = ["python3", "/app/main.py"]
          port {
            name           = "metrics"
            container_port = 8002
            host_port      = 8002
          }
          env {
            name  = "NODE_AGENT_PORT"
            value = "8002"
          }
          # ---- 宿主执行面安全(V2401449830)----
          # 只绑节点主网卡 IP(管理面),不再 0.0.0.0;心跳上报同一地址。
          env {
            name = "NODE_AGENT_LISTEN_HOST"
            value_from {
              field_ref { field_path = "status.hostIP" }
            }
          }
          env {
            name = "NODE_ADVERTISE_IP"
            value_from {
              field_ref { field_path = "status.hostIP" }
            }
          }
          # 受保护路由来源白名单(空值 node-agent 会拒绝启动);guest tap 网段永久拒绝。
          env {
            name  = "ALLOWED_CALLER_CIDR"
            value = local.node_agent_allowed_caller_cidrs
          }
          env {
            name = "DENIED_CALLER_CIDR"
            # tap_idx<=255 用 172.18.x,>255 映射到 172.19.x(见 node-agent _tap_addresses)
            value = "172.18.0.0/16,172.19.0.0/16"
          }
          # 控制面 ↔ node-agent HMAC 密钥(缺失则 node-agent 拒绝启动)
          env {
            name = "NODE_AGENT_AUTH_KEY"
            value_from {
              secret_key_ref {
                name = kubernetes_secret.node_agent_auth.metadata[0].name
                key  = "NODE_AGENT_AUTH_KEY"
              }
            }
          }
          # 测试钩子(/reclaim/simulate、/reclaim/reset)生产关闭
          env {
            name  = "NODE_AGENT_ENABLE_TEST_HOOKS"
            value = var.node_agent_enable_test_hooks ? "1" : "0"
          }
          # 启动时安装 guest 隔离 iptables 规则(SBX-GUEST-IN / SBX-GUEST-FWD)
          env {
            name  = "NODE_AGENT_GUEST_FIREWALL"
            value = "1"
          }
          env {
            name  = "SBX_BASE"
            value = "/var/lib/sbx"
          }
          env {
            name  = "FC_BIN"
            value = "/usr/local/bin/firecracker"
          }
          env {
            name  = "JAILER_BIN"
            value = "/usr/local/bin/firecracker-jailer"
          }
          env {
            name  = "VMM_LAUNCH_MODE"
            value = "host-systemd"
          }
          env {
            name  = "VMM_USE_JAILER"
            value = "1"
          }
          env {
            name  = "HOST_VMM_CTL"
            value = "/usr/local/sbin/sbx-vmm-runtime"
          }
          env {
            name  = "HOST_STATE_CTL"
            value = "/usr/local/sbin/sbx-state-volume"
          }
          env {
            name  = "AWS_REGION"
            value = var.region
          }
          env {
            name = "NODE_ID"
            value_from {
              field_ref { field_path = "spec.nodeName" }
            }
          }
          env {
            name  = "SNAPSHOT_S3_BUCKET"
            value = local.snapshot_bucket
          }
          # P0-3: 心跳注册表名(node-agent 定期写本节点 free_mem/vm_count/last_seen)
          env {
            name  = "DYNAMODB_NODES_TABLE"
            value = local.dynamodb_nodes
          }
          env {
            name  = "DYNAMODB_TABLE"
            value = local.dynamodb_table
          }
          env {
            name  = "DYNAMODB_EVENTS_TABLE"
            value = local.dynamodb_events
          }
          env {
            name  = "RECLAIM_AUTO_EVACUATE"
            value = var.reclaim_auto_evacuate ? "1" : "0"
          }
          env {
            name  = "RECLAIM_SNAPSHOT_CONCURRENCY"
            value = tostring(var.reclaim_snapshot_concurrency)
          }
          env {
            name  = "RECLAIM_BUDGET_S"
            value = tostring(var.reclaim_budget_s)
          }
          env {
            name  = "RECLAIM_COMMIT_RESERVE_S"
            value = tostring(var.reclaim_commit_reserve_s)
          }
          env {
            name  = "BALLOON_FREE_PAGE_REPORTING"
            value = var.balloon_free_page_reporting ? "1" : "0"
          }
          env {
            name  = "BALLOON_STATS_INTERVAL_S"
            value = tostring(var.balloon_stats_interval_s)
          }
          env {
            name  = "BALLOON_AUTO_RECLAIM"
            value = var.balloon_auto_reclaim ? "1" : "0"
          }
          env {
            name  = "BALLOON_RECLAIM_HIGH"
            value = tostring(var.balloon_reclaim_high)
          }
          env {
            name  = "BALLOON_RECLAIM_LOW"
            value = tostring(var.balloon_reclaim_low)
          }
          env {
            name  = "VMM_PIN_VCPUS"
            value = var.vmm_pin_vcpus ? "true" : "false"
          }
          env {
            name  = "NODE_AGENT_VCPU_OVERCOMMIT_RATIO"
            value = tostring(var.vcpu_overcommit_ratio)
          }
          env {
            name  = "CLOUD_INIT_STATUS_PATH"
            value = "/host/var/lib/cloud/data/status.json"
          }
          env {
            name  = "NODE_BOOTSTRAP_WAIT_S"
            value = "900"
          }
          env {
            name  = "NODE_STABILITY_MIN_AGE_S"
            value = "180"
          }
          # Pod labels are not Node labels. The agent uses NODE_ID plus a
          # minimal get-nodes RBAC grant to read the recovery role/group from
          # its own Kubernetes Node object.
          env {
            name  = "OTEL_SERVICE_NAME"
            value = "sandbox-node-agent"
          }
          env {
            name  = "OTEL_EXPORTER_OTLP_ENDPOINT"
            value = local.p2_enabled ? local.otlp_http_endpoint : ""
          }
          security_context {
            privileged = true
          }
          volume_mount {
            name       = "dev"
            mount_path = "/dev"
          }
          volume_mount {
            name              = "sbx-data"
            mount_path        = "/var/lib/sbx"
            mount_propagation = "Bidirectional"
          }
          volume_mount {
            name       = "firecracker-bin"
            mount_path = "/usr/local/bin/firecracker"
            read_only  = true
          }
          # jailer 把 API socket 放在宿主 /srv/jailer/<exec>/<id>/root/run。
          # node-agent 需要访问该 UDS，并在 Pod 重建后据此恢复 _VMS。
          volume_mount {
            name       = "jailer-root"
            mount_path = "/srv/jailer"
          }
          # B2: rootfs 模板 + guest kernel 在宿主 /opt/sbx,node-agent 需挂入做 CoW 源
          # 只读:node-agent 只从模板 CoW 复制,从不写 /opt/sbx(防模板/kernel 被篡改投毒)
          volume_mount {
            name       = "fc-assets"
            mount_path = "/opt/sbx"
            read_only  = true
          }
          volume_mount {
            name       = "cloud-init-data"
            mount_path = "/host/var/lib/cloud/data"
            read_only  = true
          }
          # VMM 由宿主 PID 1 创建独立 systemd service/cgroup，不再是此 Pod 的
          # 子进程。Pod 重建不会杀 live sandbox；这里仍只给 agent 自身 request，
          # 每个 guest 的 MemoryMax 由宿主 runtime 按 mem_mib 单独设置。
          resources {
            requests = { cpu = "100m", memory = "256Mi" }
            # 内存上限:防止被敌对 guest 的 exec 回包等输入撑爆宿主(finding #6)。
            # exec 回包已有 MAX_EXEC_OUTPUT_BYTES(16MiB)硬上限;2Gi 为宽松上限,仅防失控,不是容量规划值。
            limits = { memory = "2Gi" }
          }
          readiness_probe {
            http_get {
              path = "/readyz"
              port = 8002
            }
            initial_delay_seconds = 10
            period_seconds        = 10
            timeout_seconds       = 3
            failure_threshold     = 3
          }
          liveness_probe {
            http_get {
              path = "/livez"
              port = 8002
            }
            initial_delay_seconds = 20
            period_seconds        = 20
            timeout_seconds       = 3
            failure_threshold     = 3
          }
          startup_probe {
            http_get {
              path = "/livez"
              port = 8002
            }
            period_seconds    = 10
            timeout_seconds   = 3
            failure_threshold = 120
          }
        }
        volume {
          name = "dev"
          host_path { path = "/dev" }
        }
        volume {
          name = "sbx-data"
          host_path {
            path = "/var/lib/sbx"
            type = "DirectoryOrCreate"
          }
        }
        volume {
          name = "firecracker-bin"
          host_path {
            path = "/usr/local/bin/firecracker"
            type = "File"
          }
        }
        volume {
          name = "jailer-root"
          host_path {
            path = "/srv/jailer"
            type = "DirectoryOrCreate"
          }
        }
        volume {
          name = "fc-assets"
          host_path {
            path = "/opt/sbx"
            type = "DirectoryOrCreate"
          }
        }
        volume {
          name = "cloud-init-data"
          host_path {
            path = "/var/lib/cloud/data"
            type = "DirectoryOrCreate"
          }
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = var.balloon_reclaim_low < var.balloon_reclaim_high
      error_message = "balloon_reclaim_low must be lower than balloon_reclaim_high (hysteresis)."
    }
  }
}

# ---------- Kubernetes: ingress-nginx(共享 NLB) ----------
# 若 phase3 已装则设 create_ingress_nginx=false 跳过

variable "create_ingress_nginx" {
  type    = bool
  default = true
}

# 私有部署下默认不装 ingress-nginx(访问走 SSM 端口转发 + kubectl port-forward);
# private_ingress_nginx=true 时才装,且只建 internal、源网段限于 VPC CIDR 的 NLB。
resource "helm_release" "ingress_nginx" {
  count            = var.create_ingress_nginx && (!local.private_deployment || var.private_ingress_nginx) ? 1 : 0
  name             = "ingress-nginx"
  repository       = "https://kubernetes.github.io/ingress-nginx"
  chart            = "ingress-nginx"
  namespace        = "ingress-nginx"
  create_namespace = true
  set {
    name  = "controller.service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-type"
    value = "nlb"
  }
  set {
    name  = "controller.ingressClassResource.default"
    value = "true"
  }
  set {
    name  = "controller.nodeSelector.workload-tier"
    value = "system"
  }
  # 私有部署:只建 internal NLB,源网段限于 VPC CIDR(默认部署不加这些 set,release 无变化)
  dynamic "set" {
    for_each = local.private_deployment ? {
      "controller.service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-internal" = "true"
      "controller.service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-scheme"   = "internal"
      "controller.service.loadBalancerSourceRanges"                                                = "{${join(",", local.lb_allowed_cidrs)}}"
    } : {}
    content {
      name  = set.key
      value = set.value
      type  = "string"
    }
  }
  depends_on = [kubernetes_manifest.internal_lb_only_binding]
}

# ---------- 控制面 Ingress(生产外部访问) ----------
# 通过 ingress-nginx 暴露控制面 API，支持从集群外直接访问。
# 访问地址: https://api.sbx.<sandbox_domain>
# 生产应配 ACM 证书 + Route53；POC 用 HTTP 或 kubectl port-forward。

variable "expose_control_plane" {
  type        = bool
  default     = false
  description = "是否通过 Ingress 对外暴露控制面 API（生产需同时配置 TLS + API_KEYS Secret）"
}

resource "kubernetes_ingress_v1" "control_plane" {
  count = var.expose_control_plane ? 1 : 0

  lifecycle {
    precondition {
      condition     = !local.private_deployment || (var.create_ingress_nginx && var.private_ingress_nginx)
      error_message = "私有部署下默认不装 ingress-nginx;expose_control_plane=true 需要同时设 private_ingress_nginx=true(且 create_ingress_nginx=true,只会建 internal NLB),或改用 kubectl port-forward。"
    }
  }

  metadata {
    name      = "sandbox-control-plane"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
    annotations = {
      "nginx.ingress.kubernetes.io/rewrite-target" = "/"
      # ⚠️  生产必须开启 TLS，否则 API_KEYS 在传输中明文暴露：
      #   "nginx.ingress.kubernetes.io/ssl-redirect"    = "true"
      #   "nginx.ingress.kubernetes.io/force-ssl-redirect" = "true"
      #   "cert-manager.io/cluster-issuer"              = "letsencrypt-prod"
    }
  }

  spec {
    ingress_class_name = "nginx"
    rule {
      # sandbox_domain 应传入完整子域，例如 sbx.example.com
      # 则控制面访问地址为 api.sbx.example.com
      host = "api.${var.sandbox_domain}"
      http {
        path {
          path      = "/"
          path_type = "Prefix"
          backend {
            service {
              name = kubernetes_service.control_plane.metadata[0].name
              port { number = 80 }
            }
          }
        }
      }
    }
  }
}

# ---------- Outputs ----------

output "control_plane_service" {
  value = "http://${kubernetes_service.control_plane.metadata[0].name}.${kubernetes_namespace.sandbox_system.metadata[0].name}.svc.cluster.local"
}

output "control_plane_ingress_host" {
  value = var.expose_control_plane ? "https://api.${var.sandbox_domain} (需配 DNS CNAME → NLB + TLS + API_KEYS Secret)" : "disabled (use kubectl port-forward)"
}

output "sandbox_control_plane_role_arn" {
  value = aws_iam_role.control_plane.arn
}

output "node_agent_role_arn" {
  value = aws_iam_role.node_agent.arn
}

output "snapshot_bucket" {
  value = local.snapshot_bucket
}
