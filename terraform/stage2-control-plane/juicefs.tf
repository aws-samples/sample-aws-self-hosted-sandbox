# JuiceFS 基础设施 —— workspace 持久化（方案 B）
#
# 架构：
#   /workspace  = JuiceFS 客户端在 guest 内运行，数据落 S3，元数据落 ElastiCache Redis
#
# 隔离(Continuum #2 / CWE-653)：这里的 Redis/桶是共享基础设施，绝不下发给 guest。
#   node-agent 只给 guest 注入"本沙盒专属卷"的 rediss:// 元数据 URL(带 AUTH 口令)，
#   来源是宿主上的 {JUICEFS_VOLUME_DIR}/{sandbox_id}.url，由宿主侧 provisioner 为每个
#   租户/沙盒单独 format 的卷(独立元数据引擎 + 独立 S3 前缀/凭据)。没有该文件就不挂。
#   Redis ACL 无法按 DB 号隔离，所以租户间不能共用同一个 Redis 元数据引擎。
#   详见 docs/deploy.md「JuiceFS 安全配置」。
#   快照只含 vm.mem + vm.snapshot（不含 rootfs/workspace 磁盘）
#   跨机 resume 后 JuiceFS 自动重连 S3（无需复制磁盘文件）
#
# suspend 前必须 flush JuiceFS 脏页（writeback 模式），否则可能丢最近几秒写入。
#
# 用法：
#   默认关闭（enable_juicefs=false），需要显式开启：
#   terraform apply -var="enable_juicefs=true" ...

variable "enable_juicefs" {
  type        = bool
  default     = false
  description = "启用 JuiceFS workspace（方案 B：workspace 在 S3，快照不含磁盘）"
}

variable "juicefs_redis_node_type" {
  type        = string
  default     = ""
  description = "JuiceFS 元数据 Redis(ElastiCache)节点类型。留空使用 cache.t4g.micro。"
}

locals {
  # 元数据服务与 sandbox 数据节点架构无关，默认使用最小 Graviton 规格。
  juicefs_redis_node_type = var.juicefs_redis_node_type != "" ? var.juicefs_redis_node_type : "cache.t4g.micro"
}

# ---------- JuiceFS workspace S3 桶 ----------

resource "aws_s3_bucket" "juicefs" {
  count  = var.enable_juicefs ? 1 : 0
  bucket = "${var.cluster_name}-juicefs-${local.account_id}"
  tags   = { Project = "claude-sbx-poc", Purpose = "juicefs-workspace" }
}

resource "aws_s3_bucket_lifecycle_configuration" "juicefs" {
  count  = var.enable_juicefs ? 1 : 0
  bucket = aws_s3_bucket.juicefs[0].id
  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"
    filter { prefix = "" }
    abort_incomplete_multipart_upload { days_after_initiation = 7 }
  }
}

# ---------- ElastiCache Redis（JuiceFS 元数据引擎）----------

resource "aws_elasticache_subnet_group" "juicefs" {
  count      = var.enable_juicefs ? 1 : 0
  name       = "${var.cluster_name}-juicefs"
  subnet_ids = data.aws_subnets.private.ids
}

resource "aws_security_group" "juicefs_redis" {
  count       = var.enable_juicefs ? 1 : 0
  name        = "${var.cluster_name}-juicefs-redis"
  description = "JuiceFS Redis metadata engine"
  vpc_id      = data.aws_vpc.cluster.id

  ingress {
    from_port = 6379
    to_port   = 6379
    protocol  = "tcp"
    # guest 流量 MASQUERADE 成宿主 IP，SG 区分不了 guest 与宿主；
    # 访问控制靠 AUTH(auth_token)+TLS，且该口令从不进入 guest。
    cidr_blocks = [data.aws_vpc.cluster.cidr_block]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Project = "claude-sbx-poc" }
}

resource "aws_elasticache_replication_group" "juicefs" {
  count = var.enable_juicefs ? 1 : 0

  replication_group_id       = "${var.cluster_name}-jfs"
  description                = "JuiceFS metadata engine for sandbox workspaces"
  node_type                  = local.juicefs_redis_node_type
  num_cache_clusters         = 1 # POC 单节点；生产改为 2（multi-AZ）
  engine_version             = "7.1"
  port                       = 6379
  subnet_group_name          = aws_elasticache_subnet_group.juicefs[0].name
  security_group_ids         = [aws_security_group.juicefs_redis[0].id]
  at_rest_encryption_enabled = true
  transit_encryption_enabled = true # 生产默认开启（防同 VPC 旁路窃听 /workspace 元数据）
  # Redis AUTH：没有口令的连接一律拒绝（guest 经 NAT 能连到这个端口）。
  # 客户端用 rediss://:<token>@<endpoint>:6379/<db>。
  auth_token = random_password.juicefs_redis_auth[0].result

  tags = { Project = "claude-sbx-poc" }
}

resource "random_password" "juicefs_redis_auth" {
  count   = var.enable_juicefs ? 1 : 0
  length  = 48
  special = false # ElastiCache auth_token 不允许 @ " / 等字符
}

# ---------- node-agent IAM：加 JuiceFS S3 访问权限 ----------

resource "aws_iam_role_policy" "node_agent_juicefs" {
  count = var.enable_juicefs ? 1 : 0
  name  = "node-agent-juicefs-s3"
  role  = aws_iam_role.node_agent.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject",
        "s3:ListBucket", "s3:ListMultipartUploadParts",
      "s3:AbortMultipartUpload"]
      Resource = [
        aws_s3_bucket.juicefs[0].arn,
        "${aws_s3_bucket.juicefs[0].arn}/*",
      ]
    }]
  })
}

# ---------- ConfigMap 补充 JuiceFS 配置 ----------

resource "kubernetes_config_map" "juicefs" {
  count = var.enable_juicefs ? 1 : 0
  metadata {
    name      = "juicefs-config"
    namespace = kubernetes_namespace.sandbox_system.metadata[0].name
  }
  # 不放共享 Redis URL/桶：node-agent 不会把它们下发给 guest，按沙盒卷见 JUICEFS_VOLUME_DIR。
  data = {
    JUICEFS_ENABLED    = "true"
    JUICEFS_VOLUME_DIR = "/etc/sbx/juicefs-volumes"
    AWS_REGION         = var.region
  }
}

# ---------- Outputs ----------

output "juicefs_bucket" {
  value = var.enable_juicefs ? aws_s3_bucket.juicefs[0].id : "disabled"
}

output "juicefs_redis_endpoint" {
  value = var.enable_juicefs ? aws_elasticache_replication_group.juicefs[0].primary_endpoint_address : "disabled"
}

# 仅供宿主侧 provisioner / 运维使用，绝不能写进 guest 的 cmdline 或 rootfs。
output "juicefs_redis_auth_token" {
  value     = var.enable_juicefs ? random_password.juicefs_redis_auth[0].result : ""
  sensitive = true
}
