# 私有部署回归测试(只 plan,不创建资源;需要可读 AWS 凭证,data source 会访问 AWS API;Terraform >= 1.11)。
#   cd terraform/phase3 && terraform init && terraform test
# 覆盖:默认拓扑不变、私有拓扑无公网暴露、组合校验(含 -target 场景所依赖的 deploy_guard)。

variables {
  rootfs_s3_uri      = "s3://example-bucket/rootfs/amd64/min-rootfs.tar.gz"
  kubernetes_version = "1.37"
}

run "default_node_subnets_public" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
  }

  # 子网 ID 在 plan 阶段未知;用固定 ID 覆盖,才能断言节点组用的是哪类子网(需要 Terraform >= 1.11)。
  override_resource {
    target          = module.vpc.aws_subnet.public
    override_during = plan
    values          = { id = "subnet-public" }
  }
  override_resource {
    target          = module.vpc.aws_subnet.private
    override_during = plan
    values          = { id = "subnet-private" }
  }

  assert {
    condition     = local.node_subnet_ids == ["subnet-public", "subnet-public", "subnet-public"]
    error_message = "默认部署节点组应在公有子网(原行为)"
  }
}

run "default_topology_unchanged" {
  command = plan

  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
  }
  assert {
    condition     = alltrue([for s in module.vpc.public_subnet_objects : s.map_public_ip_on_launch])
    error_message = "默认部署公有子网应自动分配公网 IP(原行为)"
  }
  assert {
    condition     = length(module.vpc.natgw_ids) == 0
    error_message = "默认部署不应创建 NAT"
  }
  assert {
    condition     = length(aws_vpc_endpoint.interface) == 0 && length(aws_vpc_endpoint.gateway) == 0 && length(aws_instance.jump_host) == 0
    error_message = "默认部署不应创建 VPC endpoint / 跳板"
  }
  assert {
    condition     = length(local.node_ssm_policy) == 0
    error_message = "默认部署不应给节点加 SSM 策略"
  }
  assert {
    condition     = output.cluster_endpoint == null && output.ssm_jump_host_id == null && output.ssm_port_forward_command == null
    error_message = "默认部署新 output 应为 null(无 output 变化)"
  }
}

run "private_node_subnets_private" {
  command = plan
  variables {
    endpoint_public_access   = false
    nodes_in_private_subnets = true
    enable_nat_gateway       = true
  }

  # 子网 ID 在 plan 阶段未知;用固定 ID 覆盖,才能断言节点组用的是哪类子网(需要 Terraform >= 1.11)。
  override_resource {
    target          = module.vpc.aws_subnet.public
    override_during = plan
    values          = { id = "subnet-public" }
  }
  override_resource {
    target          = module.vpc.aws_subnet.private
    override_during = plan
    values          = { id = "subnet-private" }
  }

  assert {
    condition     = local.node_subnet_ids == ["subnet-private", "subnet-private", "subnet-private"]
    error_message = "私有部署节点组应在私有子网"
  }
}

run "private_topology_no_public_exposure" {
  command = plan

  variables {
    endpoint_public_access   = false
    nodes_in_private_subnets = true
    enable_nat_gateway       = true
    enable_vpc_endpoints     = true
    create_ssm_jump_host     = true
    recovery_standby_enabled = true
  }

  assert {
    condition = alltrue(concat(
      [for s in module.vpc.public_subnet_objects : !s.map_public_ip_on_launch],
      [for s in module.vpc.private_subnet_objects : !s.map_public_ip_on_launch],
    ))
    error_message = "私有部署任何子网都不应自动分配公网 IP"
  }
  assert {
    condition     = aws_instance.jump_host[0].associate_public_ip_address == false
    error_message = "跳板不应有公网 IP"
  }
  assert {
    condition     = length(module.vpc.natgw_ids) == 1
    error_message = "私有部署只应有单个 NAT"
  }
  assert {
    condition = alltrue([
      for r in aws_security_group.vpc_endpoints[0].ingress : r.cidr_blocks == tolist(["10.0.0.0/16"])
    ])
    error_message = "interface endpoint 安全组只允许 VPC CIDR"
  }
  assert {
    condition     = !contains(keys(aws_vpc_endpoint.interface), "ec2messages")
    error_message = "默认不应创建 ec2messages endpoint"
  }
  assert {
    condition     = local.node_ssm_policy["ssm_core"] == "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
    error_message = "私有部署节点应自动获得 SSM 策略"
  }
}

run "reject_omitted_public_cidrs" {
  command         = plan
  expect_failures = [data.aws_partition.deploy_guard]
}

# 兼容原有行为:过宽/空的公网 allowlist 不被拒绝,只触发 check 警告
run "wide_public_cidrs_warn_not_reject" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["0.0.0.0/0"]
  }
  expect_failures = [check.wide_public_allowlist]
}

run "split_world_cidrs_warn_not_reject" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["0.0.0.0/1", "128.0.0.0/1"]
  }
  expect_failures = [check.wide_public_allowlist]
}

run "empty_public_cidrs_warn_not_reject" {
  command = plan
  variables {
    endpoint_public_access_cidrs = []
  }
  expect_failures = [check.wide_public_allowlist]
}

run "narrow_public_cidrs_no_warning" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32", "10.0.0.0/8"]
  }
}

run "reject_private_nodes_without_nat" {
  command = plan
  variables {
    endpoint_public_access   = false
    nodes_in_private_subnets = true
  }
  expect_failures = [data.aws_partition.deploy_guard]
}

run "reject_private_nodes_without_private_endpoint" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
    endpoint_private_access      = false
    nodes_in_private_subnets     = true
    enable_nat_gateway           = true
  }
  expect_failures = [data.aws_partition.deploy_guard]
}

run "reject_jump_host_without_private_nodes" {
  command = plan
  variables {
    endpoint_public_access = false
    create_ssm_jump_host   = true
  }
  expect_failures = [data.aws_partition.deploy_guard]
}

run "reject_both_endpoints_off" {
  command = plan
  variables {
    endpoint_public_access  = false
    endpoint_private_access = false
  }
  expect_failures = [data.aws_partition.deploy_guard]
}

# kubernetes_version 必须显式传入:未传(null)或格式错误都在 plan 阶段失败,不接受空串/补丁号/范围写法
run "reject_missing_kubernetes_version" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
    kubernetes_version           = null
  }
  expect_failures = [var.kubernetes_version]
}

run "reject_malformed_kubernetes_version" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
    kubernetes_version           = "v1.37"
  }
  expect_failures = [var.kubernetes_version]
}

run "reject_blank_kubernetes_version" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
    kubernetes_version           = ""
  }
  expect_failures = [var.kubernetes_version]
}

run "reject_patch_or_range_kubernetes_version" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
    kubernetes_version           = "1.37.1"
  }
  expect_failures = [var.kubernetes_version]
}

run "reject_range_kubernetes_version" {
  command = plan
  variables {
    endpoint_public_access_cidrs = ["203.0.113.1/32"]
    kubernetes_version           = "~> 1.37"
  }
  expect_failures = [var.kubernetes_version]
}
