# AWS Self-Hosted AI Agent Sandbox Platform

> Build your own Fly.io-style Firecracker microVM sandbox on AWS — lower cost, full control, data stays in your account.

[中文 / Chinese](README.md) · **English**

---

> [!CAUTION]
> **Multi-tenant deployments: read before running untrusted code**
>
> - **Deployments built from any commit before [`2ea68f2`](https://github.com/aws-samples/sample-aws-self-hosted-sandbox/commit/2ea68f2) ([PR #31](https://github.com/aws-samples/sample-aws-self-hosted-sandbox/pull/31), V2401449830) are exposed to cross-tenant root RCE.**
>   In those versions node-agent runs as root on `0.0.0.0:8002` with no authentication and an allow-all caller gate. Code inside any sandbox can reach it through the tap gateway and run commands as root in other tenants' microVMs, destroy / suspend / resume them, and write arbitrary files on the host as root. Guests can also reach IMDS and read the node role's credentials.
>   Do not run untrusted or multi-tenant workloads on these versions. Upgrade the control plane and node-agent together. This is a breaking change: the new node-agent rejects unsigned requests, so an old control plane gets 401 from it. Restarting the node-agent DaemonSet also stops the microVMs on that node, so suspend or drain sandboxes first.
> - **From `2ea68f2` on, node-agent must not run multi-tenant unless both of these are in place:**
>   1. **HMAC-SHA256 request signing**: `NODE_AGENT_AUTH_KEY` (or `NODE_AGENT_AUTH_KEY_FILE`, at least 32 bytes) set to the same value on the control plane and on every node-agent. node-agent refuses to start without it. stage2 Terraform generates the key into a Kubernetes Secret.
>   2. **`ALLOWED_CALLER_CIDR` set to the control-plane Pod CIDR**: only the range control-plane Pods actually get addresses from (with VPC CNI, the subnets of the system node group). An empty value denies every caller and node-agent refuses to start. The guest tap range `172.18.0.0/16` is always denied.
> - **The stage2 default is wider than the control-plane Pod CIDR.** If `node_agent_allowed_caller_cidrs` is left empty, stage2 uses the whole cluster VPC CIDR, because in the sample VPC the system and sandbox nodes share subnets. For multi-tenant use, run control-plane Pods in subnets that sandbox nodes do not use, and set `node_agent_allowed_caller_cidrs` to those subnets.
> - Keep `NODE_AGENT_GUEST_FIREWALL=1` and `NODE_AGENT_ENABLE_TEST_HOOKS=0` (both are the defaults). Known residual risks remain even with both controls: one HMAC key is shared by all nodes, control-plane → node-agent traffic is plaintext HTTP inside the VPC, and jailer is off by default.
>
> To check a checkout: `git merge-base --is-ancestor 2ea68f2 HEAD && echo fixed || echo VULNERABLE`

### Overview

A reference implementation of an AI Agent sandbox platform on AWS, replicating Fly.io's Firecracker microVM architecture — with lower cost, full data sovereignty, and a Kubernetes-managed platform control plane. Core orchestration (reconcile / leader election / snapshot durability / observability) is verified on real hardware; remaining production-hardening items (jailer, egress policy, node-agent auth, per-tenant quotas) are tracked in [docs/fc-生产就绪-gap分析.md](docs/fc-生产就绪-gap分析.md).

- **True microVM isolation**: Each sandbox runs in an independent Firecracker guest kernel — identical behavior to bare metal
- **Host-managed Firecracker backend**: node-agent orchestrates TAP, snapshots, and API calls, while host systemd + jailer run every VMM in an independent cgroup/chroot. Snapshots land on persistent state EBS and are uploaded to S3 by default (configurable).
- **Separated control and data planes**: the control plane stays on On-Demand Graviton system nodes; Firecracker runs only on tainted sandbox nodes, using either bare-metal hosts or nested-virtualization-capable Intel x86 instances (`i7i.8xlarge` is the current default); see the [heterogeneous node-pool E2E report](docs/控制面数据面分离-i7i真机测试报告-2026-08-11.md)
- **Snapshot-driven cost control**: Idle sandboxes snapshot to persistent EBS; same-node resume is sub-second to ~1.2s on c6g.metal (0.13s warm-pool claim; `WARM_CLAIM_REQUEUE_MAX`, default 3, caps how many times a warm entry is returned to the pool after a retryable claim error), 3.5–10s on i7i in the strict E2E that includes vsock recovery
- **Fly Machines-style API**: create/wait/suspend/resume/exec/locate with idempotency, optimistic locking, capability model
- **Port exposure & dev tooling**: reach any in-VM port via `/s/{id}/{port}` (path routing, WebSocket-capable), interactive web terminal, file upload/download — all through the Portal (see API section below)
- **Custom images**: `image` field selects a prebuilt named rootfs template (e.g. `web` = demo site auto-served on :80); see [docs/自定义rootfs设计.md](docs/自定义rootfs设计.md)
- **Zero credentials in sandboxes**: Bedrock credentials live only in LiteLLM Pod's IRSA role
- **Tenant-bound API keys**: `api_keys` is a comma-separated list of `<key>:<tenant_id>`; clients send only the key (`Authorization: Bearer <key>`, never the `:<tenant_id>` suffix). A tenant key can only list and operate its own tenant's sandboxes, and create always uses the key's tenant. A bare `<key>` (= tenant `default`) is an admin key with cross-tenant and `/admin/*` access — give it only to operators / the Portal. Malformed entries are ignored (fail closed; keys must be visible ASCII with no whitespace); `ALLOW_UNAUTHENTICATED=1` is for local development only
- **Hardened node-agent host plane** (V2401449830): HMAC-signed control-plane requests on every non-health route, fail-closed caller allowlist, management-IP bind, host iptables isolating guests from the host, IMDS, other guests and other nodes' agents, and strict server-side path / S3-prefix validation
- **Platform observability**: low-cardinality Prometheus metrics, centralized JSON logs in CloudWatch, cross-component OpenTelemetry/X-Ray traces, five alert classes, an eight-panel dashboard, SHA-256 snapshot verification, AMP remote-write, and automated AMG configuration

### Use Cases

| Use Case | Description |
|---|---|
| **Claude Code** | fork/exec-heavy, file-watch-intensive, nested processes — microVM guarantees bare-metal fidelity |
| **OpenClaw / Hermes** | Conversational agents needing multi-tenant isolation and autoscaling |
| **OpenAI Codex / Code-gen Agents** | Arbitrary code execution with VM-level security boundary |
| **Long-horizon Agentic Tasks** | Pause/resume workflows, snapshot session state mid-task |
| **SaaS Sandbox Service** | Expose isolated execution to end users, multi-tenant, usage-based billing |
| **CI/CD Sandboxes** | Isolated build/test environments with full OS access |

### Portal (Demo Dashboard)

A lightweight E2B / Fly.io-style console ([`portal/`](portal/)) for demoing and observing the platform:
a global overview of all sandboxes, node capacity, warm-pool level and an event timeline, plus an API
Playground to run create / suspend / resume / exec / destroy and see each call's response and latency live.
**Runs locally** (`npm run dev` + `kubectl port-forward`), bound to 127.0.0.1 only; `PORTAL_ACCESS_TOKEN`
(at least 16 characters) is required, and all requests are rejected without it. In the browser, open `http://127.0.0.1:3000` (not `localhost`) and enter the token in the login form. See [portal/README.md](portal/README.md).

| Dashboard Overview | Sandbox Detail + Metrics |
|---|---|
| ![Portal Dashboard](docs/portal/portal-dashboard.png) | ![Sandbox Detail](docs/portal/portal-detail.png) |

> Screenshots from a live deployment (EKS + c6g.metal): summary cards, sandbox table with status badges,
> node capacity, event timeline; the detail page shows the full record plus snapshot/resume performance
> metrics (e.g. a diff snapshot writing only 5.35 MB, resume in 408 ms).

### Comparison with Alternatives

| Feature | This (AWS Self-Hosted) | E2B | Fly.io Machines | AWS AgentCore |
|---|---|---|---|---|
| **Isolation** | Firecracker microVM | Firecracker microVM | Firecracker microVM | Container (shared kernel) |
| **Bare-metal fidelity** | ✅ Highest | ✅ High | ✅ High | ❌ Container behavior gaps |
| **Custom images** | ✅ Named rootfs templates (prebuilt) | ✅ | ✅ | ❌ Restricted |
| **Arbitrary port exposure** | ✅ Path routing `/s/{id}/{port}` + shared NLB (WebSocket supported) | ✅ | ✅ | ❌ |
| **Interactive web terminal / file transfer** | ✅ Built into Portal (PTY-over-WS + base64 over exec) | ✅ | Partial | ❌ |
| **24×7 persistent** | ✅ | ✅ | ✅ | ❌ TTL enforced |
| **Snapshot suspend/resume** | ✅ sub-second to ~1.2s same-host (c6g.metal); 3.5–10s on i7i strict E2E | ✅ | ✅ | ❌ |
| **Auto-sleep / auto-wake** | ✅ Idle → `slept`; gateway request transparently resumes (opt-in via `autostop`/`autostart`) | ✅ | ✅ auto_stop/auto_start | ❌ |
| **Credential isolation** | ✅ LiteLLM IRSA gateway (verified in-cluster; in-guest wiring pending) | ✅ | ✅ | N/A |
| **Observability** | ✅ Prometheus/Alertmanager/Grafana; optional AMP + AMG | Managed | Managed | CloudWatch |
| **Data sovereignty** | ✅ Stays in your AWS account | ❌ 3rd party | ❌ 3rd party | ✅ |
| **K8s ecosystem** | Platform services run on EKS; sandboxes are not Pods | ❌ | ❌ | ❌ |
| **Min. monthly cost (2 system + 1 sandbox node)** | **~$751/mo target** (sandbox Spot + On-Demand system) | Managed pricing | Managed pricing | Per-call |

#### Auto-sleep / auto-wake (fly.io-style)

Idle sandboxes snapshot themselves to a distinct `slept` state (freeing RAM); the next request hitting the gateway `/s/{id}/{port}/` transparently resumes them (~0.13s) — no user action needed.

- **Opt-in, off by default** — reuses Fly's `services[].autostop` / `autostart` fields (or `meta.auto_sleep` / `auto_wake`). Sandboxes that don't declare them are unaffected.
- **Auto-sleep (`slept`) vs manual suspend (`suspended`) are strictly separated** — only `slept` is auto-woken by the gateway; a manually `suspended` sandbox is never resumed by a request.
- **Activity signals**: gateway HTTP traffic and `exec` refresh `last_active_at` (in-memory throttled to avoid write amplification).
- Reuses the same `lease + conditional-write + rollback` concurrency guard as manual suspend; scan loop is leader-gated (shares the reconcile/warm-pool leader lock) and re-checks idleness after acquiring the lease to avoid racing a fresh request.
- Tunables: `AUTO_SLEEP_ENABLED` / `AUTO_SLEEP_IDLE_S` (default 300s) / `AUTO_SLEEP_SCAN_S` / `AUTO_WAKE_TIMEOUT_S` / `ACTIVITY_TOUCH_MIN_S`. Implementation in `sandbox-api/autosleep.py`; e2e in `scripts/autosleep_e2e.sh`. Real-machine verified 2026-07-16 (see `docs/自动休眠-真机测试报告-2026-07-16.md`).

### Why a Sandbox Is Not a Pod

Kubernetes manages the **platform services**, not each user's execution environment. Ingress, the API
control plane, LiteLLM, and node-agent run as Pods. User code runs inside Firecracker microVMs that
node-agent starts as host processes on the sandbox nodes. In short: **Kubernetes schedules the managers;
the sandbox control plane schedules the microVMs.**

For a create request, `sandbox-control-plane` selects a data node from node-agent heartbeats and remaining
capacity, writes the sandbox state to DynamoDB, and calls that node's node-agent. The node-agent prepares
the rootfs, TAP network, and vsock, assigns vCPU and memory, and starts Firecracker. kube-scheduler sees
one node-agent DaemonSet Pod per data node; each sandbox has a lightweight CRD identity but no matching
Pod, PVC, or Service.

| Dimension | Regular Pod | Firecracker sandbox in this project |
|---|---|---|
| Kubernetes identity | Each instance is a Pod, usually created by a Deployment, Job, or another controller | Each sandbox is a lightweight CRD backed by DynamoDB state; no matching Pod exists |
| Placement | kube-scheduler uses requests, affinity, taints, and other cluster policies | The control plane selects a sandbox node from node-agent heartbeats, free memory, and VM count |
| Isolation boundary | Containers use namespaces and cgroups and normally share the node kernel | KVM supplies a virtual hardware boundary; every microVM boots its own guest kernel |
| Lifecycle | kubelet pulls an image, starts containers, and recreates them according to Pod policy | node-agent calls Firecracker APIs for create, snapshot, suspend, resume, and destroy |
| Networking | CNI assigns a Pod IP; Services and Ingress route to the Pod | Each guest uses its own TAP `/30`; traffic follows `Ingress → control plane → node-agent → guest` |
| Stateful data | Commonly attached through PV/PVC resources coordinated by Kubernetes | Each sandbox has its own rootfs and memory snapshots on the host-mounted persistent state EBS volume |
| Observability | `kubectl`, Pod conditions, probes, and container logs expose the workload directly | Kubernetes sees node-agent only; the platform must report VM state, snapshot latency, and guest health |
| Scale unit | A user environment normally adds at least one Pod and related API objects | One node-agent manages many microVMs without mapping sandbox count directly to Kubernetes object count |

This split gives long-lived, suspendable environments a lifecycle that is not defined by Pod recreation.
An idle sandbox can write a Firecracker snapshot, release VMM memory, and later continue from the same
guest state. The node can also pack workloads according to their real working sets. Kubernetes still
handles replicas, rolling updates, service discovery, and failover for the platform components.

The trade-off is that the platform must implement capabilities Kubernetes would otherwise provide:
placement, the instance state machine, network proxying, health checks, garbage collection, and recovery.
The current implementation also has two important boundaries:

- Newly created or resumed VMMs run as host-owned `sbx-vmm-<id>.service` units, outside the node-agent
  Pod cgroup. During the first upgrade, old VMMs still use the legacy Pod cgroup and must be
  checkpointed/drained before replacing node-agent. Roll out phase3 host helpers and jailer first.
  node-agent also requires Firecracker ≥ `v1.16.0` (resume depends on `vsock_override`): when
  upgrading an existing deployment, roll the hosts first (new Firecracker and new `sbx-vmm-runtime`),
  or the new node-agent will not become ready, will refuse to start or resume VMMs, and will report itself
  as draining. The host helper's `check` must also report `contract` ≥ 3 with the `strict-stop` and `strict-start` capabilities,
  so upgrading Firecracker alone is not enough. An older helper, in addition to causing the above,
  rejects the `stop-strict` verb node-agent uses, so its weaker `stop` never runs (destroy/suspend return 409 `vmm_stop_unconfirmed` and keep all files).
  Before upgrading, also drain or recreate sandboxes that were claimed from the warm pool or
  whose vsock setup failed at creation; they cannot be resumed after the upgrade (see item 14 of the notes
  in [docs/deploy.md](docs/deploy.md)).
- Same-AZ recovery now includes EBS takeover, OD standby restore, repatriation to an empty Spot node,
  old-volume cleanup, and exact OD scale-down. Cross-AZ failure still requires S3 or another cross-AZ
  authority. These runtime/auth/recycle changes have local regression coverage but have not yet been
  revalidated by a destructive FIS run on upgraded nodes.

### Architecture

```
┌─ EKS cluster ─────────────────────────────────────────────────────────┐
│                                                                       │
│  system node group (On-Demand)   sandbox data node group             │
│  Graviton m7g (2 by default)     c6g.metal or i7i.*                  │
│  ┌───────────────────────────┐    ┌────────────────────────────────┐ │
│  │ sandbox-control-plane     │HTTP│ node-agent Pod (DaemonSet)     │ │
│  │ (2 replicas, IRSA)        │───►│ hostNetwork / privileged       │ │
│  │ FirecrackerDriver         │◄───│ heartbeat / tap / snapshots    │ │
│  │ WarmPool + Reconciler     │ HB ├────────────────────────────────┤ │
│  │ Stateless → DynamoDB      │    │ Host Firecracker processes     │ │
│  └───────────────────────────┘    │  ├ microVM A (not a Pod)       │ │
│                                   │  ├ microVM B (not a Pod)       │ │
│                                   │  └ microVM N (not a Pod)       │ │
│                                   └────────────────────────────────┘ │
│  CoreDNS / LiteLLM / Ingress     taint: dedicated=sandbox           │
│       ↑ ingress-nginx (NLB)      (no ordinary Pods on data nodes)   │
│       api.sbx.<domain> (POC: use port-forward)                       │
│                                                                       │
│  DynamoDB: sandboxes / events / tap-idx / nodes / locks             │
│  Prometheus / Alertmanager / Grafana ──SigV4 remote-write──► AMP    │
│                                                    AMG ──PrivateLink─┘│
│  Fluent Bit ──► CloudWatch Logs    OTLP ──► ADOT ──► X-Ray          │
└───────────────────────────────────────────────────────────────────────┘
```

### Observability

`observability.tf` and `p2_observability.tf` support four deployment levels:

1. `enable_observability_stack=true` installs in-cluster Prometheus, Alertmanager, and Grafana,
   and discovers the control plane and node-agent automatically.
2. `enable_amp_remote_write=true` creates an AMP workspace and configures Prometheus IRSA +
   SigV4 remote-write. Level 1 must also be enabled.
3. Supplying an existing AMG workspace, VPC, subnets, and security group grants minimum AMP query
   permissions and creates an `aps-workspaces` Interface Endpoint. Terraform does not create AMG.
4. `enable_p2_observability=true` deploys Fluent Bit/CloudWatch Logs and ADOT/X-Ray, then uses a
   15-minute AMG token to upsert the datasource and dashboard. Temporary credentials are deleted.

The stack includes five alert classes (wake latency, snapshot integrity, capacity, orphan growth,
and control-plane degradation) plus the eight-panel `Sandbox Platform` dashboard. Metrics do not
use sandbox IDs as labels. Snapshot restore verifies a SHA-256 manifest and rejects corrupted state.

The real AWS test also found the same correlation ID in control-plane and node-agent CloudWatch
logs, reconstructed their parent/child trace in X-Ray, verified AMG datasource health `OK`, and
left zero temporary AMG accounts. See [deployment Step 6.2](docs/deploy.md#step-62-部署可观测性p1推荐)
and the [P2 observability E2E report](docs/P2可观测性-真机测试报告-2026-08-12.md).

### Quick Start (Agent Deployment Guide)

> Copy the following to Claude Code, Cursor, or any code-capable Agent to deploy the platform end-to-end.

```
You are a DevOps engineer deploying an AI Agent sandbox platform on AWS.
Follow these steps exactly, debugging any errors before proceeding.

[Prerequisites]
- AWS CLI configured (IAM permissions: EKS, EC2, IAM, DynamoDB, ECR, S3)
- kubectl, terraform(>=1.5), helm, git installed
- EC2 vCPU quota for the selected sandbox host (`c6g.metal`=64, `i7i.8xlarge`=32)

[Step 0: Clone the repository]
git clone https://github.com/teaguexiao/aws-self-hosted-sandbox.git
cd aws-self-hosted-sandbox
export AWS_REGION=us-east-1

[Step 1: Create DynamoDB state tables]
cd terraform/stage1-dynamodb
terraform init && terraform apply -auto-approve
aws dynamodb list-tables --region us-east-1 | grep claude-sbx

[Step 2: Create EKS cluster + separated system and sandbox node groups]
cd ../phase3
MY_IP=$(curl -s https://checkip.amazonaws.com)
# Choose one:
NODE_ARCH=arm64; SANDBOX_INSTANCE_TYPE=c6g.metal
# NODE_ARCH=amd64; SANDBOX_INSTANCE_TYPE=i7i.8xlarge
# Required, no default: the current standard-support version. This change targets new deployments;
# do not use it to upgrade an existing cluster in place.
KUBERNETES_VERSION=1.37
terraform init && terraform apply -auto-approve \
  -var="node_arch=${NODE_ARCH}" \
  -var="kubernetes_version=${KUBERNETES_VERSION}" \
  -var="sandbox_instance_type=${SANDBOX_INSTANCE_TYPE}" \
  -var="endpoint_public_access_cidrs=[\"${MY_IP}/32\"]"
aws eks update-kubeconfig --name claude-sbx --region us-east-1
kubectl wait node --all --for=condition=Ready --timeout=900s

# phase3 creates an On-Demand arm64 system group and a dedicated sandbox group.
# node_arch describes only the sandbox group; the system group remains arm64 On-Demand.

[Step 5: Build and push matching-architecture images]
# Note: the sandbox image repo claude-sbx is auto-created by phase3 (Step 2); only create these two:
ACCT=$(aws sts get-caller-identity --query Account --output text)
aws ecr create-repository --repository-name sandbox-control-plane --region us-east-1 2>/dev/null || true
aws ecr create-repository --repository-name node-agent --region us-east-1 2>/dev/null || true
NODE_AGENT_PLATFORM=$([ "$NODE_ARCH" = "amd64" ] && echo linux/amd64 || echo linux/arm64)
bash scripts/build_and_push.sh \
  --control-plane-platform linux/arm64 \
  --node-agent-platform "$NODE_AGENT_PLATFORM"

[Step 6: Deploy control plane + node-agent + LiteLLM]
# FC_NODES: internal IPs of stable sandbox nodes
# sandbox_domain is the subdomain root; control plane will be at api.<sandbox_domain>
cd terraform/stage2-control-plane && terraform init
ACCT=$(aws sts get-caller-identity --query Account --output text)
S3_BUCKET="my-sandbox-snapshots-${ACCT}"
aws s3 mb s3://${S3_BUCKET} --region us-east-1 2>/dev/null || true
FC_NODES=$(kubectl get nodes -l sandbox=true \
  -o jsonpath='{range .items[*]}{.status.addresses[?(@.type=="InternalIP")].address}{","}{end}' | sed 's/,$//')
API_KEY=$(openssl rand -hex 32)
LITELLM_KEY=$(openssl rand -hex 32)
terraform apply -auto-approve \
  -var="fc_nodes=${FC_NODES}" \
  -var="sandbox_image=public.ecr.aws/amazonlinux/amazonlinux:2023" \
  -var="control_plane_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/sandbox-control-plane:latest" \
  -var="node_agent_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/node-agent:latest" \
  -var="snapshot_s3_bucket=${S3_BUCKET}" \
  -var="enable_fargate=false" \
  -var="create_ingress_nginx=false" \
  -var="sandbox_domain=sbx.example.com" \
  -var="api_keys=${API_KEY}" \
  -var="litellm_master_key=${LITELLM_KEY}"
# Terraform creates: IRSA roles, K8s resources (sandbox-system namespace +
# control-plane Deployment + node-agent DaemonSet), api-keys Secret + ConfigMap.

[Step 8: Configure DNS for production API access]
NLB_HOST=$(kubectl get svc -n ingress-nginx ingress-nginx-controller \
  -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')
echo "Add DNS record: api.sbx.example.com CNAME $NLB_HOST"
# Or skip DNS and use --resolve flag for testing (see Step 9)

[Step 9: Run end-to-end tests]
# Wait for image pull to complete (ECR first pull ~1-3 min)
kubectl rollout status deployment/sandbox-control-plane -n sandbox-system --timeout=300s
kubectl rollout status deployment/litellm -n litellm --timeout=300s

# Tip: LiteLLM defaults to 4Gi memory + 1 replica (configured in litellm.tf to prevent OOMKill).
# If it still OOMKills: kubectl set resources deployment/litellm -n litellm --limits=cpu=2,memory=4Gi
# Tip: single-node cluster — if the 2nd LiteLLM replica stays Pending (anti-affinity):
#   kubectl scale deployment/litellm -n litellm --replicas=1
# Tip: if terraform reports "Unexpected Identity Change" on a deployment resource:
#   terraform state rm kubernetes_deployment.litellm kubernetes_deployment.control_plane
#   then re-run terraform apply

kubectl get pods -n sandbox-system   # control-plane 2/2 on system nodes + node-agent on sandbox nodes
kubectl get pods -n litellm           # litellm 1/1

# ── Recommended: local port-forward mode (no DNS/Ingress; measured ALL TESTS PASSED) ──
bash scripts/e2e_test.sh --api-key "$API_KEY"
# Expected: script ends with ALL TESTS PASSED (some tests skip depending on driver)

# ── Production Ingress (optional) ──
# POC accesses the control plane via kubectl port-forward (no ingress-nginx installed).
# For real external access, install ingress-nginx / AWS Load Balancer Controller and
# expose the control-plane Service; then use --resolve for local testing against the NLB:
# NLB_IP=$(dig +short $NLB_HOST | head -1)
# bash scripts/e2e_test.sh --api-url "http://api.sbx.example.com" --resolve "api.sbx.example.com:80:${NLB_IP}"

[Step 10: Use the API]
BASE_URL="http://api.sbx.example.com"   # or http://localhost:18000

# Create sandbox (idempotent)
curl -s $BASE_URL/sandboxes -X POST \
  -H "Content-Type: application/json" \
  -d '{"cpu":2,"mem_mib":4096,"tenant_id":"user-1","idempotency_key":"req-001"}'

# Wait for ready
# timeout: integer seconds, 0-600 (default 30); invalid values return 400
curl "$BASE_URL/sandboxes/{id}/wait?state=running&timeout=30"

# Execute command
curl -s $BASE_URL/sandboxes/{id}/exec -X POST -d '{"cmd":"echo hello"}'
# Limits: the serialized JSON reply line (escaped stdout+stderr, not the decoded character count) is
# ≤16MiB by default (node-agent env MAX_EXEC_OUTPUT_BYTES); total time (vsock connect, retries and SSH
# fallback share one deadline) is ≤60s. Exceeding either returns an error and the command is not
# retried or re-run. A reply timeout does NOT cancel the command in the guest: it may keep running.

# Suspend (snapshot + free memory)
curl -s -X POST $BASE_URL/sandboxes/{id}/suspend

# Resume (same-host: sub-second to ~1.2s from local EBS; cross-host: pulls from S3, uploaded by default)
curl -s -X POST $BASE_URL/sandboxes/{id}/resume

# Destroy
curl -s -X DELETE $BASE_URL/sandboxes/{id}

# Port exposure (vibe coding / web preview): ANY port, reach the in-VM service via proxy
# ANY /s/{id}/{port}/{path}  → proxied into the guest. Path-based routing, so multiple
# sandboxes can expose the SAME internal port (two sandboxes on :80 never collide).
# Any port works by default (ALLOW_ALL_PORTS); WebSocket tunneling supported (Vite HMR / terminal).
# Chain: NLB → ingress-nginx → control-plane proxy → node-agent → guest. Uses the NLB's
# own hostname (no custom DNS). Enable it in docs/deploy.md Step 6.5.
# Optional auth: set EXPOSE_TOKEN. Browser links carry ?token=<capability>: a short-lived HMAC bound to one
# (sandbox, port), issued by GET /sandboxes/{id}/preview?port=N (tenant API key; PREVIEW_CAP_TTL_S, default 8h),
# so a leaked link opens only that sandbox port. The cluster-wide EXPOSE_TOKEN is no longer accepted in URLs
# (guest pages can read location); non-browser clients may send it in the X-Sbx-Token header. The gateway strips
# these credentials before forwarding to the guest. Without EXPOSE_TOKEN previews are public; multi-tenant
# deployments must set it, and should also consider ALLOW_ALL_PORTS=0 (only declared services ports).
# Gateway credential headers are never forwarded to the guest: Authorization, Proxy-Authorization and X-Sbx-Token
# are stripped in every preview mode (HTTP and WebSocket), with or without EXPOSE_TOKEN, and guest
# WWW-Authenticate / Proxy-Authenticate challenges are dropped so browsers do not prompt for credentials that
# can never reach the guest. Intentional behaviour change: guest apps that rely on their own Basic/Bearer
# (Authorization) auth do not work through previews; use cookies or a custom header. An opt-in per-service
# pass-through (fully isolated origins only) is tracked in issue #54 (https://github.com/aws-samples/sample-aws-self-hosted-sandbox/issues/54).
# Preview origin isolation. The supported deployment is a fully isolated PREVIEW_DOMAIN (below); without it every
# sandbox shares the control-plane origin, which is demo-only (public previews, no preview auth). There the gateway only
# relays allowlisted guest response headers; guest Set-Cookie loses Domain, gets its Path scoped/mapped under
# /s/{id}/{port}/ and a sbx.{id}.{port}. name prefix, and only cookies in the target sandbox's namespace are
# forwarded (prefix removed). Browser WebSocket handshakes carry no ambient credentials (no Cookie or
# Authorization forwarded). The gateway always adds CSP
# "sandbox allow-scripts allow-forms ...; frame-ancestors 'none'", COOP same-origin, X-Frame-Options DENY and
# nosniff. Pages run as an opaque origin, so apps that rely on same-origin fetch/XHR, document.cookie,
# localStorage, ES module scripts or service workers break here.
# Multi-tenant production should set PREVIEW_DOMAIN (e.g. preview.example.net, wildcard DNS + cert to the control
# plane): previews move to a per-sandbox origin {PREVIEW_SCHEME}://{id}-{port}.{PREVIEW_DOMAIN}/ (PREVIEW_SCHEME
# defaults to https), /s/ 308-redirects there and preview hosts never serve the API. Only after the operator
# confirms PREVIEW_DOMAIN is a public-suffix boundary (on the Public Suffix List, or one registrable site per
# sandbox) and sets PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1 does the gateway drop the CSP sandbox, relay guest
# Access-Control-* headers and require a browser WebSocket's Origin to exactly match the sandbox's canonical
# origin (scheme, host, effective port). Without that assertion it fails closed and keeps treating pages as
# opaque and namespacing cookies with sbx.{id}.{port}. as above: a domain merely separate from the API/portal is
# not enough, because guest JavaScript could set parent-domain cookies that reach sibling sandboxes. The built-in
# web terminal needs this full isolation.
# PREVIEW_CSP only appends an extra CSP (policies intersect, so it can only tighten); it cannot drop the isolation CSP.
# Shared origin is demo-only: with EXPOSE_TOKEN set and the preview not fully isolated, /s/ answers
# 403 preview_auth_requires_isolated_origin (an opaque-origin page cannot send our Lax cookie on subresource
# requests, so assets would 401), GET /sandboxes/{id}/preview answers 409, and the control plane logs a startup
# WARNING telling the operator to configure the isolated preview domain. Public previews without EXPOSE_TOKEN keep
# working under the CSP sandbox. Isolated setup (wildcard DNS, wildcard TLS, ingress host rule, PSL listing):
# docs/deploy.md Step 6.5.
# Migration/rollout (old links, old cookies, service workers left on the old origin): see docs/deploy.md Step 6.5.
# Response limits: HTTP responses are streamed in chunks; by default each response body is capped at 1 GiB and
# each request at 900s total (WebSocket excluded). Exceeding a limit yields a 502 or a dropped connection
# mid-response. Tunable via env vars (see docs/deploy.md Step 6.5).

# Interactive Web Terminal: Portal detail page "Open Terminal" button starts a
# PTY-over-WebSocket terminal in-guest (xterm.js) — no rootfs rebuild needed. The terminal has its own auth
# (one-time secret per launch + Origin check); the secret is single-use; the terminal listens on 7682, and the gateway always denies the legacy unauthenticated port 7681 (`PROXY_DENY_PORTS` can only add more denied ports); non-loopback origins require HTTPS (`PROXY_BASE_URL`). The terminal requires a fully isolated preview origin (`PREVIEW_DOMAIN` + `PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1`, see preview origin isolation above); otherwise the Portal shows why and does not launch it (`NEXT_PUBLIC_TERMINAL_ALLOW_SHARED_ORIGIN=1` cannot bypass this).

# File upload / download (base64 over exec, small files ≤10MB)
curl -s -X PUT "$BASE_URL/sandboxes/{id}/files?path=/root/app.py" -d '{"content_b64":"..."}'
curl -s "$BASE_URL/sandboxes/{id}/files?path=/root/out.txt"   # → {"content_b64":"..."}

# Custom image / rootfs template — pick a different root filesystem per sandbox
curl -s $BASE_URL/sandboxes -X POST -d '{"image":"web","cpu":1,"mem_mib":512}'  # web preset: demo site auto-served on :80
curl -s $BASE_URL/admin/images   # list available images (for Portal dropdown)

[Cleanup]
ACCT=$(aws sts get-caller-identity --query Account --output text)
S3_BUCKET="my-sandbox-snapshots-${ACCT}"
cd terraform/stage2-control-plane && terraform destroy -auto-approve \
  -var="fc_nodes=placeholder" \
  -var="sandbox_image=public.ecr.aws/amazonlinux/amazonlinux:2023" \
  -var="control_plane_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/sandbox-control-plane:latest" \
  -var="node_agent_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/node-agent:latest" \
  -var="snapshot_s3_bucket=${S3_BUCKET}" \
  -var="enable_fargate=false" \
  -var="create_ingress_nginx=false" \
  -var="api_keys=placeholder" \
  -var="litellm_master_key=placeholder"

# Delete orphaned pod ENIs left by terminated nodes (VPC CNI creates them; they are NOT
# cleaned up when the node terminates and will stall the phase3 destroy on subnet/SG deletion):
VPC_ID=$(aws ec2 describe-vpcs --region us-east-1 \
  --filters "Name=tag:Name,Values=claude-sbx-vpc" --query 'Vpcs[0].VpcId' --output text)
if [ "$VPC_ID" != "None" ] && [ -n "$VPC_ID" ]; then
  for eni in $(aws ec2 describe-network-interfaces --region us-east-1 \
      --filters "Name=vpc-id,Values=$VPC_ID" "Name=status,Values=available" \
      --query 'NetworkInterfaces[].NetworkInterfaceId' --output text); do
    aws ec2 delete-network-interface --region us-east-1 --network-interface-id "$eni" 2>/dev/null || true
  done
fi

MY_IP=$(curl -s https://checkip.amazonaws.com)
cd ../phase3 && terraform destroy -auto-approve \
  -var="kubernetes_version=${KUBERNETES_VERSION}" \
  -var="endpoint_public_access_cidrs=[\"${MY_IP}/32\"]"
# If VPC deletion stalls (>5min), the EKS-managed eks-cluster-sg is usually the culprit; delete it:
#   SG=$(aws ec2 describe-security-groups --region us-east-1 \
#     --filters "Name=group-name,Values=eks-cluster-sg-claude-sbx-*" --query 'SecurityGroups[0].GroupId' --output text)
#   [ "$SG" != "None" ] && aws ec2 delete-security-group --region us-east-1 --group-id "$SG"
cd ../stage1-dynamodb && terraform destroy -auto-approve

# Clean up leftovers that destroy won't remove but that block a future re-create:
aws logs delete-log-group --log-group-name /aws/eks/claude-sbx/cluster --region us-east-1 2>/dev/null || true
aws ecr delete-repository --repository-name claude-sbx --force --region us-east-1 2>/dev/null || true
aws ecr delete-repository --repository-name sandbox-control-plane --force --region us-east-1 2>/dev/null || true
aws ecr delete-repository --repository-name node-agent --force --region us-east-1 2>/dev/null || true
# Also delete available sandbox state volumes tagged for this cluster. They intentionally use
# delete_on_termination=false and therefore can survive node-group destruction.
for vol in $(aws ec2 describe-volumes --region us-east-1 \
    --filters "Name=status,Values=available" \
      "Name=tag:eks:cluster-name,Values=claude-sbx" \
      "Name=tag:Name,Values=sandbox_*" \
    --query 'Volumes[].VolumeId' --output text); do
  aws ec2 delete-volume --region us-east-1 --volume-id "$vol"
done
# Remove only the rootfs object uploaded by this run; do not empty a shared historical bucket.
# aws s3 rm "s3://${S3_BUCKET}/${ROOTFS_KEY}" --region us-east-1
```

### Private Deployment (no public exposure)

The quick start above is the POC topology: a public EKS API endpoint (narrowed by
`endpoint_public_access_cidrs`) and nodes in public subnets with public IPs. For shared or
production accounts, phase3 supports a private topology. All new variables default to the old
behaviour (`endpoint_public_access_cidrs` must still be passed explicitly; an overly wide list such as
`0.0.0.0/0` only produces a warning, it is not rejected). phase3 now takes the Kubernetes version from
`kubernetes_version`, which is required and has no default (new deployments: 1.37; the previously
hard-coded 1.31 is no longer supported in us-east-1). This change targets new deployments: do not use
it to upgrade Kubernetes or Karpenter in place on an existing cluster; an in-place upgrade guide is
tracked in a follow-up issue. Optional Karpenter now needs an explicit exact `karpenter_chart_version`,
and its CRDs are managed by the `karpenter-crd` chart and kept on uninstall (see
[docs/deploy.md](docs/deploy.md)).

> ⚠️ Use the private topology for new clusters only: switching `nodes_in_private_subnets` to true on
> an existing cluster replaces every node group, interrupting running sandboxes and losing
> node-local data.

Prerequisites: complete the quick start's Step 1 (DynamoDB) and the rootfs build
([docs/deploy.md](docs/deploy.md) Step 0.5 and Step 1.5), install the
[Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html),
then replace Step 2 with:

```bash
export AWS_REGION=us-east-1
# Reuse NODE_ARCH / SANDBOX_INSTANCE_TYPE from Step 0.5 (the rootfs in Step 1.5 was built for it)
: "${NODE_ARCH:?set in Step 0.5}" "${SANDBOX_INSTANCE_TYPE:?set in Step 0.5}"
ACCT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="my-sandbox-snapshots-${ACCT}"                    # bucket used in Step 1.5
ROOTFS_KEY="rootfs/${NODE_ARCH}/min-rootfs.tar.gz"       # key uploaded in Step 1.5
cd terraform/phase3
terraform init
terraform apply \
  -var="node_arch=${NODE_ARCH}" -var="sandbox_instance_type=${SANDBOX_INSTANCE_TYPE}" \
  -var="kubernetes_version=${KUBERNETES_VERSION:-1.37}" \
  -var="rootfs_s3_uri=s3://${BUCKET}/${ROOTFS_KEY}" \
  -var="endpoint_public_access=false" \
  -var="nodes_in_private_subnets=true" \
  -var="enable_nat_gateway=true" \
  -var="create_ssm_jump_host=true"
# optional: -var="enable_vpc_endpoints=true" -var='default_tags={Project="x"}'

# Terminal 1 (keep open): SSM port forward 127.0.0.1:8443 -> private EKS endpoint:443
eval "$(terraform output -raw ssm_port_forward_command)"
# Terminal 2 (in terraform/phase3): point kubectl at the tunnel, TLS still verified on the real hostname
EKS_HOST=$(terraform output -raw cluster_endpoint | sed 's#^https://##')
aws eks update-kubeconfig --name claude-sbx --region us-east-1
kubectl config set-cluster "$(kubectl config current-context)" \
  --server=https://127.0.0.1:8443 --tls-server-name="$EKS_HOST"
# stage2 (Step 6): add -var="kube_api_server_override=https://127.0.0.1:8443";
# stage2 auto-detects private mode from private nodes (cluster tag set by phase3) or a disabled
# public endpoint.
```

- Nodes (system, sandbox, recovery standby) get no public IP and automatically receive
  `AmazonSSMManagedInstanceCore`; use `aws ssm start-session` / `AWS-RunShellScript`.
- Private mode requires `enable_nat_gateway=true`: egress goes through one NAT gateway and its
  egress-only Elastic IP (no inbound exposure), because bootstrap downloads Firecracker from GitHub
  and packages via dnf. `enable_vpc_endpoints=true` is an add-on that keeps AWS API traffic inside
  the VPC; an endpoints-only (no NAT) mode is not supported.
- stage2 in private mode installs a ValidatingAdmissionPolicy that rejects LoadBalancer Services
  unless they are annotated internal (both `aws-load-balancer-internal=true` and
  `aws-load-balancer-scheme=internal`) and set VPC-only `loadBalancerSourceRanges`, and rejects ALB
  Ingresses/IngressClassParams that are internet-facing or not limited to the VPC CIDR (it does not
  reclaim load balancers that existed before it was installed). ingress-nginx is not installed in
  private mode unless `private_ingress_nginx=true` (then: internal NLB, VPC-only source ranges).
  Use `kubectl port-forward` for the control plane, Portal and previews.
- Full variable table and cleanup notes: [docs/deploy.md](docs/deploy.md), "Step 2-P".

### Operations Prompt

```
You are the ops engineer for this AWS sandbox platform. Platform overview:
- EKS cluster claude-sbx with a separate On-Demand Graviton system group and c6g.metal/i7i sandbox group
- Control plane: sandbox-system namespace, 2 replicas pinned to system nodes
  External access: http://api.sbx.<domain> (ingress-nginx NLB; POC use port-forward)
- State storage: DynamoDB (claude-sbx-sandboxes / events / tap-idx / nodes / locks)
- Credential isolation: LiteLLM (litellm namespace) holds Bedrock IRSA; sandboxes have no credentials
- Snapshots: persistent state EBS (base + Diff incremental memory snapshots), uploaded to S3 by default (SNAPSHOT_TO_S3); spot evacuation is opt-in (RECLAIM_AUTO_EVACUATE, default DRY-RUN) and cross-node recovery is semi-automatic (manual volume attach / resume)
- Observability: Prometheus/Alertmanager/Grafana in the monitoring namespace; optional AMP + AMG

Common ops tasks:
1. List sandboxes:    curl http://api.sbx.<domain>/sandboxes?tenant_id=<id>
   Local:            kubectl port-forward -n sandbox-system svc/sandbox-control-plane 18000:80 &
2. Restart control plane: kubectl rollout restart deployment/sandbox-control-plane -n sandbox-system
3. View nodes:            kubectl get nodes -o wide
4. View LiteLLM logs:     kubectl logs -n litellm deployment/litellm --tail=50
5. DynamoDB item count:   aws dynamodb scan --table-name claude-sbx-sandboxes --select COUNT
6. Update images:         bash scripts/build_and_push.sh --control-plane-platform linux/arm64 --node-agent-platform <sandbox-platform>
                          kubectl rollout restart deployment/sandbox-control-plane -n sandbox-system
7. Scale node capacity:   adjust phase3 `sandbox_node_count` and terraform apply
8. Cost optimization — bulk-suspend idle sandboxes:
   for id in $(curl -s http://api.sbx.<domain>/sandboxes?tenant_id=all | python3 -c "import sys,json; [print(s['id']) for s in json.load(sys.stdin)['sandboxes'] if s['state']=='running']"); do
     curl -s -X POST http://api.sbx.<domain>/sandboxes/$id/suspend
   done
9. View monitoring Pods: kubectl get pods -n monitoring
10. Access local Grafana: kubectl -n monitoring port-forward svc/sandbox-monitoring-grafana 3000:80
11. View managed endpoints: terraform -chdir=terraform/stage2-control-plane output amp_workspace_id && terraform -chdir=terraform/stage2-control-plane output managed_grafana_endpoint

Monitoring:
- Targets and remote-write: all `up` series should be 1; `prometheus_remote_storage_samples_failed_total` should be 0
- Node capacity: `fcnode_free_memory_bytes`, `fcnode_scratch_bytes`
- Lifecycle: `fc_operation_duration_seconds`, `fc_resume_stage_duration_seconds`
- Snapshot safety: `fc_snapshot_verify_total`, `fc_snapshot_errors_total`
- Reconcile health: `background_loop_runs_total`, `reconcile_actions_total`
- DynamoDB write latency: AWS Console → DynamoDB → Metrics → SuccessfulRequestLatency
- LiteLLM request volume: kubectl logs -n litellm deployment/litellm | grep "INFO:"
```

---

### Cost Breakdown (Minimum Setup — 2 system nodes + 1 × c6g.metal sandbox, us-east-1)

| Resource | Monthly Unit Price | Monthly (730h) |
|---|---|---|
| c6g.metal (64 vCPU / 128 GiB) **spot** (platform target mode) | ~$486/mo (us-east-1a, queried 2026-07, ~29% of on-demand) | **~$486** |
| c6g.metal on-demand (baseline for comparison) | ~$1,588/mo | ~$1,588 |
| System nodes (2 × m7g.large, On-Demand) | ~$59.50/mo each | ~$119 |
| EKS control plane | ~$73/mo | ~$73 |
| DynamoDB (PAY_PER_REQUEST) | per write | <$1 |
| Persistent state EBS (gp3 400GB / 4000 IOPS / 1000MB/s, one per node, holds memory snapshots) | $32 storage + $5 IOPS + $35 throughput | ~$72/node |
| **Total (on-demand)** | | **~$1,853/mo** |
| **Total (1-year EC2 Instance Savings Plan, All Upfront, compute only)** | | **~$1,199/mo** |
| **Total (sandbox Spot + On-Demand system, target mode)** | | **~$751/mo** |

> **Spot is the platform's core cost model**: c6g.metal spot ≈ 29% of on-demand (measured us-east-1 AZs $0.65–$0.74/hr, queried 2026-07);
> when spot is reclaimed, snapshot evacuation + cross-node recovery preserves memory state (capability validated in the 50-sandbox test below; the automatic orchestration loop is not finished yet — see "Snapshot persistence & cross-node recovery"). **Spot prices fluctuate** — use live quotes.
> Without spot, on-demand can use a 1-yr Savings Plan for ~42% off. Use [AWS Pricing Calculator](https://calculator.aws) for exact figures.
> Keep system nodes On-Demand. Move only sandbox data nodes to Spot after interruption handling,
> snapshot evacuation, and cross-node recovery are fully automated.

**Sandbox host options and monthly pricing (us-east-1):**

The prices below assume Linux/UNIX and 730 hours per month. Savings Plan prices use a **1-year EC2
Instance Savings Plan with All Upfront payment**. "Effective monthly" divides the one-time upfront
payment by 12 for comparison with On-Demand. EBS, the EKS control plane, and network transfer are not
included. Prices were queried on 2026-08-12; verify current figures with
[AWS Pricing Calculator](https://calculator.aws).

**Nested virtualization (Intel x86, 4xlarge):**

| Instance | vCPU | Memory | Local NVMe | On-Demand / mo | 1-year SP effective / mo | All Upfront total |
|---|---:|---:|---:|---:|---:|---:|
| `c8i.4xlarge` | 16 | 32 GiB | None | **$547** | **$338** | $4,055 |
| `m8i.4xlarge` | 16 | 64 GiB | None | **$618** | **$382** | $4,579 |
| `r8i.4xlarge` | 16 | 128 GiB | None | **$811** | **$501** | $6,011 |
| `i7i.4xlarge` | 16 | 128 GiB | 1 × 3.75 TB | **$1,102** | **$668** | $8,012 |

**Nested virtualization (Intel x86, 8xlarge):**

| Instance | vCPU | Memory | Local NVMe | On-Demand / mo | 1-year SP effective / mo | All Upfront total |
|---|---:|---:|---:|---:|---:|---:|
| `c8i.8xlarge` | 32 | 64 GiB | None | **$1,095** | **$676** | $8,109 |
| `m8i.8xlarge` | 32 | 128 GiB | None | **$1,236** | **$763** | $9,159 |
| `r8i.8xlarge` | 32 | 256 GiB | None | **$1,623** | **$1,002** | $12,021 |
| `i7i.8xlarge` | 32 | 256 GiB | 2 × 3.75 TB | **$2,205** | **$1,335** | $16,024 |

All virtualized instances above support `nested_virtualization=enabled`. Because persistent EBS is
authoritative in the current architecture, local NVMe is not required. `r8i.8xlarge` is the closest
non-NVMe alternative to `i7i.8xlarge` by vCPU and memory.

**Bare Metal:**

| Instance | Architecture | vCPU | Memory | Local NVMe | On-Demand / mo | 1-year SP effective / mo | All Upfront total |
|---|---|---:|---:|---:|---:|---:|---:|
| `c6g.metal` | ARM64 | 64 | 128 GiB | None | **$1,588** | **$934** | $11,208 |
| `c6gd.metal` | ARM64 | 64 | 128 GiB | 2 × 1.9 TB | **$1,794** | **$1,055** | $12,659 |
| `c7g.metal` | ARM64 | 64 | 128 GiB | None | **$1,694** | **$1,042** | $12,500 |
| `c7gd.metal` | ARM64 | 64 | 128 GiB | 2 × 1.9 TB | **$2,119** | **$1,247** | $14,959 |
| `m7g.metal` | ARM64 | 64 | 256 GiB | None | **$1,906** | **$1,177** | $14,123 |
| `r7g.metal` | ARM64 | 64 | 512 GiB | None | **$2,502** | **$1,545** | $18,536 |
| `c7i.metal-24xl` | x86_64 | 96 | 192 GiB | None | **$3,127** | **$1,931** | $23,170 |
| `m8i.metal-48xl` | x86_64 | 192 | 768 GiB | None | **$7,417** | **$4,579** | $54,953 |
| `i4i.metal` | x86_64 | 128 | 1,024 GiB | 8 × 3.75 TB | **$8,017** | **$4,855** | $58,263 |

> These are AWS instance candidates capable of hosting Firecracker, not the current Terraform allowlist.
> This repository currently enables and has tested ARM64 `c6g.metal` and x86 `i7i.*`. Before using
> `c8i`, `m8i`, `r8i`, or another Bare Metal family, extend Terraform validation and complete an E2E
> test for that architecture.

**Per-sandbox amortized cost (single c6g.metal, 128 GiB):**

| Mode | Memory per sandbox | Sandboxes | Amortized cost |
|---|---|---|---|
| 24×7 active workload | 1.5 GiB | ~75 | **~$23/sandbox·mo** |
| **Snapshot idle recovery** | ~50 MB (idle footprint) | **400+ (modeled)** | **~$4/sandbox·mo (modeled)** |
| Savings Plan + snapshot recovery | — | same | **~$2–3/sandbox·mo** |

`400+` and the corresponding per-sandbox cost are capacity-model outputs derived from the measured
single-VM idle footprint and a concurrency assumption. A 400-microVM saturated-node test has not been run.

> **vCPU / Memory Overcommit further reduces per-sandbox cost:** Firecracker microVMs support CPU oversubscription — idle sandboxes consume nearly zero CPU, and active sandboxes are burst-oriented. Measured idle footprint is only ~50 MB per VM (far below the allocated 1.5 GiB), which means you can provision more sandboxes than raw memory math suggests and fill the machine based on actual working-set, not allocation. Combined with snapshot-based idle recovery, the effective sandbox density — and thus per-sandbox cost — can be significantly lower than the table above. The right overcommit ratio depends on your workload profile and should be validated through load testing.

### Memory Reclaim: virtio-balloon (keeps memory overcommit from decaying)

Overcommit only works if you pack by real usage, but the host cannot tell which guest pages are expendable: a guest at "90% used" may be mostly page cache. Every microVM gets a virtio-balloon by default, so **the guest itself chooses the cheapest pages to hand back** instead of the host swapping blindly:

| Mechanism | What it does | Default |
|---|---|---|
| **Free page reporting** | Memory the guest actually frees (process exit, deleted files) goes back to the host continuously | on |
| **Balloon statistics** | Guest reports MemAvailable / page cache / major faults every 5 s, used for decisions and metrics | on (pre-boot) |
| **Pressure-driven inflation** | When `sbx.slice` passes 80%, inflate within each guest's self-reported available memory to reclaim the **page cache** that FPR cannot touch; idle VMs first; release slowly below 65% | on |
| **Safety valves** | Per-VM floor max(256 MiB, 10%); deflate and cool down immediately on major-fault spikes, swap-in, or `deflate_on_oom` | on |

**Why it matters (measured on m8i.2xlarge, [report](docs/balloon-内存回收-真机测试报告-2026-11-09.md)):**

- **FPR cannot reclaim page cache; inflation can**: a 4 GiB sandbox holding 3.3 GiB of file cache kept 3.5 GiB of host memory with FPR alone; inflating **reclaimed 2.6 GiB in 1 s**, and it stayed reclaimed after deflating.
- **No sustained host swapping**: with 8 sandboxes filling caches at once and the controller off, the host pushed guest cache into zram (**5.1 GiB for 126 s**, slice at 91%). With it on, the sustained phase holds at **65%** with about **1 GiB** swapped and only 4 to 10 s above 1 GiB, 0 OOM, 15 to 19 GiB reclaimed. The burst itself still hits the limit (occasional exec stalls of tens of seconds, with or without the controller) and is absorbed by zram.
- **Guests are not starved**: a guest asking for 2.5 GiB with its balloon full got the memory with 0 OOM while the controller deflated step by step.
- **Snapshot-safe**: suspend/resume while inflated keeps memory sha256 intact and preserves balloon state and statistics.
- **Observable**: low-cardinality `fc_balloon_*` / `fcnode_vmm_*` metrics; `GET /balloon/status` shows per-VM guest available/cache and host anon/file.

> Trade-offs: reclaimed memory is cold guest cache, so re-reading files is slower afterwards (2.5 s → 4.7 s measured); tune with `balloon_reclaim_high` / `balloon_reclaim_low`. The balloon depends on a cooperating guest driver, so it is **an optimization, never admission control**; `sbx.slice` MemoryMax + zram remain the hard guarantee. Free page hinting stays off (Firecracker documents a memory-corruption race), and there is no pre-snapshot inflation because Full snapshots write the whole guest memory anyway.

### Key Benchmark Numbers

| Metric | Measured | Environment |
|---|---|---|
| microVM cold start | ~0.31s | c6g.metal, Firecracker v1.16 |
| Snapshot resume | **~0.13s (same-host Full load)** | warm pool resumes on origin node; cross-host via persistent EBS migration (see 50-sandbox test below) |
| Snapshot storage | persistent state EBS (base + Diff) + S3 upload by default (`SNAPSHOT_TO_S3`) | cross-node resume downloads from S3, or the surviving spot volume migrates to another node |
| Idle memory footprint | ~50 MB/VM | 512 MiB allocated |
| Max concurrent VMs (tested) | 60 (not the ceiling) | c6g.metal 128 GiB |
| npm install time | 18s (JuiceFS) / 4s (local ext4) | 7160 files, 8 deps |
| LiteLLM → Bedrock latency | ~1-2s | claude-haiku-4-5 |
| Smoke tests | **control plane 53/53 + node-agent 8/8 PASS** | moto mocks plus tracing, observability, and integrity tests |
| Control/data plane separation | **PASS** | `2 × m7g.large` system + `1 × i7i.8xlarge` sandbox |
| i7i x86 lifecycle | **ALL TESTS PASSED** | create/exec/suspend/resume/post-resume exec/destroy/auth |

#### Snapshot persistence & cross-node recovery (current state — please read)

To avoid misunderstanding vs. the implementation, the current boundaries:

- **Snapshots are uploaded to S3 as the authoritative copy by default (can be disabled).** On suspend, the
  memory snapshot (base + diff) is first written to the node's local persistent state EBS
  (`/var/lib/sbx/{id}/snap`, sub-second same-node resume), then the **whole snap_dir is synced to S3**
  (`s3://<bucket>/sbx/{id}/`) and the prefix is written back to `snapshot_s3`. The switch `SNAPSHOT_TO_S3`
  (default `1`; Terraform variable `snapshot_to_s3`) set to `0` keeps snapshots on EBS only (saves the upload
  time / bandwidth). `SNAPSHOT_S3_BUCKET` must be configured for the upload to happen (without a bucket it
  silently degrades to local-only).
- **Cross-node recovery has two paths**: ① (S3 enabled, default) after the node dies, download snap_dir from
  S3 → merge diff → load; ② the `DeleteOnTermination=false` EBS state volume survives and is detached /
  attached to a new node. With S3 upload enabled, recovery via ① works even if the node and its state volume
  are both lost. The "pull from `s3_prefix` if no local snapshot" branch in `op_resume` is now actually
  exercised. Note that `rootfs.ext4` is not part of snap_dir and is not uploaded; a cross-node restore that
  cannot find the sandbox's rootfs falls back to a fresh template disk.
- **Spot auto-evacuation is still opt-in / semi-automatic**: node-agent's spot-reclaim auto-evacuation
  defaults to **DRY-RUN** (records a plan only, takes no snapshot); set `RECLAIM_AUTO_EVACUATE=1` to actually
  snapshot (to EBS, and to S3 when enabled). The "on node death, auto-detach volume / auto-pull from S3 and
  batch resume" orchestration loop is **not implemented yet**. In the 50-sandbox test, the volume
  detach/attach and batch resume were **triggered manually / semi-automatically** to validate the
  capability — not an automatic production flow.

> In one line: **same-node suspend/resume is sub-second; snapshots are uploaded to S3 by default (can be
> disabled), so cross-node recovery can download from S3 instead of depending solely on the EBS volume
> surviving; but the "auto-detect spot reclaim → auto-evacuate → auto-resume" orchestration loop is not
> finished.**

### Local Smoke Test (No AWS Required)

```bash
# Run from the repo root; Python version in .python-version (3.12, same as the images)
python3 -m pip install -r requirements-dev.txt
python3 scripts/check_stdlib_shadowing.py   # no module may shadow the stdlib (also run by pre-commit)
python3 -m sandbox_api.smoke_test           # control plane imported as a package, same as in the container
python3 -m sandbox_api.crd_test
python3 -m sandbox_api.recovery_test
python3 -m sandbox_api.node_agent_auth_test
python3 node-agent/observability_test.py
python3 node-agent/reclaim_test.py
python3 node-agent/balloon_test.py
python3 node-agent/pinning_test.py
python3 node-agent/exec_limits_test.py
python3 -m sandbox_api.exec_limits_test
python3 node-agent/tap_isolation_test.py
python3 node-agent/vmm_stop_test.py
python3 node-agent/proxy_response_test.py
# Expected (Python 3.12): control plane 144/144 + CRD/operator 22/22 + recovery 19/19 + node-agent auth 3/3
#           + observability 44/44 + reclaim 13/13 + balloon 28/28 + pinning 10/10 + node-agent exec limits 41/41 + control-plane exec limits 20/20
#           + tap isolation 58 (5 skipped unless Linux root) + VMM stop confirmation 47/47 + node-agent proxy response 30/30 PASS
```

---

### Contributing (Git Hooks, team-shared)

After cloning, **run once** to enable the pre-commit AI code review + doc auto-sync:

```bash
./scripts/install-hooks.sh    # sets git config core.hooksPath .githooks
```

- Hook sources live in `.githooks/` (version-controlled), so they **update automatically on `git pull` — no reinstall needed**.
- Git won't change local config automatically for security reasons, so each member sets `core.hooksPath` once (persists afterwards).
- Skip temporarily: `SKIP_CODE_REVIEW=1` / `SKIP_DOC_UPDATE=1 git commit`; skip all: `git commit --no-verify`.
- Details: [.githooks/README.md](.githooks/README.md).

---

*This project is a reference implementation with real-hardware-verified orchestration; use it as a foundation for building your own agent sandbox platform on AWS, and complete the hardening items in [docs/fc-生产就绪-gap分析.md](docs/fc-生产就绪-gap分析.md) before exposing it to untrusted tenants.*
