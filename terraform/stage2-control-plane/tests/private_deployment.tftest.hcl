# stage2 私有模式回归测试:全部 provider 用 mock,不访问 AWS / Kubernetes(Terraform >= 1.11)。
#   cd terraform/stage2-control-plane && terraform init && terraform test

mock_provider "aws" {}
mock_provider "kubernetes" {}
mock_provider "helm" {}
mock_provider "null" {}
mock_provider "random" {}

variables {
  litellm_master_key      = "test-master-key"
  sandbox_image           = "example/sandbox:test"
  control_plane_image     = "example/control-plane:test"
  node_agent_image        = "example/node-agent:test"
  install_karpenter       = true
  karpenter_chart_version = "1.15.3"
}

override_data {
  target = data.aws_vpc.cluster
  values = {
    id                      = "vpc-test"
    cidr_block              = "10.0.0.0/16"
    cidr_block_associations = [{ association_id = "a", cidr_block = "10.0.0.0/16", state = "associated" }]
  }
}

run "default_public_topology" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = {}
      vpc_config            = [{ endpoint_public_access = true, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  assert {
    condition     = !local.private_deployment && !local.private_nodes
    error_message = "默认拓扑不应进入私有模式"
  }
  assert {
    condition     = length(helm_release.ingress_nginx) == 1 && length(kubernetes_manifest.internal_lb_only_policy) == 0
    error_message = "默认拓扑应保持原行为:装 ingress-nginx,不装 LB admission policy"
  }
  assert {
    condition     = local.karpenter_subnet_tag == "kubernetes.io/role/elb"
    error_message = "默认拓扑 Karpenter 应沿用公有子网"
  }
  assert {
    condition     = !contains(keys(null_resource.karpenter_nodepools[0].triggers), "subnet_tag")
    error_message = "默认拓扑 Karpenter triggers 不应变化"
  }
}

run "private_nodes_topology" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = { "sandbox.memorion.ai/node-subnets" = "private" }
      vpc_config            = [{ endpoint_public_access = false, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  assert {
    condition     = local.private_deployment && local.private_nodes
    error_message = "私有节点拓扑应自动进入私有模式"
  }
  assert {
    condition     = length(helm_release.ingress_nginx) == 0
    error_message = "私有模式默认不应安装 ingress-nginx"
  }
  assert {
    condition     = length(kubernetes_manifest.internal_lb_only_policy) == 1 && length(kubernetes_manifest.internal_lb_only_binding) == 1
    error_message = "私有模式应安装 LB admission policy + binding"
  }
  assert {
    condition     = local.lb_allowed_cidrs == tolist(["10.0.0.0/16"]) && local.lb_allowed_cidrs_cel == "['10.0.0.0/16']"
    error_message = "LB 源网段只允许 VPC CIDR"
  }
  assert {
    condition     = local.karpenter_subnet_tag == "kubernetes.io/role/internal-elb"
    error_message = "私有节点拓扑 Karpenter 应放私有子网"
  }
}

run "private_api_public_nodes" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = {}
      vpc_config            = [{ endpoint_public_access = false, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  assert {
    condition     = local.private_deployment && !local.private_nodes
    error_message = "只私有 API 时应开启 LB 控制,但节点拓扑仍是公有"
  }
  assert {
    condition     = local.karpenter_subnet_tag == "kubernetes.io/role/elb"
    error_message = "只私有 API(无 NAT 私有子网)时 Karpenter 不应放私有子网"
  }
}

run "private_ingress_nginx_opt_in" {
  command = plan

  variables {
    private_ingress_nginx = true
  }

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = { "sandbox.memorion.ai/node-subnets" = "private" }
      vpc_config            = [{ endpoint_public_access = false, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  assert {
    condition     = length(helm_release.ingress_nginx) == 1
    error_message = "opt-in 时应安装 ingress-nginx"
  }
  assert {
    condition = alltrue([
      for k, v in {
        "controller.service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-internal" = "true"
        "controller.service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-scheme"   = "internal"
        "controller.service.loadBalancerSourceRanges"                                                = "{10.0.0.0/16}"
      } : contains([for s in helm_release.ingress_nginx[0].set : "${s.name}=${s.value}"], "${k}=${v}")
    ])
    error_message = "opt-in 的 ingress-nginx 必须是 internal NLB 且源网段只含 VPC CIDR"
  }
}

run "reject_karpenter_private_without_private_nodes" {
  command = plan

  variables {
    karpenter_private_subnets = true
  }

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = {}
      vpc_config            = [{ endpoint_public_access = false, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  expect_failures = [null_resource.karpenter_nodepools]
}

run "reject_expose_control_plane_without_private_nginx" {
  command = plan

  variables {
    expose_control_plane = true
  }

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = { "sandbox.memorion.ai/node-subnets" = "private" }
      vpc_config            = [{ endpoint_public_access = false, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  expect_failures = [kubernetes_ingress_v1.control_plane]
}

run "reject_karpenter_install_without_chart_version" {
  command = plan

  variables {
    karpenter_chart_version = null
  }

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = {}
      vpc_config            = [{ endpoint_public_access = true, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  expect_failures = [helm_release.karpenter_crd]
}

run "karpenter_crd_installed_before_controller" {
  command = plan

  override_data {
    target = data.aws_eks_cluster.main
    values = {
      endpoint              = "https://ABC.gr7.us-east-1.eks.amazonaws.com"
      certificate_authority = [{ data = "dGVzdA==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/ABC" }] }]
      tags                  = {}
      vpc_config            = [{ endpoint_public_access = true, endpoint_private_access = true, vpc_id = "vpc-test" }]
    }
  }

  assert {
    condition     = helm_release.karpenter_crd[0].chart == "karpenter-crd" && helm_release.karpenter_crd[0].version == "1.15.3" && helm_release.karpenter[0].skip_crds
    error_message = "CRD 应由 karpenter-crd chart 管理,控制器 chart 跳过 CRD"
  }
}
