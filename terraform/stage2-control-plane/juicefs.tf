# JuiceFS 基础设施 —— workspace 持久化（方案 B）
#
# 架构：
#   /workspace  = JuiceFS 客户端在 guest 内运行，数据落 S3，元数据落 ElastiCache Redis
#
# 隔离(Continuum #2 / CWE-653)：这里的 Redis/桶是共享基础设施，绝不下发给 guest。
#   node-agent 不再向 guest 注入任何 JuiceFS 地址/口令，且 JUICEFS_ENABLED=true 时拒绝启动
#   (需要宿主侧按租户挂载的实现)。本文件只创建基础设施，Redis 默认没有任何入站来源，
#   且不再创建被 node-agent 消费的 ConfigMap。详见 docs/deploy.md「JuiceFS 安全配置」。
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

variable "juicefs_redis_allowed_cidrs" {
  type        = list(string)
  default     = []
  description = "允许访问共享 JuiceFS Redis 的网段(仅宿主侧 provisioner)。不得包含 sandbox 节点网段或整个 VPC，否则 guest 经 NAT 可达。"
  validation {
    condition     = !contains(var.juicefs_redis_allowed_cidrs, "0.0.0.0/0")
    error_message = "juicefs_redis_allowed_cidrs 不能包含 0.0.0.0/0。"
  }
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

  # 默认无入站：guest 流量 MASQUERADE 成节点 IP，SG 无法区分 guest 与宿主，
  # 因此不能放行 VPC 或 sandbox 节点网段。仅在宿主侧 provisioner 所在的独立网段显式放行。
  dynamic "ingress" {
    for_each = length(var.juicefs_redis_allowed_cidrs) > 0 ? [1] : []
    content {
      from_port   = 6379
      to_port     = 6379
      protocol    = "tcp"
      cidr_blocks = var.juicefs_redis_allowed_cidrs
    }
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
  # SET：存量无口令的组加 auth_token 时立即拒绝匿名访问(默认 ROTATE 会继续接受无口令连接)
  auth_token_update_strategy = "SET"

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
