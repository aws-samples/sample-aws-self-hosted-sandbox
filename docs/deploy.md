# 完整部署手册

> 本文件包含从零部署 AWS 沙盒平台的完整步骤，供 Agent 或工程师按序执行。
> 快速入口见根目录 [README.md](../README.md)。

---

## 后端：宿主管理的 Firecracker microVM

本平台后端为 **Firecracker microVM + node-agent DaemonSet + 宿主 systemd/jailer**：
支持 suspend/resume、持久 EBS 跨机快照（状态卷 + Diff 增量内存快照）。控制面通过
签名 HTTP 请求调用每台沙盒节点上的 node-agent；VMM 则由宿主 PID 1 管理为独立 service，
不随 node-agent Pod 重建而被杀死。

部署者必须选择节点架构：

| 选择 | `node_arch` | 默认实例 | KVM 来源 |
|---|---|---|---|
| Graviton | `arm64` | `c6g.metal` | 裸金属 |
| Intel x86 | `amd64` | `i7i.8xlarge` | Nitro nested virtualization |

x86 支持所有 `i7i.*` 规格，可用 `sandbox_instance_type` 覆盖；默认选 `i7i.8xlarge`。

无论选择哪种数据节点，Terraform 都会另外创建至少 2 台 On-Demand Graviton
system 节点，承载控制面、LiteLLM、Ingress 与 CoreDNS。sandbox 节点带
`dedicated=sandbox:NoSchedule` taint，只承载 node-agent 与 Firecracker microVM。
`node_arch` 描述的是数据节点，不是整个 EKS 集群。

> （历史上曾有可插拔的 Kata-on-EKS 后端，因无法快照/恢复、与本平台 spot 疏散核心诉求不符，已移除。
> 本手册即 Firecracker 单一主线，无需再选 driver。）

---

## 前提条件

- AWS CLI 已配置（需要权限：EKS / EC2 / IAM / DynamoDB / ECR / S3；启用托管可观测性时还需要 APS/AMP、Amazon Managed Grafana、CloudWatch Logs、X-Ray 和 VPC Endpoint 权限）
- 已安装：kubectl, terraform (≥1.5), helm, git, docker
- EC2 vCPU 服务配额：Graviton `c6g.metal` 需要 64 vCPU；x86 默认 `i7i.8xlarge` 需要 32 vCPU
- x86 部署区域必须提供 i7i 且支持 nested virtualization；部署前按 Step 0.5 查询
- 生产部署必须设置 `API_KEYS`（见 Step 6 注意事项）

---

## ⚠️ 注意事项（含实测踩坑，务必先读）

1. **认证 = 硬门槛**：控制面若 `API_KEYS` 未设、又没设 `ALLOW_UNAUTHENTICATED=1`，则**所有写操作（create/exec/suspend…）直接返回 503 `control plane not configured`**。生产必须传 `-var="api_keys=..."`（格式 `<key>:<tenant_id>,...`，裸 `<key>` = `default` 租户 = admin；客户端只发 `Authorization: Bearer <key>`，不带 `:<tenant_id>`；key 只能由可见 ASCII 组成、不含空白，否则该条目被忽略）；本地测试可给控制面 deployment 加 env `ALLOW_UNAUTHENTICATED=1`（见 Step 9 排障）。
2. **DynamoDB 表必须先建**（Step 1）。漏了这步，控制面 create 会报 `ResourceNotFoundException`（boto3 找不到表），且报错发生在业务逻辑里、不易一眼看出。
3. **`fc_nodes` 是 fallback，节点发现优先走 DynamoDB 心跳表**：P0 加固后 node-agent 每 30s 写 `claude-sbx-nodes` 表，控制面 `_pick_node` 优先从心跳表选活节点（按 `last_seen` 超时剔除死节点），`fc_nodes` 仅在心跳表为空时兜底。**首次部署 fc_nodes 仍建议只填稳定节点**（心跳还没写起来时靠它），但节点增减后无需再改 `fc_nodes` + 重启控制面——心跳表会自动反映。查活节点：`aws dynamodb scan --table-name claude-sbx-nodes --query 'Items[].{node:node_id.S,last_seen:last_seen.S}'`。
4. **rootfs 必须是含 vsock agent 的 min-rootfs**：exec 走 vsock 通道，需要 `scripts/build-min-rootfs.sh` 产出的 rootfs（内含 `/sbin/vsock-exec-agent.py`，sbxinit 后台启动）。**别用 phase3 `rootfs_s3_uri` 的默认 juicefs 版**——apply phase3 时必须显式传 `-var="rootfs_s3_uri=s3://<bucket>/rootfs/min-rootfs.tar.gz"`（见 Step 1.5 + Step 2）。
5. **节点反复 NotReady / ASG 替换循环**：`c6g.metal` 过 EC2 status check 需 5-10 分钟，而 EKS 托管节点组 ASG 默认 grace period 过短。`terraform/phase3/main.tf` 已用 `null_resource.sandbox_asg_grace_period` 固化为 900s。若仍反复替换，检查 ASG activity、EC2 status check 和 grace period。
6. **异构镜像必须分别构建**：控制面固定用 `linux/arm64`；node-agent 与 rootfs 跟随 sandbox 数据节点，Graviton 用 `linux/arm64`，i7i 用 `linux/amd64`。不要用一个共享 `--platform` 把控制面也构建成 amd64。
7. **system 节点必须保持 On-Demand**：未来可为 sandbox 数据面增加 Spot 池，但控制面、LiteLLM、Ingress 与 CoreDNS 不应跟随 Spot 中断。
8. **LiteLLM 必须传 master key**：`litellm_master_key` 无默认值，terraform apply 时必须传入（如 `openssl rand -hex 32`）。
9. **SSM 排障用 `AWS-RunShellScript`**：本账号 `AWS-RunShellCommand`（旧名）不可用，`aws ssm send-command` 要用 document 名 `AWS-RunShellScript`。
10. **费用提醒**：沙盒节点和 EKS 控制面持续计费，用完务必执行【清理】步骤。清理时 stage2 destroy 若卡在删 `sandbox-system` namespace，可强制删除残留 node-agent pod 后继续。
11. **Helm/Kubernetes 认证依赖 AWS CLI**：stage2 provider 使用 `aws eks get-token` 动态刷新凭据，避免 15 分钟 EKS token 在长时间 Helm upgrade 中过期。执行 Terraform 的环境必须能从 `PATH` 调用 `aws`，且当前身份可访问目标集群。
12. **可观测性分三层**：`enable_observability_stack=true` 安装集群内监控；`enable_amp_remote_write=true` 创建 AMP；`enable_p2_observability=true` 增加 CloudWatch Logs、ADOT/X-Ray 和 AMG datasource/Dashboard 自动配置。AMG workspace 仍需预先存在。
13. **node-agent 鉴权密钥由 Terraform 生成**：stage2 用 `random_password.node_agent_auth`
    生成 64 字符密钥存入 Secret `node-agent-auth`，只注入控制面、operator 与 node-agent；
    轮换用 `terraform apply -replace=random_password.node_agent_auth`。
14. **首次从旧 Pod-cgroup 版本升级有固定顺序**：先 apply phase3 并替换/疏散旧
    sandbox 与 recovery 节点，确认宿主存在 `/usr/local/sbin/sbx-vmm-runtime`、
    `/usr/local/sbin/sbx-state-volume` 和固定版本的 `firecracker-jailer`，再升级
    stage2/node-agent。直接先删旧 node-agent Pod 会连带杀死仍在旧 Pod cgroup 内的 VMM。
    当前默认固定 `v1.16.1`；宿主 helper 会拒绝低于
    `v1.16.0` 的 Firecracker/jailer（resume 依赖 `/snapshot/load` 的
    `vsock_override`，v1.16.0 才支持；更早版本会拒绝每一次 resume）。
    node-agent 的 readiness 也要求宿主 helper `check` 报告 ≥ `v1.16.0`，
    所以**必须先滚动宿主（phase3：新 Firecracker + 新 `sbx-vmm-runtime`）再升级 node-agent**。
    在不兼容的宿主上，node-agent 不会就绪，并拒绝启动或恢复任何 VMM（仅 Firecracker 版本过低时
    destroy/stop 仍可用；helper 不满足下述契约时不可用），
    心跳也以 `draining=true` 发布，控制面不会再往该节点放置。
    新 node-agent 还要求 helper `status` 返回 `stopped` 字段：启动 VMM 前清理遗留 `v.sock` 时，
    只有 `stopped=true`（systemd 查询成功、unit 为 `inactive`/`failed`、`MainPID` 明确为 0 且 cgroup 已证明为空）才放行。
    只换了 Firecracker、helper 仍是旧版的宿主即使通过版本检查，也会被下述 helper 契约检查判为不兼容。
    **helper 契约版本**：#47 时期的 helper 也报 `stopped`，但 failed + `MainPID=0` 时不证明 cgroup 为空
    （仍有后代进程也报 `stopped=true`），其 `stop` 也只看 `is-active` 就删 jail。因此新 node-agent 要求
    helper `check` 报告 `"contract": 3`（或更高）且 `capabilities` 含 `"strict-stop"` 与 `"strict-start"`（`start` 只在 unit 明确已停之后才清理 socket/jail，否则以退出码 75 拒绝），否则不就绪
    （`/readyz` 的 `checks.host_helper_strict_stop` / `host_helper_strict_start` 为 false）、心跳以 `draining=true` 发布、拒绝启动/恢复 VMM、
    **也不会让旧 helper 执行 `stop`**：node-agent 只调用 `stop-strict`，`start` 总带 `--contract 3`，旧 helper
    不认识它们，会在任何改动之前报错退出（即使 node-agent 缓存的能力检查跨过了 helper 回滚也一样）。
    结果是 destroy/suspend 返回 409 `vmm_stop_unconfirmed` 并保留所有文件，滚动宿主后重试；suspend 会在暂停 guest
    之前（也在建快照目录 / chown 之前）先用 `sbx-vmm-runtime contract` 预检，每次现查、不缓存，旧 helper 上不会把 guest
    留在暂停态。心跳的 `draining` 也每次现查 helper，helper 回滚后下一次心跳即发布 `draining=true`。
    唯一例外是节点自己的 Spot 回收 checkpoint（内部调用，普通 `/vm/suspend` 即使在回收信号 / dry-run 之后也照样预检）：持久快照照常写到 EBS，
    但 `stop-strict` 仍会被旧 helper 拒绝，沙盒停在 `suspending` 并返回 409，疏散把它记为 `checkpoint_failed`，
    自动恢复不会使用这份快照（只能人工处理）。所以新 node-agent 绝不能先于 helper 落到节点上。`contract` 和 `stop-strict` 不检查 Firecracker/jailer，
    所以 Firecracker 过旧或损坏（但 helper 是新版）时 destroy/stop 仍可用。
    node-agent 还逐项校验 `status` 的停止证据（`stopped=true`、`cgroup_empty=true`、`active=false`、
    `active_state` 为 `inactive`/`failed`、`pid=0`），不再只看 `stopped`。
    升级 node-agent 前，在**每一台 sandbox 节点和 recovery 节点**上确认 helper 契约（任何一台不符都先替换该节点）：

    ```bash
    aws ssm send-command --document-name AWS-RunShellScript --instance-ids <instance-id> \
      --parameters 'commands=["sudo /usr/local/sbin/sbx-vmm-runtime check"]'
    # 期望（版本号可更高）：{"ok":true,"firecracker_version":"1.16.1","contract":3,"capabilities":["strict-stop","strict-start"]}
    # 输出里没有 contract / strict-stop 即旧 helper：替换/疏散该节点，不要在它上面运行新 node-agent。
    # 不依赖 Firecracker 的契约查询：sudo /usr/local/sbin/sbx-vmm-runtime contract
    #   期望：{"contract":3,"capabilities":["strict-stop","strict-start"]}（旧 helper 报 usage 错误）
    ```

    升级后再确认每个 node-agent 的 `/readyz` 返回 200 且 `checks.host_helper_strict_stop` 为 `true`。
    升级到修复 Continuum #3 的 node-agent 后：
    - 沙盒目录归属改记在 `/var/lib/sbx/.ownership/`（root 0700，VMM 不可写）。
    - 旧版 `runtime.json` 里的额外 `owned_dirs`（例如暖池 claim 的 `warm-*` 源目录）
      **一律隔离**，因为节点上没有可信的 claim 历史能证明它们属于谁。隔离的目录不 bind、
      不 chown、不 rmtree，并记 `legacy_owned_dir_quarantined` 日志。
    - 旧版按快照内容建的 `v.sock` symlink 一律拒绝（exec 不跟随），启动恢复时删除。
    - vsock 成为必需设备：冷建时 `PUT /vsock` 失败即创建失败；resume 总是传
      `vsock_override`。
    - 因此升级前应先疏散/重建旧节点上**由暖池 claim 而来**的沙盒，以及创建时 vsock
      配置失败的沙盒。否则它们升级后 resume 会失败（快照引用的 warm 源目录不再 bind，
      或快照没有 vsock 设备），exec 只能走 SSH 兜底，destroy 也会遗留隔离的 warm 目录，
      需人工清理。确需保留时，运维核对控制面记录后，可以 root 身份按 v2 格式
      `{"version":2,"owned_dirs":[...]}`（0600）写入 `/var/lib/sbx/.ownership/<sid>.json`
      手工授权。
15. **VMM 统一归入 `sbx.slice` 并设内存上限**：`sbx-vmm-runtime` 现用
    `systemd-run --slice sbx.slice` 启动所有 Firecracker VMM，并把该 slice 的
    `MemoryMax` 设为 `88%`（可用环境变量 `VMM_SLICE`、`VMM_SLICE_MEMORY_MAX` 覆盖）。
    内存超分越过物理内存时，由 slice 内 cgroup OOM 只杀单个 VM，避免全局内存耗尽
    拖垮 kubelet/containerd/SSM 导致整机 NotReady。该设置持久化在
    `/etc/systemd/system.control/sbx.slice.d/50-MemoryMax.conf`。
16. **exec 回包与 node-agent 内存上限**：node-agent 限制单次 exec 的输出为
    `MAX_EXEC_OUTPUT_BYTES`（默认 16MiB，作用于序列化后的那一行 JSON 回包，即转义后的
    stdout+stderr，不是解码后的字符数），总耗时（vsock 连接/握手、重试、SSH 兜底共用一个
    单调时钟 deadline）不超过请求的 `timeout`（默认 60s）；vsock 建链阶段（连接/ACK/发请求）另有更短的上限（单次 5s，重试总计 15s），超时视为请求未发出，回退 SSH 兜底；请求发出后的失败不再重试或回退 SSH。
    node-agent 分别返回 413 `exec_output_too_large` / 504 `exec_deadline_exceeded` /
    502 `exec_reply_invalid`（回包非扁平 `{rc:int,stdout:str,stderr:str}`）/
    503 `exec_reply_budget_exhausted`（在途回包内存超过 `EXEC_REPLY_BUDGET_BYTES`，默认 1GiB），
    经控制面 API 表现为 500；预算检查发生在命令已执行之后，因此 503 不代表命令没跑，**不要盲目重试**。预算只约束 exec 回包（含文件上传/下载），不影响 create/suspend/resume 等生命周期调用。预算持有到响应写完；尚无按租户的在途限额（已知局限）。`MAX_FILE_BYTES` 的 base64 下载回包须小于 `MAX_EXEC_OUTPUT_BYTES`，且单个回包的峰值预留不得超过预算，否则会一直失败（node-agent 归一化回包时还会临时追加预留，峰值按线上字节计：vsock 路径最多约 32 倍，SSH 兜底路径最多约 48 倍）。**回包超时不会取消 guest 内的命令，它可能继续运行。**
    控制面同样以 `REPLY_BUDGET_BYTES`（默认 512MiB）约束在途回包内存，直到响应写完；超限时 exec 与
    文件上传/下载接口返回 503（命令可能已执行，不要盲目重试）。控制面把这类响应写给客户端有总时限
    `RESPONSE_WRITE_TIMEOUT_S`（默认 60s），慢读客户端最多占住控制面预算这么久。
    `MAX_EXEC_OUTPUT_BYTES`、`EXEC_REPLY_BUDGET_BYTES`、`REPLY_BUDGET_BYTES`、
    `MAX_NODE_AGENT_RESPONSE_BYTES`、`RESPONSE_WRITE_TIMEOUT_S`（最大 3600）必须为正整数且不超过代码内置的最大值，否则进程启动即失败。控制面读取 node-agent 回包的上限为
    `MAX_NODE_AGENT_RESPONSE_BYTES`（默认 32MiB），调大前者时须保证后者仍不小于它并留封装余量（两端都按序列化后的回包计，含 SSH 兜底）。内存预算以 16 倍线上字节为估算基数（转义密集回包解析+序列化实测约 2.5~13 倍；node-agent 的 SSH 兜底路径持有期按 2 倍字节计，即 32 倍），所以 `EXEC_REPLY_BUDGET_BYTES`/`REPLY_BUDGET_BYTES` 决定可同时在途的大回包个数。
    stage2 的 node-agent DaemonSet 内存 limit 为 `2Gi`。

---

## Step 0: 克隆代码库

```bash
git clone https://github.com/teaguexiao/aws-self-hosted-sandbox.git
cd aws-self-hosted-sandbox
export AWS_REGION=us-east-1
```

---

## Step 0.5: 选择 Graviton 或 x86

```bash
# 二选一。本文后续命令复用这两个变量。
export NODE_ARCH=arm64
export SANDBOX_INSTANCE_TYPE=c6g.metal
export SANDBOX_AZ_INDEX=0
# 新部署用当前 standard support 版本（aws eks describe-cluster-versions --region us-east-1）。
# 本变更面向新部署；已有集群不要用它原地升级 Kubernetes（见下方 Step 2-P 的说明）。
export KUBERNETES_VERSION=1.37
export SYSTEM_INSTANCE_TYPE=m7g.large
export SYSTEM_NODE_COUNT=2

# Intel x86（默认 i7i.8xlarge；其他 i7i 规格也支持）
# export NODE_ARCH=amd64
# export SANDBOX_INSTANCE_TYPE=i7i.8xlarge
# export SANDBOX_AZ_INDEX=0   # 0/1/2 = us-east-1a/1b/1c

if [ "$NODE_ARCH" = "amd64" ]; then
  aws ec2 describe-instance-types --region "$AWS_REGION" \
    --instance-types "$SANDBOX_INSTANCE_TYPE" \
    --query 'InstanceTypes[0].{type:InstanceType,arch:ProcessorInfo.SupportedArchitectures,features:ProcessorInfo.SupportedFeatures}' \
    --output table
fi
```

选择 `amd64` 时，Terraform 会在 Launch Template 中显式设置
`nested_virtualization=enabled`。若查询结果或目标区域不支持该能力，不要继续 apply。

> Terraform 变量的 `node_arch` 默认值现为 `amd64`（phase3 与 stage2 需保持一致）；
> 选 Graviton 时必须显式传 `-var="node_arch=arm64"`（上面的 `NODE_ARCH` 变量已覆盖此点）。

本轮真机测试（r8i 超分 + Spot 快照）调整了以下默认值，部署时无需额外传参，如需改回可显式覆盖：

| 变量 | 所属 | 新默认值 | 说明 |
|---|---|---|---|
| `state_ebs_iops` / `state_ebs_throughput` | phase3 | 40000 / 2000 | 原 4000 / 1000；低 IOPS 下 Spot checkpoint 先撞卷 IOPS 上限 |
| `sandbox_zram_size_gib` | phase3 | 64 | 沙盒节点 zram(zstd) swap，0 关闭；kubelet 同时设 `failSwapOn=false`、`swapBehavior=NoSwap`；内存超分越过 `sbx.slice` 上限时换出冷页而非 OOM 杀 VM |
| `balloon_free_page_reporting` | stage2 | true | 新建 microVM 默认挂 virtio-balloon 并开启 free page reporting（node-agent env `BALLOON_FREE_PAGE_REPORTING`）；create 请求显式传 `balloon` 时以请求为准 |
| `balloon_stats_interval_s` | stage2 | 5 | 新增；virtio-balloon 统计周期（node-agent env `BALLOON_STATS_INTERVAL_S`），0 关闭；只能在 boot 前开启，只影响之后新建的 VM |
| `balloon_auto_reclaim` | stage2 | true | 新增；宿主压力驱动的气球控制器（`BALLOON_AUTO_RECLAIM`），回收 FPR 拿不走的 guest page cache；关闭则只采集统计。见 [balloon 报告](balloon-内存回收-真机测试报告-2026-11-09.md) |
| `balloon_reclaim_high` / `balloon_reclaim_low` | stage2 | 0.80 / 0.65 | 新增；sbx.slice working set 占比的高 / 低水位（滞回）；各自须在 (0, 1) 内且 low < high（后者由 node-agent DaemonSet 的 precondition 在 plan 时校验；直接改 env 时非法组合退回默认值） |
| `vmm_pin_vcpus` | stage2 | true | 新增；把每个 microVM 的 vCPU 线程固定到单个宿主 CPU（node-agent env `VMM_PIN_VCPUS`）。嵌套虚拟化（r8i/m8i/c8i）下不绑核时 guest vCPU 上限约 9×宿主 vCPU，会随机触发 `KVM_EXIT_FAIL_ENTRY` |
| `vcpu_overcommit_ratio` | stage2 | 60 | 新增；每个宿主 CPU 允许提交的 guest vCPU 数（node-agent env `NODE_AGENT_VCPU_OVERCOMMIT_RATIO`），超出返回 409 `vcpu_capacity_exceeded` 且控制面换节点重试；0 = 不限。关闭 `vmm_pin_vcpus` 时请改为 8 |
| `reclaim_auto_evacuate` | stage2 | true | 原 false；关闭则 Spot 中断只做 DRY-RUN |
| `reclaim_snapshot_concurrency` | stage2 | 8 | 原 12 |
| `spot_recovery_od_recycle_enabled` | stage2 | false | 原 true；OD 回收的卷交接阶段存在已知 bug，修复前保持关闭 |

---

## Step 1: 创建 DynamoDB 状态表（必做，勿跳）

```bash
cd terraform/stage1-dynamodb
terraform init && terraform apply -auto-approve
# 验证：应看到 claude-sbx-sandboxes / -sandbox-events / -tap-idx
aws dynamodb list-tables --region us-east-1 | grep claude-sbx
```

> ⚠️ 漏掉这步 → 控制面 create 报 `ResourceNotFoundException`（见注意事项 2）。

---

## Step 1.5: 构建并上传含 vsock agent 的 min-rootfs（FC 专用，勿跳）

FC 的 exec 走 vsock 通道，rootfs 内必须有 `/sbin/vsock-exec-agent.py`（由 sbxinit 后台启动）。
用 `build-min-rootfs.sh` 构建。目标平台必须与 `NODE_ARCH` 一致：

```bash
cd ../..   # 回到仓库根
ACCT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="my-sandbox-snapshots-${ACCT}"
aws s3 mb "s3://${BUCKET}" --region us-east-1 2>/dev/null || true

# 按架构隔离 S3 key，避免 arm64 / amd64 rootfs 相互覆盖
if [ "$NODE_ARCH" = "amd64" ]; then
  export PLATFORM=linux/amd64 ROOTFS_KEY=rootfs/amd64/min-rootfs.tar.gz
else
  export PLATFORM=linux/arm64 ROOTFS_KEY=rootfs/arm64/min-rootfs.tar.gz
fi

bash scripts/build-min-rootfs.sh "${BUCKET}"

# 验证 vsock agent 确实进了 rootfs（可选）
aws s3 cp "s3://${BUCKET}/${ROOTFS_KEY}" /tmp/r.tgz --region us-east-1
tar tzf /tmp/r.tgz | grep -E 'sbin/(vsock-exec-agent.py|sbxinit)$'
```

> Mac 上 docker 未起：Graviton 可用 `colima start --cpu 4 --memory 8 --arch aarch64`；
> i7i 构建用 Docker 的 `linux/amd64` 平台。

---

## Step 1.6: 构建自定义镜像 / rootfs 模板（可选，vibe coding / web demo 用）

让 `image` 字段生效——沙盒按 image 选不同 rootfs 模板。`build-rootfs-image.sh <name> <bucket>`
产出 `rootfs-{name}.tar.gz`,节点会造成 `/opt/sbx/rootfs-{name}.ext4`,create `image={name}` 时 CoW 它。
内置 **`web`** 预设:自带 demo 首页 + 开机自起 :80 → 端口暴露打开即见站点。

```bash
# 构建 web 模板(与 min 同基底,叠加 demo 站点 + 开机自起 :80)
ROOTFS_PREFIX="rootfs/${NODE_ARCH}" PLATFORM="${PLATFORM}" \
  bash scripts/build-rootfs-image.sh web "${BUCKET}"
# → 上传到 s3://<bucket>/rootfs/rootfs-web.tar.gz
```

> 节点在 Step 2 apply 时按 `rootfs_images`(默认含 `web`)拉取这些模板造 ext4。
> **本步须在 Step 2 之前完成**(节点 userData 启动时拉);漏了则 create `image=web` 会回退默认 min(不报错)。
> 未列出的 image → 同样回退 min。控制面 `SANDBOX_IMAGES`(默认 `min,web`)决定 Portal 下拉列表。

---

## Step 2: 创建 EKS 集群 + Firecracker 沙盒节点组

```bash
cd terraform/phase3
MY_IP=$(curl -s https://checkip.amazonaws.com)   # 若出口 IP 不固定（NAT 池），用覆盖网段如 x.y.z.0/24
ACCT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="my-sandbox-snapshots-${ACCT}"

terraform init && terraform apply -auto-approve \
  -var="node_arch=${NODE_ARCH}" \
  -var="kubernetes_version=${KUBERNETES_VERSION}" \
  -var="sandbox_instance_type=${SANDBOX_INSTANCE_TYPE}" \
  -var="sandbox_az_index=${SANDBOX_AZ_INDEX}" \
  -var="system_instance_type=${SYSTEM_INSTANCE_TYPE}" \
  -var="system_node_count=${SYSTEM_NODE_COUNT}" \
  -var="rootfs_s3_uri=s3://${BUCKET}/${ROOTFS_KEY}" \
  -var="rootfs_images=web" \
  -var="endpoint_public_access_cidrs=[\"${MY_IP}/32\"]"
# rootfs_images(默认 web):节点额外拉 rootfs-{name}.tar.gz 造 /opt/sbx/rootfs-{name}.ext4 模板;
#   须在 Step 1.6 先构建上传对应模板。不需要自定义镜像可传 -var="rootfs_images="。
# 默认 1 台沙盒节点；跨机快照演示加 -var="sandbox_node_count=2"
aws eks update-kubeconfig --name claude-sbx --region us-east-1
kubectl wait node --all --for=condition=Ready --timeout=900s
```

若 ASG activity 报 `InsufficientInstanceCapacity`，说明所选规格在当前 AZ 暂时无
On-Demand 容量。保持单 AZ/EBS 约束，设置 `SANDBOX_AZ_INDEX=1`（region-b）或 `2`
（region-c）后重新 apply。可先用下面命令查看 AWS 的具体建议：

```bash
aws autoscaling describe-scaling-activities --region "$AWS_REGION" \
  --auto-scaling-group-name "<asg-name>" --max-items 5 \
  --query 'Activities[].StatusMessage' --output table
```

> ⚠️ `rootfs_s3_uri` 不传 → 用默认 juicefs 版 rootfs（无 vsock agent）→ exec 掉到 SSH 兜底并因 sbxinit 硬编码 IP 失败（见注意事项 4）。
> ⚠️ 节点可能冷启动抖动（NotReady）；记下**稳定 Ready** 的节点内网 IP，Step 6 的 `fc_nodes` 只填稳定节点。
>
> 直接进入 Step 5（构建镜像）→ Step 6（部署控制面）。POC 用 kubectl port-forward 访问控制面，
> 无需 ingress-nginx；沙盒节点即 phase3 的托管节点组，无需 Karpenter。

---

## Step 2-P: 私有部署（Private deployment，可选，替代 Step 2）

默认的 Step 2 是 POC 拓扑：EKS 公网 API endpoint（按 `endpoint_public_access_cidrs` 收窄）、
节点在公有子网并带公网 IP、无 NAT。共享账号 / 生产或任何"不允许公网暴露"的环境改用私有部署：
EKS API 只开私网 endpoint，所有节点组（system / sandbox / recovery standby）放私有子网、无公网 IP，
**必须**经单个 NAT Gateway 出网（占 1 个只出不进的 EIP，无入站暴露；VPC endpoints 只是附加项，
不支持无 NAT 的纯 endpoints 模式），只能通过 **SSM Session Manager** 访问。
所有新变量默认值都保持原行为（`endpoint_public_access_cidrs` 仍是必须显式传入的变量，任何列表都被接受）；
除新增的必填变量 `kubernetes_version`（见下方）外，其余默认行为不变。

> ⚠️ **只用于新建集群**：已有集群把 `nodes_in_private_subnets` 从 false 改为 true 会更换节点组子网，
> Terraform 将**替换全部 system / sandbox / standby 节点组**，运行中的沙盒中断、节点本地数据丢失。
> 确需迁移时先 suspend/快照并疏散沙盒，或直接新建私有集群。
>
> 组合校验写在 `data.aws_partition.deploy_guard` 的 precondition 里，`module.eks` 与跳板都引用它，
> 因此 `terraform apply -target=module.eks` 也会执行（不使用跨变量 validation，不提高 Terraform 版本要求）：两个 endpoint 不能同时关闭；
> 公网 endpoint 开启时必须显式传入 `endpoint_public_access_cidrs`（与原来的必填变量一致）；私有节点必须开 NAT；
> 私有节点与跳板必须开私网 endpoint（否则 API 流量经 NAT EIP 走公网 endpoint，被 CIDR 白名单拦截）；跳板需要私有节点。
>
> **过宽的公网 allowlist 只警告、不拒绝**：公网 endpoint 开启时，`endpoint_public_access_cidrs` 沿用原有行为接受任何列表；
> 若为空或含宽于 /8 的网段（如 `0.0.0.0/0`，等于对全网开放 API，仍受 IAM 鉴权），`check.wide_public_allowlist`
> 会在 plan/apply 输出 warning。建议改成实际出口 IP（`/32`），或用私有部署关闭公网 endpoint。
>
> **本变更面向新部署**：phase3 新增必填变量 `kubernetes_version`（major.minor，如 `1.37`；无默认值，空串/补丁号/范围写法都会在 plan 阶段报错），
> 统一用于 EKS 控制面与所有托管节点组。原先硬编码的 1.31 在 us-east-1 已是不再受支持的版本
> （`aws eks describe-cluster-versions --region us-east-1` 可查），新集群无法创建，所以新部署请传当前 standard support 的版本
> （撰写时 `1.37`，见 Step 0.5 的 `KUBERNETES_VERSION`）。
> **已有集群不要用本变更原地升级 Kubernetes 或 Karpenter**：EKS 只能逐个小版本升级，Karpenter 版本与 CRD 也要随之协调，
> 这套原地升级流程不在本变更范围内，由后续 issue「In-place upgrade guide for existing clusters」跟踪。
>
> **Karpenter（stage2，可选，新部署）**：`install_karpenter=true` 时必须显式传精确的 `karpenter_chart_version`（形如 `1.15.3`，
> 空串/范围写法会在 plan 阶段报错）。k8s 1.37 需要 Karpenter ≥ 1.15（兼容矩阵：1.35 需 ≥ 1.9，1.36 需 ≥ 1.13；旧的 1.3.3 最高只支持 k8s 1.32）。
> CRD 由独立的 `karpenter-crd` chart（同版本）先于控制器安装，控制器 `skip_crds`；这些 CRD 经 chart 自带的 `additionalAnnotations` 值带上
> `helm.sh/resource-policy: keep`，所以卸载 release（含把 `install_karpenter` 改回 `false`）**不会**删除 CRD 及其对象；
> 想让 CRD release 继续留在 Terraform 里可设 `retain_karpenter_crds=true`。这个值由 `tests/karpenter-crd-keep.test.sh` 渲染真实 chart 并用 YAML 解析器逐个 CRD 校验（含 `capacitybuffers.autoscaling.x-k8s.io`）。控制器策略补了新版需要的只读权限
> （`ec2:DescribeCapacityReservations`、`ec2:DescribeInstanceStatus`、`iam:ListInstanceProfiles`）。

| 变量（phase3） | 默认 | 私有部署 | 说明 |
|---|---|---|---|
| `endpoint_public_access` | `true` | `false` | 关闭 EKS 公网 API endpoint |
| `endpoint_private_access` | `true` | `true` | 私网 endpoint；与上面不能同时为 false；私有节点 / 跳板模式必须为 true |
| `endpoint_public_access_cidrs` | 无（必填） | 不传 | 仅公网 endpoint 开启时必须显式传入；宽于 /8 或空列表只触发 warning |
| `kubernetes_version` | 无（必填） | 同（新部署 `1.37`） | EKS 与节点组的 Kubernetes 版本（major.minor）；面向新部署，已有集群不要原地升级 |
| `nodes_in_private_subnets` | `false` | `true` | 三类节点组全放私有子网；VPC 不再给公有子网自动分配公网 IP；自动给节点角色挂 `AmazonSSMManagedInstanceCore`；公有子网去掉 `kubernetes.io/role/elb` 标签（只是辅助，真正的 LB 暴露控制在 stage2 的 admission policy，见下） |
| `enable_nat_gateway` | `false` | `true` | 单 NAT Gateway（1 个只出不进的 EIP）。私有节点**必须**开：bootstrap 从 GitHub 下载 Firecracker、dnf / juicefs.com 装包，LiteLLM 镜像在 ghcr.io |
| `enable_vpc_endpoints` | `false` | 可选 | NAT 之外的附加项：S3 / DynamoDB gateway endpoint + `vpc_interface_endpoint_services` 的 interface endpoint（私有 DNS，SG 只放行 VPC CIDR 的 443，只建在服务实际提供的 AZ）。AWS API 流量不出 VPC、省 NAT 流量费；interface endpoint 按小时 × AZ 计费 |
| `vpc_interface_endpoint_services` | ecr.api, ecr.dkr, sts, eks, eks-auth, ssm, ssmmessages, ec2, logs, autoscaling | — | 服务短名列表。`ec2messages` 默认不建（新版 SSM agent 走 ssmmessages；2024 年后开放的 Region 不提供），旧 agent 需要时自行加入 |
| `vpc_interface_endpoint_az_indices` | `[0,1,2]` | 测试可 `[0]` | interface endpoint 放在哪些 AZ |
| `node_ssm_access` | `false` | 自动 | 公有子网部署也想用 SSM 时设 true |
| `create_ssm_jump_host` | `false` | `true` | 私有子网里一台 `t4g.nano` SSM 跳板：无公网 IP、无入站规则、只有 SSM 权限，允许访问 EKS 私网 endpoint 443 |
| `ssm_jump_host_instance_type` | `t4g.nano` | 默认即可 | SSM 跳板实例类型（Graviton，AL2023 arm64） |
| `default_tags` | `{}` | 建议 | provider default_tags（stage1 / stage2 同名变量），例如 `{Project="x",Owner="y"}` |

```bash
cd terraform/phase3
ACCT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="my-sandbox-snapshots-${ACCT}"

terraform init && terraform apply -auto-approve \
  -var="node_arch=${NODE_ARCH}" \
  -var="kubernetes_version=${KUBERNETES_VERSION}" \
  -var="sandbox_instance_type=${SANDBOX_INSTANCE_TYPE}" \
  -var="sandbox_az_index=${SANDBOX_AZ_INDEX}" \
  -var="system_instance_type=${SYSTEM_INSTANCE_TYPE}" \
  -var="system_node_count=${SYSTEM_NODE_COUNT}" \
  -var="rootfs_s3_uri=s3://${BUCKET}/${ROOTFS_KEY}" \
  -var="rootfs_images=web" \
  -var="endpoint_public_access=false" \
  -var="nodes_in_private_subnets=true" \
  -var="enable_nat_gateway=true" \
  -var="create_ssm_jump_host=true"
#   可选：-var="enable_vpc_endpoints=true" -var='vpc_interface_endpoint_az_indices=[0]'
```

**访问私有 API endpoint（本机，经 SSM 端口转发）**：需要本机安装
[Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)。

```bash
# 终端 1：常驻端口转发（127.0.0.1:8443 → 私网 endpoint:443）
eval "$(terraform output -raw ssm_port_forward_command)"

# 终端 2：kubeconfig 指向本机转发端口，TLS 仍按集群真实主机名校验
EKS_HOST=$(terraform output -raw cluster_endpoint | sed 's#^https://##')
aws eks update-kubeconfig --name claude-sbx --region us-east-1
CTX=$(kubectl config current-context)
kubectl config set-cluster "$CTX" --server=https://127.0.0.1:8443 --tls-server-name="$EKS_HOST"
kubectl get nodes -o wide   # 节点 EXTERNAL-IP 应为 <none>
```

**stage2 从 VPC 外运行**：保持终端 1 的转发，Step 6 的 `terraform apply` / `destroy` 额外传
`-var="kube_api_server_override=https://127.0.0.1:8443"`（只接受 `https://127.0.0.1|localhost[:port]`）。
kubernetes / helm provider 改连本机端口，`tls_server_name` 自动取集群 endpoint 主机名，CA 仍取自集群。
stage2 里的 `local-exec`（Karpenter NodePool、P2 可观测性）不再使用调用者当前的 kubectl context：
每次执行都用 `aws eks update-kubeconfig --kubeconfig <临时文件>` 为本集群生成一次性 kubeconfig，
设置了 `kube_api_server_override` 时同样改走本机转发并按真实主机名校验 TLS。

**stage2 私有模式**（自动开启：phase3 `nodes_in_private_subnets=true` 会给集群打 tag
`sandbox.memorion.ai/node-subnets=private`，stage2 读取它；公网 endpoint 关闭时也自动开启；其他情况可显式
`-var="private_deployment=true"`）：
- 安装 ValidatingAdmissionPolicy `sbx-internal-load-balancers-only`：`type: LoadBalancer` 的 Service 必须同时声明
  `service.beta.kubernetes.io/aws-load-balancer-internal: "true"` 与 `service.beta.kubernetes.io/aws-load-balancer-scheme: internal`
  （in-tree 与 AWS Load Balancer Controller 都只会建 internal LB），且 `spec.loadBalancerSourceRanges` 必填、只能是 VPC CIDR
  （省略时 in-tree NLB 会给节点 SG 加 `0.0.0.0/0` 的 NodePort 入站规则），不得用注解覆盖源网段或安全组；
  ALB Ingress（class `alb` 或带 `alb.ingress.kubernetes.io/` 注解）必须 internal、`inbound-cidrs` 只含 VPC CIDR、不得覆盖
  `security-groups` / `security-group-prefix-lists`；`IngressClassParams` 必须 internal 且 `inboundCIDRs` 只含 VPC CIDR。这才是暴露控制；子网标签只是辅助（NAT 拓扑仍有走 IGW 的公有子网，
  控制器仍可能发现它们）。策略只约束之后的 CREATE/UPDATE（正在删除的对象放行，finalizer 可正常移除）：
  启用前已存在的 internet-facing LB 不会被回收，私有部署应从新集群开始，或先删掉存量公网 LB。
  未覆盖 Gateway API、IngressClass 名不是 `alb` 且无 ALB 注解的 Ingress 等其它 LB 来源（本平台不安装 AWS Load Balancer Controller / Gateway API）。
- 私有模式下**默认不装 ingress-nginx**（即使 `create_ingress_nginx=true`）；确需时传 `-var="private_ingress_nginx=true"`，
  只建 internal NLB，`loadBalancerSourceRanges` 固定为 VPC CIDR。私有模式下 `expose_control_plane=true` 要求同时开 `private_ingress_nginx=true`，否则 plan 报错。
- `install_karpenter=true` 时，Karpenter 子网按 phase3 的节点拓扑（上述集群 tag）选择：私有节点 → 私有子网（`internal-elb` 标签），
  否则沿用公有子网。只关闭公网 API、节点仍在公有子网（无 NAT）时不会把 Karpenter 节点放进无出网的私有子网；
  显式 `karpenter_private_subnets=true` 但集群不是私有节点拓扑时 plan 报错。
- 不要启用 Step 6.5 的公网 NLB；控制面 / Portal / 预览一律用 `kubectl port-forward`（经同一条 SSM 转发链路）访问。

替代方案：在 VPC 内的 SSM 托管主机（例如跳板本身，自行装 terraform/kubectl/helm 并授予部署所需 IAM 权限）
上直接执行 stage2，不需要 `kube_api_server_override`。跳板默认只有 SSM 权限，不建议给它长期挂管理员权限。

> **在 VPC 内运行 phase3 / stage2 且 `enable_vpc_endpoints=true` 时的 OIDC 说明**：`eks` interface endpoint 开了私有 DNS，
> 只覆盖 EKS API（`eks.<region>.amazonaws.com`），**不**提供集群 OIDC issuer（`oidc.eks.<region>.amazonaws.com`）。
> phase3 的 EKS 模块用 `tls_certificate` 数据源读取 issuer 证书来建 IRSA OIDC provider，stage2 / IRSA 也会访问 issuer
> 的 discovery 文档；在 VPC 内执行时这些请求经 NAT 出网（私有部署必须开 NAT，因此可用）。若自行去掉 NAT 或用
> 出口防火墙，需放行 `oidc.eks.<region>.amazonaws.com:443`。

**guest 出网说明**：沙盒 guest 经宿主 NAT 出网，`SBX-GUEST-FWD` 只拦截 IMDS、Pod Identity、其他 guest 与 8002，
因此 guest 可以连到 VPC 内的 443（含 interface endpoint 与 EKS 私网 endpoint）。这些调用仍需 AWS / Kubernetes 凭证
（guest 拿不到节点凭证），但如需更严，可为 endpoint 配 endpoint policy，或在宿主 guest 链中拦截 VPC CIDR。

**SSM 访问节点**：私有部署下节点角色自动有 `AmazonSSMManagedInstanceCore`，NAT（或 ssm/ssmmessages
interface endpoint）提供到 SSM 的路径：

```bash
aws ssm start-session --target <instance-id>
aws ssm send-command --document-name AWS-RunShellScript --instance-ids <instance-id> \
  --parameters 'commands=["sudo systemctl status kubelet --no-pager"]'
```

**回归测试**（只 plan、不建资源，需要 Terraform ≥ 1.11）：`cd terraform/phase3 && terraform test`（需可读的 AWS 凭证，
data source 会访问 AWS API）覆盖默认拓扑不变、私有拓扑无公网 IP/入站、各项组合校验；
`cd terraform/stage2-control-plane && terraform test`（全部 provider mock）覆盖私有模式自动识别、ingress-nginx 默认不装、
LB 源网段只含 VPC CIDR、Karpenter 子网跟随 phase3 节点拓扑。

清理时 phase3 `terraform destroy` 传与 apply 相同的私有部署变量（无需 `endpoint_public_access_cidrs`）；
stage2 destroy 同样需要端口转发和 `kube_api_server_override`。

---

## Step 5: 创建 ECR 仓库并构建对应架构镜像

```bash
# claude-sbx 仓库已由 Step 2 的 Terraform 自动创建，只需建以下两个：
ACCT=$(aws sts get-caller-identity --query Account --output text)
aws ecr create-repository --repository-name sandbox-control-plane --region us-east-1 2>/dev/null || true
aws ecr create-repository --repository-name node-agent --region us-east-1 2>/dev/null || true

# 控制面运行在 Graviton system 节点；node-agent 跟随 sandbox 数据节点。
bash scripts/build_and_push.sh \
  --control-plane-platform linux/arm64 \
  --node-agent-platform "${PLATFORM}"

# 也可在目标架构 EC2 上原生构建
```

node-agent 镜像不包含 SSH 私钥，exec 默认使用 vsock。若确需 SSH fallback，应在
运行时通过 Kubernetes Secret 只读挂载 `/root/.ssh/id_ed25519`，不要写入镜像层。

guest 网络隔离:每个沙盒的 guest IP 由 `tap_idx` 派生(/30,>255 后取模回绕,不同 idx 可能撞同一 /30)。
node-agent 维护本节点的 tap 名/子网预留表:create / 模板 create / resume 在写任何文件前预留,冲突返回 409
`{"reason": "tap_address_conflict"}`(不含占用方信息);预留一直保留到 destroy(suspend 期间也保留,IP 固化在快照里),
node-agent 重启或接管 state EBS 后从各沙盒 `runtime.json` 重建(`runtime.json` 存在但读不出时记 error 日志
`tap_reservation_metadata_unreadable`,该沙盒的地址无法预留);读不到内核地址清单时返回 503 拒绝建 tap。
内核里无主的 tap 设备(含同名残留)同样视为占用,不删不复用。
tap 设备的属主 uid/gid 即该沙盒的 VMM uid/gid,降权运行的 Firecracker 可以打开它,其他沙盒的 uid 打不开;`ip tuntap add` 失败时直接报错,不沿用已有设备。
控制面 create 收到该 409 会换新 `tap_idx` 重试(控制面 env `SANDBOX_TAP_CONFLICT_RETRIES`,默认 5 次);resume 无法换址,沙盒保持 suspended/slept(API 返回 409),冲突解除后可再次 resume。
Spot 恢复中的 resume 遇到该冲突时,沙盒置为 suspended(`node` 指向目标节点,`recovery_phase` 为错误 reason(如 `tap_address_conflict`),
原因见 `recovery_error`),不转 `recovery_failed`;迁回(repatriation)遇到冲突沿用其会话重试(`repatriation_failed`,下一轮再试)。
可重试的节点错误(409 `tap_address_conflict` / 409 `sandbox_busy`(暖池来源正被别的操作占用)/ 503
`tap_inventory_unavailable` / 409 `tap_quarantined` / 409 `vmm_stop_unconfirmed`)在控制面是类型化结果:CRD 模式下 Operator 记 `retry_operation_id/retry_reason/retry_not_before`
并按指数退避(`CRD_RETRY_BASE_S`=5、`CRD_RETRY_MAX_S`=300)重试,API 对该操作直接返回 409/503(含 `retry_after_s`)而不是 504;
create 遇 503 换节点;CRD create 遇可重试错误返回 202(含 `id`、`retrying: true`,Operator 退避后继续创建,不要重复 create)。非 CRD 模式下 create 遇可重试错误返回 409/503(含 `reason`),占位记录已删,可直接重试(例外:`warm_claim_unconfirmed` 保留占位记录,见下)。暖池 claim 遇可重试错误(且没有残留的 resume 钉子)把 warm 放回池子(最多 `WARM_CLAIM_REQUEUE_MAX`=3 次);其它失败(含钉子仍在)先 `destroy_confirmed` 再删记录,确认不了标
`discard_pending` 由补池循环重试。失败路径若无法确认 VMM 已停,node-agent 把该沙盒的预留"隔离"
(`{SBX_BASE}/{id}/tap-quarantine.json`,重启后恢复),不删文件、同 id 重试也拒绝(409 `{"reason": "tap_quarantined"}`),直到 destroy 确认 VMM 已停;
destroy 确认不了就报错、什么都不删。"明确已停"的判定:`sbx-vmm-runtime status` 新增 `stopped` 字段(与 `active` 并存、含义不变),仅当 systemd ActiveState 为
inactive/failed、MainPID 明确为 0(缺失不算)且 cgroup 为空时为 true(cgroup 目录不存在时,须能从可读的祖先目录证明它确实不存在);deactivating / 状态读不到 / cgroup 非空或无法证明为空一律是未确认(cgroup 判定只支持 cgroup v2,
`CGROUP_ROOT` 下读不到 `cgroup.controllers` 同样算未确认),node-agent 还会扫
legacy(systemd 之前)遗留的 Firecracker 子进程,扫不了也算未确认。未确认时 destroy 返回 409 `vmm_stop_unconfirmed`;suspend 同样要先确认停止,否则返回该 409 且不把沙盒标为 suspended(宿主 stop 命令失败或超时也由这项检查判定,不再直接变成通用 500)
(旧版 DELETE 同样透传并保留记录)。resume 前把真实目标节点写进记录的 `resume_target_node`,应答丢失后的重试必须回到同一节点;
暖池 claim 失败后在该节点确认 real id 已清理之前,不允许冷建(409 `warm_claim_unconfirmed`,记录与 journal 原样保留;非 CRD 模式的 create 响应带 `id`,需先 DELETE 该 id 再重新 create)。该钉子只在 node-agent 明确回滚(类型化错误,且钉子是本次 resume 调用写入的;`tap_quarantined` 除外)、resume 成功被接管,或暖池 claim 失败后已确认目标节点清理干净时放开;连不上节点 / 心跳过期都不算"VM 已消失"。例外:Spot 恢复流程中,若 EC2 `DescribeInstances` 按私网 IP 确认钉住节点的实例已全部 `terminated` / `stopped`,也会放开钉子并重试 resume(查不到实例则保持钉住;已终止实例可能按 IP 查不到)。
对这种沙盒 DELETE 会同时清理记录节点与钉住的节点(清理确认不了就返回 409 / 保留记录,CRD 模式下 Operator 退避重试)。
非 CRD 模式下,DELETE 清理因其它错误拿不到确认(如钉住的节点连不上)时返回 503 `sandbox cleanup is not confirmed; retry later`,沙盒与记录原样保留,稍后重试 DELETE。
**升级顺序**:先升级宿主上的 `sbx-vmm-runtime`(新增 `stopped` / `cgroup_empty` 字段,`check` 报告 `contract: 3` 与
`strict-stop`、`strict-start` 能力),再升级 node-agent;反过来 node-agent 读不到完整的停止证据会把所有 destroy 当作未确认(409),
旧 helper 会拒绝 node-agent 使用的 `stop-strict` / `start --contract`,不会执行它只看 `is-active` 的 `stop`。sandbox 与 recovery 节点都要按上文「首次从旧 Pod-cgroup 版本升级」一条核对 helper 契约。state 卷移交(recovery unmount)时,本节点内存中的预留与隔离状态一并清空,隔离标记随卷走,目标节点 mount 后重建。state 卷同卷重入 mount 幂等(迁回重试时已 resume 的沙盒不再阻塞)。
入站反代与 WebSocket 隧道用 `SO_BINDTODEVICE` 绑定沙盒自己的 tap;SSH 兜底(exec 与 JuiceFS suspend flush)经
`ProxyCommand=guest_relay.py` 走同样的设备绑定连接,不按 IP 路由。

---

## Step 6: 部署控制面 + node-agent（Firecracker 模式）

```bash
cd terraform/stage2-control-plane
terraform init

ACCT=$(aws sts get-caller-identity --query Account --output text)
S3_BUCKET="my-sandbox-snapshots-${ACCT}"
aws s3 mb s3://${S3_BUCKET} --region us-east-1 2>/dev/null || true

# 生成随机 API key（生产必填，不能留空，否则写操作全 503）
API_KEY=$(openssl rand -hex 32)
LITELLM_KEY=$(openssl rand -hex 32)
echo "API_KEY: $API_KEY  （保存好，后续 curl 鉴权用）"

# FC 模式关键：只从【稳定 Ready】的 sandbox 数据节点取内网 IP
FC_NODES=$(kubectl get nodes -l sandbox=true \
  -o jsonpath='{range .items[*]}{.status.addresses[?(@.type=="InternalIP")].address}{","}{end}' \
  | sed 's/,$//')
echo "FC_NODES=$FC_NODES  （若含 NotReady 节点，手动改成只留稳定的）"

terraform apply -auto-approve \
  -var="node_arch=${NODE_ARCH}" \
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

# Terraform 自动完成：
# - 控制面 ↔ node-agent 的 HMAC 密钥(random_password → Secret node-agent-auth,无需手工传入)
# - IRSA 角色（控制面 / node-agent / LiteLLM）
# - K8s 资源（sandbox-system namespace + 控制面 Deployment + node-agent DaemonSet）
# - api-keys / node-agent-auth Secret + ConfigMap（FC_NODES 经 env_from 注入控制面）
```

> ⚠️ **FC_NODES 只填稳定的 sandbox 节点**：不能使用无 label 的 `kubectl get nodes`，
> 否则会把 system 节点误当 Firecracker 宿主。控制面 `_pick_node` 串行探每个节点
> `/health`，遇不可达节点会阻塞。改完可热更新：
> `kubectl set env deployment/sandbox-control-plane -n sandbox-system FC_NODES=<稳定数据节点IP>`。
>
> **常见问题：** Terraform `Unexpected Identity Change` 错误 → 清理 state 重试：
> ```bash
> terraform state rm kubernetes_deployment.control_plane
> terraform apply ...
> ```

跳到 Step 9 验证。

---

## Step 6.2: 部署可观测性（P1，推荐）

控制面与 node-agent 均暴露低基数 `/metrics`，并提供 `/livez`、`/readyz`。指标不包含
`sandbox_id`，避免实例规模直接放大 Prometheus series。快照生成 SHA-256 manifest，
恢复前校验；校验失败会拒绝恢复并增加错误指标。

### 模式 A：集群内 Prometheus + Alertmanager + Grafana

先设置 Terraform 环境变量，再重新执行 Step 6 的完整 `terraform apply`，保持原参数值不变：

```bash
export TF_VAR_enable_observability_stack=true
export TF_VAR_grafana_admin_password="$(openssl rand -base64 32 | tr -d '\n')"

# 重新执行 Step 6 的 terraform apply；无需再追加 -var。
```

`grafana_admin_password` 至少 16 字符，通过 Helm `set_sensitive` 传入。不要打印密码或提交
tfvars/state；后续 apply 应复用原值，可从 `monitoring/sandbox-monitoring-grafana` Secret
读取到当前 shell，而不是重新生成。

```bash
export TF_VAR_grafana_admin_password="$(
  kubectl get secret sandbox-monitoring-grafana -n monitoring \
    -o jsonpath='{.data.admin-password}' | base64 --decode
)"
```

Terraform 安装并配置：

- `kube-prometheus-stack`（chart 固定版本见 `observability_chart_version`）
- control-plane ServiceMonitor 与 node-agent PodMonitor
- 5 类告警：唤醒体验、快照完整性、节点容量、孤儿增长、控制面退化
- `Sandbox Platform` Dashboard：8 个低基数面板
- Prometheus 3 天本地 retention；组件固定到 system 节点，node-exporter 容忍 sandbox taint

访问方式：

```bash
terraform output prometheus_port_forward
terraform output grafana_port_forward
terraform output alertmanager_port_forward

kubectl -n monitoring port-forward svc/sandbox-monitoring-prometheus 9090:9090
# 新终端验证 targets 与 remote-write 前的本地采集
curl -fsS http://127.0.0.1:9090/api/v1/targets | \
  jq '{active:(.data.activeTargets|length),up:([.data.activeTargets[]|select(.health=="up")]|length)}'
```

### 模式 B：增加 Amazon Managed Service for Prometheus（AMP）

AMP 依赖模式 A，不能单独启用：

```bash
export TF_VAR_enable_amp_remote_write=true

# 现在逐字重新执行 Step 6 的完整 terraform apply，然后查看输出：

terraform output amp_workspace_id
terraform output amp_query_endpoint
```

Terraform 会创建 AMP workspace、Prometheus IRSA role 和最小
`aps:RemoteWrite` policy，并给 Prometheus 配置 SigV4 remote-write。Prometheus Pod
template annotation 会在角色或配置变化时触发受控滚动。

```bash
# 本地 Prometheus 中确认 remote-write 无失败；先执行上面的 port-forward
curl -fsSG http://127.0.0.1:9090/api/v1/query \
  --data-urlencode 'query=sum(prometheus_remote_storage_samples_failed_total)' | jq
curl -fsSG http://127.0.0.1:9090/api/v1/query \
  --data-urlencode 'query=sum(prometheus_remote_storage_samples_total)' | jq

# IRSA 必须同时存在于 Prometheus 容器
POD=$(kubectl get pod -n monitoring -l app.kubernetes.io/name=prometheus \
  -o jsonpath='{.items[0].metadata.name}')
kubectl get pod "$POD" -n monitoring -o json | jq \
  '[.spec.containers[].env[]?|select(.name=="AWS_ROLE_ARN" or .name=="AWS_WEB_IDENTITY_TOKEN_FILE")|.name]'
```

### 模式 C：让现有 Amazon Managed Grafana（AMG）查询 AMP

先创建或选择一个 `ACTIVE` AMG workspace，并配置 VPC 连接。将 workspace ID、VPC、
AMG 使用的子网和安全组传给同一次 apply：

```bash
export TF_VAR_managed_grafana_workspace_id="g-xxxxxxxxxx"
export TF_VAR_managed_grafana_vpc_id="vpc-id"
export TF_VAR_managed_grafana_subnet_ids='["subnet-a","subnet-b"]'
export TF_VAR_managed_grafana_security_group_id="amg-workspace-sg"

# 现在逐字重新执行 Step 6 的完整 terraform apply，然后查看输出：

terraform output managed_grafana_endpoint
terraform output managed_grafana_amp_vpc_endpoint_id
```

Terraform 会把 AMP 查询权限附加到 AMG workspace role，并在 AMG VPC 创建
`aps-workspaces` Interface Endpoint。Endpoint 专用安全组只允许 AMG workspace SG
的 TCP/443。若不传 `managed_grafana_vpc_id`，不会创建 PrivateLink。

最后在 AMG 中创建 Prometheus datasource（可用 AWS Console 的 workspace
`Data sources` 页面）：

| 设置 | 值 |
|---|---|
| Name / UID | `Sandbox AMP` / `sandbox-amp` |
| URL | `terraform output -raw amp_query_endpoint` |
| SigV4 auth | Enabled |
| SigV4 region | 与 `var.region` 相同 |
| Authentication provider | Workspace IAM role / default AWS SDK credentials |
| Default datasource | Enabled（Dashboard 查询未硬编码 datasource UID） |

保存后 `Save & test` 必须返回 `Successfully queried the Prometheus API`。导出 Terraform
生成的 Dashboard JSON，再从 AMG 的 `Dashboards → New → Import` 导入：

```bash
kubectl get configmap sandbox-platform-dashboard -n monitoring \
  -o jsonpath='{.data.sandbox-platform\.json}' > /tmp/sandbox-platform.json
```

导入后至少验证：

```promql
count(up{namespace="sandbox-system",service="sandbox-control-plane"})
count(up{namespace="sandbox-system",job="monitoring/sandbox-node-agent"})
```

AMG API 自动化测试如果临时创建 service account/token，必须在测试结束后立即删除；
不要把 token 写入日志、文档或 shell history。2026-08-12 的真实 AWS 验证证据见
[P1 可观测性真机测试报告](P1可观测性-真机测试报告-2026-08-12.md)。

### 模式 D：集中日志、跨组件 tracing 与 AMG 自动配置

模式 D 要求模式 A、B 已启用，并要求模式 C 的 AMG workspace 参数完整：

```bash
export TF_VAR_enable_p2_observability=true

# 逐字重新执行 Step 6 的完整 terraform apply。
terraform output cloudwatch_platform_log_group
terraform output adot_otlp_http_endpoint
```

Terraform 将部署：

- `aws-for-fluent-bit` DaemonSet，仅把 `sandbox-system` 与 `monitoring` 日志写入
  `/aws/eks/<cluster>/sandbox-platform`，默认保留 30 天；
- 两副本 ADOT Collector，通过 IRSA 写入 AWS X-Ray；
- control-plane/node-agent 的 W3C `traceparent` 传播和 `trace_id`/`span_id` JSON 日志；
- `configure-managed-grafana.sh`：创建 15 分钟 AMG service-account token，幂等 upsert
  `sandbox-amp` datasource 和 `sandbox-platform` Dashboard，健康检查后立即删除凭据。

按 correlation ID 验证 CloudWatch Logs：

```bash
aws logs start-query \
  --log-group-name "/aws/eks/${CLUSTER}/sandbox-platform" \
  --start-time "$(( $(date +%s) - 900 ))" --end-time "$(date +%s)" \
  --query-string 'fields @logStream, request_id, trace_id, event | filter request_id="<REQUEST_ID>"'
```

从日志取得 32 位 `trace_id` 后转换为 X-Ray ID：

```bash
TRACE_HEX="<32-hex-trace-id>"
aws xray batch-get-traces \
  --trace-ids "1-${TRACE_HEX:0:8}-${TRACE_HEX:8}" --region "$AWS_REGION"
```

应同时看到 control-plane server segment、node-agent client/server segment。完整证据见
[P2 可观测性真机测试报告](P2可观测性-真机测试报告-2026-08-12.md)。

---

## Step 6.5: 启用沙盒端口暴露（可选，vibe coding / web 预览需要）

让沙盒内的 web 服务（如 :80 / :3000）能从集群外访问。链路：
`用户 → NLB → ingress-nginx → 控制面 /s/{id}/{port}/ → node-agent /proxy → guest`。
用**路径**（非子域名）路由，天然支持**多个沙盒暴露同一内部端口**（如两个沙盒都开 80）。

> 不需要端口暴露（只用 exec/API）可**跳过本步**，Step 6 已足够。

```bash
cd terraform/stage2-control-plane
ACCT=$(aws sts get-caller-identity --query Account --output text)
S3_BUCKET="my-sandbox-snapshots-${ACCT}"
FC_NODES="<Step 6 用的稳定节点 IP>"
API_KEY="<Step 6 生成的 API_KEY>"
LITELLM_KEY="<Step 6 生成的 LITELLM_KEY>"

# 1) 重新 apply，打开 create_ingress_nginx（拉起共享 NLB）。其余 var 与 Step 6 保持一致。
terraform apply -auto-approve \
  -var="node_arch=${NODE_ARCH}" \
  -var="fc_nodes=${FC_NODES}" \
  -var="sandbox_image=public.ecr.aws/amazonlinux/amazonlinux:2023" \
  -var="control_plane_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/sandbox-control-plane:latest" \
  -var="node_agent_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/node-agent:latest" \
  -var="snapshot_s3_bucket=${S3_BUCKET}" \
  -var="enable_fargate=false" \
  -var="create_ingress_nginx=true" \
  -var="sandbox_domain=sbx.example.com" \
  -var="api_keys=${API_KEY}" \
  -var="litellm_master_key=${LITELLM_KEY}"

# 2) 等 NLB 就绪，取它的自带域名（约 2-3 分钟才会 provision 出 hostname）
NLB_HOST=$(kubectl get svc -n ingress-nginx ingress-nginx-controller \
  -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')
echo "NLB_HOST=$NLB_HOST"   # 形如 xxxx.elb.us-east-1.amazonaws.com

# 3) 把 NLB 域名回填给控制面（Portal 用它拼可点击 URL）。二选一：
#    a) 快速热更新（不改 terraform state）：
kubectl set env deployment/sandbox-control-plane -n sandbox-system NLB_HOSTNAME="$NLB_HOST"
#    b) 或重新 apply 固化：上面命令再加 -var="nlb_hostname=${NLB_HOST}"

# 4) 加一条 Ingress，把 /s 路径路由到控制面（sandbox-proxy）。NLB 自带域名无证书，走 HTTP。
kubectl apply -f - <<EOF
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: sandbox-proxy
  namespace: sandbox-system
  annotations:
    nginx.ingress.kubernetes.io/proxy-read-timeout: "3600"
spec:
  ingressClassName: nginx
  rules:
  - http:
      paths:
      - path: /s
        pathType: Prefix
        backend: { service: { name: sandbox-control-plane, port: { number: 80 } } }
EOF
```

> ⚠️ **安全与开关**（控制面 env，均可 `kubectl set env deployment/sandbox-control-plane -n sandbox-system ...` 热更新）：
> - **`ALLOW_ALL_PORTS`**（默认 `1`）：任意端口都可暴露,用户 guest 内起在任何端口都能经 `/s/{id}/{port}/` 访问,无需 create 时声明。设 `0` 退回"仅 `services` 声明端口"白名单模式(多租户生产更安全;未声明任何 `services` 时所有端口都拒绝)。
> - **推荐/受支持的部署:完全隔离的预览域名**(`PREVIEW_DOMAIN` + `PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1`)。多租户和任何需要预览鉴权(`EXPOSE_TOKEN`)、终端、Cookie/storage 应用的场景都应使用它;**共享 origin 仅作 demo(公开预览、无鉴权)**。步骤:
>   1. **域名与 PSL**:选一个专用于预览的域名(如 `preview.example.net`),**把它列入 [Public Suffix List](https://publicsuffix.org/)**(或让每个沙盒用独立的可注册站点)。仅与 API/Portal 分开不够,否则 guest JS 能给父域种 Cookie 影响兄弟沙盒。
>   2. **通配 DNS**:`*.preview.example.net` 指向控制面入口(NLB/ALB)。
>   3. **通配 TLS 证书**:`*.preview.example.net`(ACM 或 cert-manager),在入口终止 TLS。
>   4. **Ingress**:上面的 Ingress 只路由 `/s`,为 Host `*.preview.example.net` 增加一条 `path: /` 指向 `sandbox-control-plane:80` 的规则(只在设置 `PREVIEW_DOMAIN` 之后再加,见下文迁移)。
>   5. **控制面 env**:`PREVIEW_DOMAIN=preview.example.net`、`PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1`、`EXPOSE_TOKEN=<随机串>`(需要鉴权时),`PROXY_BASE_URL=https://<控制面域名>`。
>   6. 验证:`curl -I https://<id>-<port>.preview.example.net/`;`GET /admin/cluster` 的 `preview_isolated` 为 `true`。
> - **共享 origin(未设 `PREVIEW_DOMAIN`)= demo-only**:预览在 CSP sandbox 下运行(opaque origin,同源 fetch/XHR、Cookie、storage、ES module、service worker 不可用),且**不支持预览鉴权**:`EXPOSE_TOKEN` 非空时 `/s/` 一律返回 `403 preview_auth_requires_isolated_origin`,`GET /sandboxes/{id}/preview` 返回 409,控制面启动日志会打印 WARNING,提示配置隔离预览域名。(未设 `EXPOSE_TOKEN` 的公开预览仍可在共享 origin 下使用。)终端也要求隔离 origin。
> - **`EXPOSE_TOKEN`**（默认空=公开）：设置后访问 `/s/` 必须带凭证。多租户部署必须开启。
>   - 浏览器 URL(`?token=`)和 Cookie `sbx_token` 里**只接受预览能力(capability)**:控制面按 `(沙盒, 端口)` 签发的短期 HMAC(`v1.<过期时间>.<mac>`,有效期 `PREVIEW_CAP_TTL_S`,默认 8 小时),由 `GET /sandboxes/{id}/preview?port=N`(租户 API key 鉴权)获取;泄露的能力只能打开这一个沙盒端口。集群共享的 `EXPOSE_TOKEN` 本身**不能再放进 URL**(guest 页面可读 `location`),只能由非浏览器客户端放在 `X-Sbx-Token` 头里。`/admin/cluster` 不再返回 `expose_token`(改为 `expose_auth: true/false`)。
>   - **升级注意**:写死 `?token=<EXPOSE_TOKEN>` 的旧链接/脚本会得到 401,改为先调 `GET /sandboxes/{id}/preview?port=N` 取 `url`,或改用 `X-Sbx-Token` 头。网关校验后会剥离这些凭证,不转发给 guest。
> - **`PREVIEW_DOMAIN`**（推荐设置;留空=共享 origin,仅 demo）：设置后(如 `preview.example.net`)预览改为每沙盒独立 origin `{PREVIEW_SCHEME}://{id}-{port}.{PREVIEW_DOMAIN}/`,`/s/` 308 跳转过去,预览子域名上只服务反代不服务 API。需要通配 DNS `*.{PREVIEW_DOMAIN}` 与通配证书指向控制面入口(上面的 Ingress 只路由 `/s`,还需为 Host `*.{PREVIEW_DOMAIN}` 增加一条 `path: /` 指向控制面的规则)。`PREVIEW_SCHEME` 默认 `https`。
>   - **`PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX`**（默认空=未断言,fail closed）：只有 `PREVIEW_DOMAIN` 已列入 [Public Suffix List](https://publicsuffix.org/)(或每个沙盒用独立的可注册站点)时,运维方才设为 `1`。只和 API/Portal 用不同域名**不够**:兄弟子域名同属一个可注册域时,guest JS 可以 `document.cookie = "...; Domain=preview.example.net"` 给父域种 Cookie,发到其他沙盒。未断言时独立域名下仍保留 CSP sandbox(页面为 opaque origin,不能写 Cookie、不能用 storage),guest 的 CORS 头不放行,浏览器 WebSocket 同共享 origin 一样不带环境凭证;断言后才去掉 CSP sandbox、放行 guest `Access-Control-*`,并按 `Origin` 校验 WebSocket。`/admin/cluster` 的 `preview_isolated` 反映是否完全隔离。
>   - 完全隔离时,浏览器发起的 WebSocket 握手 `Origin` 必须与本沙盒规范 origin 完全一致(scheme == `PREVIEW_SCHEME`、主机名 == `{id}-{port}.{PREVIEW_DOMAIN}`、有效端口 == 请求 Host 的有效端口),否则 403(在查找/唤醒沙盒之前拒绝)。
>   - **迁移/灰度**:① 先备好通配 DNS 和证书;② 设 `PREVIEW_DOMAIN`(确认 PSL 后再加 `PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1`)并滚动控制面,随即添加 Ingress Host 规则(两步之间预览会短暂不可用;不要提前加这条 `path: /` 规则,未设 `PREVIEW_DOMAIN` 时该 Host 上提供的是控制面 API),再用 `curl -H "Host: <id>-<port>.<PREVIEW_DOMAIN>" http://<控制面入口>/` 验证能到预览;③ 旧的 `/s/` 链接会被 308 到新 origin(普通页面无感),但**浏览器不会对 WebSocket 握手跟随 308**——应用里写死 `/s/{id}/{port}/...` 的 WebSocket 地址必须改为用规范 URL(`location.host` 相对构造,或从 `/admin/cluster` 的 `preview_url_template` 拼);内置 Web 终端按 `location` 构造,自动生效;④ 旧 origin 上的 Cookie(guest 登录态、`sbx_token`)不会带到新 origin,用户需重新登录,并经 Portal / `GET /sandboxes/{id}/preview` 重新打开链接。
>   - **旧 origin 上的浏览器状态(service worker 等)**:升级前预览页与控制面同 origin、无 CSP sandbox,guest 可能已在该 origin 上注册了 service worker(可声明 `Service-Worker-Allowed: /` 控制整个 origin)、写了 storage。新加的响应头**撤销不了已安装的 service worker**——它能在请求到达网关前自行合成响应。最稳妥的做法是给预览换一个**从未提供过旧版预览的全新 origin**(新域名/新端口,即 `PREVIEW_DOMAIN`)。继续使用旧 origin 时网关会:对 `/s/` 的 308 附带 `Clear-Site-Data: "cache", "storage"`(不清 `"cookies"`:它作用于整个可注册域);非完全隔离模式下对带 `Service-Worker: script` 头的请求(包括浏览器对已安装 worker 的更新检查,至少每 24 小时一次)回 404 + `Clear-Site-Data: "storage"`,浏览器据此注销该 worker。注意 `Clear-Site-Data` 和 service worker 只存在于安全上下文(HTTPS 或 localhost):旧入口若一直是明文 HTTP 的 NLB,本就装不了 service worker;若旧入口是 HTTPS(`PROXY_BASE_URL`),上线后应提示受影响用户在浏览器里清除该站点数据(Chrome:站点设置 → 清除数据),在此之前不要把该 origin 用于新的敏感页面。
> - **`PREVIEW_CSP`**（默认空）：额外追加的一条 CSP(多条 CSP 取交集,只会更严)。隔离所需的 CSP 始终单独下发、不能被它去掉:非完全隔离(共享 origin,或未断言 PSL)为 `sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads; frame-ancestors 'none'`(页面为 opaque origin,与其他沙盒隔离,但同源 fetch/XHR、Cookie、localStorage、ES module 脚本不可用);完全隔离为 `frame-ancestors 'none'`。无论哪种模式,guest 响应头都按白名单过滤(`Service-Worker-Allowed` 等一律丢弃),`Set-Cookie` 去掉 `Domain`、`Path` 收窄到本沙盒前缀,并附加 COOP / X-Frame-Options / nosniff。
> - **Cookie 命名空间(共享 origin,及未断言 PSL 的独立域名;迁移注意)**：guest 下发的 Cookie 名会被改写为 `sbx.{id}.{port}.<原名>`,请求方向只转发带本沙盒前缀的 Cookie(去掉前缀后给 guest),其余 Cookie——升级前 guest 设置的旧 Cookie(常见 `Path=/`)、控制面/其他应用的 Cookie、其他沙盒的 Cookie、`sbx_token`——一律不再转发。升级后预览应用里已有的登录态会失效,需重新登录;旧 Cookie 会按各自过期时间自然清掉。共享 origin 下,guest 以为自己挂在根上设置的 `Path=/app` 会映射为 `Path=/s/{id}/{port}/app`;`__Host-` 前缀的 Cookie 要求 `Path=/`,共享 origin 下无法满足,网关直接丢弃(需要它请用完全隔离的 `PREVIEW_DOMAIN`)。
> - **网关凭证头永不转发给 guest**：`Authorization`、`Proxy-Authorization`、`X-Sbx-Token`(控制面 API key / 代理凭证 / 预览凭证)在所有预览模式下(共享或独立 origin、是否启用 `EXPOSE_TOKEN`、HTTP 与 WebSocket 握手)都在控制面 `/s/` 反代与 node-agent `/proxy/` 两跳被剥离,没有放行开关。相应地,guest 响应里的 `WWW-Authenticate` / `Proxy-Authenticate` 质询也在两跳被丢弃(状态码如 401 照常返回),浏览器不会为一个永远到不了 guest 的凭证弹出密码框。**这是有意的行为变更**:依赖自身 HTTP Basic / Bearer(`Authorization` 头)鉴权的 guest 应用无法通过预览使用(包括完全隔离的独立 origin 与启用 `EXPOSE_TOKEN` 的预览),请改用 Cookie(共享 origin 下按沙盒命名空间)或自定义头(如 `X-App-Authorization`)。仅限完全隔离 origin 的按服务显式放行在 [#54](https://github.com/aws-samples/sample-aws-self-hosted-sandbox/issues/54) 中跟踪。
> - **opaque origin 下的 WebSocket**(共享 origin,或未断言 PSL 的独立域名)：所有沙盒页面的 `Origin` 都是 `null`,CSP 也管不住 WebSocket,因此浏览器发起的握手(带 `Origin`)不带任何环境凭证:也不向 guest 转发任何 Cookie 或 `Authorization`(此模式下预览鉴权本身不受支持,见上文,所以这里只涉及公开预览)。依赖 Cookie 鉴权的 WebSocket 应用请使用完全隔离的 `PREVIEW_DOMAIN`。
> - **共享 origin / 未断言 PSL + `EXPOSE_TOKEN`**：CSP sandbox 页面是 opaque origin,浏览器不会在它发起的子资源请求上带默认 SameSite=Lax 的 `sbx_token` Cookie,只有首个 URL 能带上凭证、JS/CSS 会 401。因此这种组合被显式拒绝(见上文),不是半可用状态;请配置完全隔离的预览域名。
> - **需要真实浏览器验收的项**(自动化测试只覆盖 HTTP 层):opaque origin 下子资源/WS 是否带 Lax Cookie;`Clear-Site-Data` 与 404 更新检查是否注销旧 service worker;PSL 生效后兄弟子域名的父域 Cookie 被浏览器拒收;Portal 打开预览/终端的完整流程。
> - **WebSocket** 已支持透传（Vite HMR / SSE / Web Terminal 均可）。
> - **反代响应限制**：`/s/` 与 node-agent `/proxy/` 按块流式转发 HTTP 响应,内存占用恒定。总时限覆盖:连接上游、发送请求、接收响应头与响应体、向客户端写响应头与响应体(每次写只给剩余时限);不含此前读取客户端请求体,也不含 101 之后的 WebSocket 隧道。声明的 `Content-Length` 超限,或收完响应头前已超过总时限,返回 502;传输中超过大小上限或总时限、或上游提前断开,则直接关闭客户端连接。上游给了 `Content-Length` 时客户端会看到长度不足;未给时对 HTTP/1.1 客户端用 chunked 回写,中止时不发结束块,客户端可识别截断(HTTP/1.0 客户端无法识别 chunked:长度未知的响应先在 `PROXY_HTTP10_SPOOL_BYTES` / `NODE_AGENT_PROXY_HTTP10_SPOOL_BYTES`(默认 4 MiB)内有界缓冲,读完再带 `Content-Length` 回写,超限或超时返回 502)。长时间的 SSE / 大文件下载会受影响;另外单次读上游最多等 30 秒,静默超过 30 秒的 SSE / 长轮询也会被中断。WebSocket 升级要求客户端带 `Sec-WebSocket-Key`(否则 400),并先校验上游握手:响应头 ≤ 64 KiB、≤ 30 秒,且必须是符合 RFC 6455 的 101(`Upgrade: websocket`、`Connection: Upgrade`、正确的 `Sec-WebSocket-Accept`),否则返回 502、不进入隧道;隧道期间两侧写超时 30 秒,对端不读即结束隧道。两层各自配置,放宽时需同时调整:
>   - 控制面:`MAX_PROXY_RESPONSE_BYTES`(默认 `1073741824`,即 1 GiB)、`PROXY_RESPONSE_DEADLINE_S`(默认 `900`)。
>   - node-agent:`NODE_AGENT_MAX_PROXY_RESPONSE_BYTES`(默认 1 GiB)、`NODE_AGENT_PROXY_RESPONSE_DEADLINE_S`(默认 `900`)。
> - **交互式终端 / Demo Web**：Portal 详情页"打开终端""启动 Demo Web"按钮,一键在 guest 内起服务(无需重建 rootfs)。
>   - 终端使用端口 `7682`;`ALLOW_ALL_PORTS=0` 时须在 `services` 中声明该端口。
>   - **终端需要完全隔离的预览 origin**:终端页在 opaque origin(共享 origin,或未断言 PSL 的独立域名)下,浏览器 WS 握手的 `Origin` 是 `null`,过不了终端的 Origin 校验,Portal 直接提示原因、不启动。请设 `PREVIEW_DOMAIN` + `PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1`(Continuum #7)。完全隔离后终端可直接使用,`NEXT_PUBLIC_TERMINAL_ALLOW_SHARED_ORIGIN` 不再需要(在 opaque origin 下设了也无法连上)。
>   - 此外,终端还要求预览入口为 HTTPS 或本机回环。本步的 NLB 走明文 HTTP,经它打开终端会被 Portal 拒绝:为入口配置 TLS 后在控制面设 `PROXY_BASE_URL=https://<域名>`(启动时校验,只接受 `https://host[:port]` 或回环 `http`,非法值启动报错;设置后优先于 `NLB_HOSTNAME` 拼链接),或经 localhost port-forward 访问。确需明文(自担风险)在 Portal 环境设 `NEXT_PUBLIC_TERMINAL_ALLOW_PLAINTEXT=1`。
> - **`PROXY_DENY_PORTS`**（逗号分隔,追加拒绝的端口;`7681` 始终被拒绝且不可移除;含非数字或越界(1-65535)项时控制面启动报错）：网关拒绝代理这些端口(返回 403,且不唤醒休眠沙盒),即使 `ALLOW_ALL_PORTS=1` 或已在 `services` 声明。`7681` 是旧版无鉴权终端的端口。
>   - **升级迁移**:租户自己在 `7681` 上提供的服务升级后经 `/s/` 访问会返回 403,需改到其他端口(并更新 `services` 声明)。升级前已建立的 `/s/.../7681/` WebSocket 隧道存活在旧控制面 Pod 里,滚动升级替换 Pod 时随之断开;若需立即清空,升级后执行 `kubectl rollout restart deployment/sandbox-control-plane -n sandbox-system`。旧 guest 内残留的旧终端进程不再可达,下次在 Portal 打开终端时会被结束。
> - **文件上传/下载**：`PUT/GET /sandboxes/{id}/files?path=`(base64 over exec,`MAX_FILE_BYTES` 默认 10MB);Portal 详情页有"文件传输"卡片。
> - **自动休眠 / 唤醒(auto-sleep / auto-wake)**：空闲沙盒自动打快照进 `slept` 状态释放 RAM,请求打到网关 `/s/` 透明 resume 唤醒(对齐 fly.io)。**opt-in,默认关**:仅对创建时声明了 `services[].autostop/autostart`(或 `meta.auto_sleep/auto_wake`)的沙盒生效。控制面 env(可 `kubectl set env` 热更新):
>   - `AUTO_SLEEP_ENABLED`(默认 `1`):总开关(仅作用于 opt-in 沙盒;`0` 整体关闭扫描)。
>   - `AUTO_SLEEP_IDLE_S`(默认 `300`):空闲多久(秒)后自动休眠。**实际入睡 = 该值 + 最多一个扫描周期**。演示可临时设小(如 `30`)。
>   - `AUTO_SLEEP_SCAN_S`(默认 `30`):后台扫描间隔;leader 门控,多副本只有 leader 扫描。
>   - `AUTO_WAKE_TIMEOUT_S`(默认 `30`):网关触发 resume 后等其回 running 的超时。
>   - `ACTIVITY_TOUCH_MIN_S`(默认 `15`):活跃时间写节流下限,防热路径写放大。
>   - **自动休眠(`slept`)与手动挂起(`suspended`)严格区分**:只有 `slept` 会被网关请求唤醒;手动 `POST /suspend` 的 `suspended` 网关不唤醒(维持 409)。Portal 徽章 `slept`=靛蓝、`suspended`=灰。
>   - Portal API Playground 创建表单有"自动休眠 / 唤醒"复选框,勾选即带上 opt-in 字段,便于测试。验证脚本:`scripts/autosleep_e2e.sh`(A0~A5)。
> - 生产进一步建议：自定义域名 + TLS（当前 NLB 自带域名走 HTTP）。

**验证任意端口 + WebSocket 终端 + 文件传输**：
```bash
# 终端:需先启用完全隔离的预览 origin(PREVIEW_DOMAIN + PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1);再经 Portal "打开终端" 打开(每次启动带一次性 secret + Origin 校验;secret 单次有效、120s 未用即失效;终端端口 7682;非回环入口须 HTTPS。旧版无鉴权终端用的 7681 始终被网关拒绝,见 PROXY_DENY_PORTS)。
# 文件:上传后下载校验往返
B64=$(printf 'hello file' | base64)
curl -s -X PUT "$BASE/sandboxes/$SID/files?path=/root/t.txt" -H "Authorization: Bearer $API_KEY" \
  -d "{\"content_b64\":\"$B64\"}"                                    # → {"bytes":10,...}
curl -s "$BASE/sandboxes/$SID/files?path=/root/t.txt" -H "Authorization: Bearer $API_KEY" \
  | python3 -c "import sys,json,base64;print(base64.b64decode(json.load(sys.stdin)['content_b64']))"  # → b'hello file'
```

---

## Step 6.6: JuiceFS workspace（可选，默认关闭；当前不可启用）

guest 内是租户完全可控的 root，租户之间互不信任。旧实现把共享的 JuiceFS 元数据引擎（Redis）URL、S3 桶、文件系统名放进每个 guest 的内核 cmdline，任意租户都能读写、删除所有租户的 workspace 及其元数据（Continuum #2 / CWE-653）。内核 cmdline 还会被串口控制台和宿主 `vmm.log` 回显，所以口令也不能放进去。

**采取的修复（fail-closed 的最小安全方案）**：

- node-agent 不再向 guest 注入任何 JuiceFS 地址、桶、口令或 AWS 凭据；`JUICEFS_REDIS_ADDR` / `JUICEFS_BUCKET` 不再被读取。
- `JUICEFS_ENABLED=true` 时 node-agent 启动自检失败并退出（`_start_fc` 也会拒绝拉起 guest）。启用 JuiceFS 前必须先有「宿主侧按租户挂载」的实现。
- `terraform/stage2-control-plane/juicefs.tf`（`enable_juicefs=true`，默认 false）只创建基础设施：Redis 开启 TLS 和 AUTH（`auth_token_update_strategy = "SET"`，存量无口令的组也会立即拒绝匿名访问），没有任何入站来源（`ingress = []`）。不再创建 `juicefs-config` ConfigMap。口令只通过敏感 output `juicefs_redis_auth_token` 提供给宿主侧工具。
- `scripts/setup-host.sh` 与 `scripts/userdata-juicefs-test.sh` 生成的 guest init 不再挂载 JuiceFS；`scripts/build-overlay-rootfs.sh`（guest 内 overlay + JuiceFS）默认拒绝运行，仅 `SBX_ALLOW_UNSAFE_OVERLAY=1` 时可用于隔离的单租户实验环境。

**限制**：目前 JuiceFS workspace 不可用于多租户。不要放行 sandbox 节点网段或整个 VPC 访问共享 Redis：guest 流量经 NAT 使用节点 IP，安全组区分不了 guest 与宿主。Terraform 显式设置 `ingress = []`，升级时会撤销旧的 VPC 全网段 6379 规则（省略该属性会保留存量规则）。需要宿主侧访问时另建只允许 provisioner 自身安全组的入站规则。

**升级前置条件（此前启用过 JuiceFS 的部署，必须在 node-agent 升级并服务租户前完成）**：旧版本把共享地址和口令放进了 guest 内核 cmdline 和内存，所以：

1. 排空或替换所有旧 VM（包括 pod 替换后会被自恢复重新接管的 VM）。
2. 删除或隔离所有旧的内存模板与快照（`SBX_BASE` 下的模板目录、各沙盒的 `snap/`、S3 归档），不要再 resume 或从模板克隆。
3. 轮换共享 Redis 的 AUTH 口令（或重建 Redis），撤销或轮换旧 S3 桶的访问，并清理节点上的 JuiceFS 缓存目录。
4. 从 node-agent 环境中移除 `JUICEFS_REDIS_ADDR`、`JUICEFS_BUCKET`，并设置 `JUICEFS_LEGACY_CLEANUP_ACK=1`。仍带有这两个变量且没有 ACK 时 node-agent 拒绝启动。

**后续要安全启用，至少需要**：每个租户独立的 Redis 元数据引擎和独立 S3 前缀（Redis ACL 无法按 DB 号隔离）；由控制面在放置沙盒前按已认证租户同步创建卷并记录租户到卷的绑定；卷在宿主上挂载，只把该沙盒的子目录通过 virtio-blk/virtio-fs 交给 guest（口令不进入 guest、cmdline 和日志）；每个沙盒使用独立的 overlay upper/work 目录；有卷的沙盒不进 warm pool 和模板路径，快照需带卷归属元数据并在恢复时校验。

---

## Step 8: 配置 DNS（可选，POC 跳过）

```bash
NLB_HOST=$(kubectl get svc -n ingress-nginx ingress-nginx-controller \
  -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')
echo "NLB: $NLB_HOST"
# 在 Route53 添加：api.sbx.example.com CNAME $NLB_HOST
# POC 跳过 DNS，用 port-forward 即可
```

---

## Step 9: 验证部署（Firecracker）

> 已验证配置：On-Demand system=`2 × m7g.large`，sandbox=`i7i.8xlarge`、
> `node_arch=amd64`、`sandbox_az_index=2`。`us-east-1a/1b` 容量不足后，
> `us-east-1c` 创建成功。完整调度、宿主、guest、生命周期、Bedrock 和故障转移证据见
> [控制面与数据面分离 i7i 真机测试报告](控制面数据面分离-i7i真机测试报告-2026-08-11.md)。

```bash
kubectl rollout status deployment/sandbox-control-plane -n sandbox-system --timeout=300s
kubectl get pods -n sandbox-system -o wide   # 控制面 2/2 + node-agent DaemonSet（每台 sandbox=true 节点一个）

# port-forward 访问控制面
kubectl port-forward -n sandbox-system svc/sandbox-control-plane 18000:80 &
BASE=http://localhost:18000
API_KEY="<Step 6 生成的 API_KEY>"

# 健康 / 能力（driver 应为 firecracker，suspend_resume=true）
curl -s $BASE/ ; echo
curl -s $BASE/capabilities ; echo   # {"driver":"firecracker","suspend_resume":true,...}

# 端到端测试（FC 模式）
bash scripts/e2e_test.sh --driver firecracker --api-url "$BASE" --api-key "$API_KEY"
# 通过标准包含 resume 后再次 exec，并读取 suspend 前写入的 marker；只看到
# state=running 不足以证明 guest/vsock 已恢复。

# 手动验证 vsock exec 在 microVM 内执行（复现实测报告 §八）
SID=$(curl -s -X POST $BASE/sandboxes -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"cpu":1,"mem_mib":512,"tenant_id":"t","idempotency_key":"k1"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
curl -s -X POST $BASE/sandboxes/$SID/exec -H "Authorization: Bearer $API_KEY" \
  -d '{"cmd":"echo sandbox-ok && uname -r && nproc"}' ; echo
# 期望 rc=0, stdout="sandbox-ok\n5.10.223\n1"
#   5.10.223 = guest kernel（≠ 宿主 6.1.x）→ 确在 microVM 内；nproc=1 = guest 配额
# 走的是 vsock 通道的证据：node-agent 上 /var/lib/sbx/<id>/v.sock 存在（PUT /vsock 生效）
```

**验证端口暴露**（若做了 Step 6.5）—— 含"两个沙盒同开一个端口"：

```bash
# 建两个都暴露 80 的沙盒
SA=$(curl -s -X POST $BASE/sandboxes -H "Authorization: Bearer $API_KEY" \
  -d '{"cpu":1,"mem_mib":512,"tenant_id":"a","services":[{"port":80}]}' | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
SB=$(curl -s -X POST $BASE/sandboxes -H "Authorization: Bearer $API_KEY" \
  -d '{"cpu":1,"mem_mib":512,"tenant_id":"b","services":[{"port":80}]}' | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")

# 各自在 guest 里起一个内容不同的 web(注意用绝对路径 /usr/local/bin/python3)
PY=/usr/local/bin/python3
for pair in "$SA:AAA" "$SB:BBB"; do sid=${pair%:*}; msg=${pair#*:}; \
  curl -s -X POST $BASE/sandboxes/$sid/exec -H "Authorization: Bearer $API_KEY" \
    -d "{\"cmd\":\"mkdir -p /web && echo $msg>/web/index.html && cd /web && (setsid $PY -m http.server 80 >/tmp/w.log 2>&1 &); sleep 1; echo ok\"}" >/dev/null; done

# 经反代访问 —— 本地(port-forward)用 localhost:18000;若配了 NLB 用 http://$NLB_HOST
curl -s $BASE/s/$SA/80/    # → AAA
curl -s $BASE/s/$SB/80/    # → BBB   ← 两个都开 80、可能同一 metal，靠 sid 区分不串
curl -s $BASE/s/$SA/3000/  # → 403 port not exposed(仅 services 声明的端口可暴露)
```

**验证自动休眠 / 唤醒**（auto-sleep / auto-wake）—— 一键 e2e(A0~A5,含自动/手动区分):

```bash
# 建议先把 idle 阈值临时调小便于观察(演示用;生产保持 300+)
kubectl set env deployment/sandbox-control-plane -n sandbox-system \
  AUTO_SLEEP_IDLE_S=30 AUTO_SLEEP_SCAN_S=15
kubectl rollout status deployment/sandbox-control-plane -n sandbox-system

# 自动 port-forward + 全流程验证(ALLOW_UNAUTHENTICATED 时可省 --api-key)
bash scripts/autosleep_e2e.sh --idle 30 --api-key "$API_KEY"
# 预期:A2 自动进 slept(≠ suspended)、A3 网关 /s/ 首请求透明唤醒回 running、
#       A4 保活不误睡、A5 手动 suspended 网关不唤醒(409)
```

> 手工快速验证:创建带 opt-in 的沙盒 → 静置 → 观察状态变 `slept`(非 `suspended`)→ `curl $BASE/s/<id>/80/` 透明唤醒。
> ```bash
> SID=$(curl -s -X POST $BASE/sandboxes -H "Authorization: Bearer $API_KEY" \
>   -d '{"image":"web","cpu":2,"mem_mib":2048,"services":[{"port":80,"autostop":true,"autostart":true}],"meta":{"auto_sleep":true,"auto_wake":true}}' \
>   | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
> # 等 idle+扫描周期后:
> curl -s $BASE/sandboxes/$SID | python3 -c "import sys,json;print(json.load(sys.stdin)['state'])"  # → slept
> curl -s $BASE/s/$SID/80/ >/dev/null; curl -s $BASE/sandboxes/$SID | python3 -c "import sys,json;print(json.load(sys.stdin)['state'])"  # → running(被唤醒)
> ```

**验证 P0 高可用编排能力**（reconcile / 心跳 / leader / S3 强一致）：

```bash
# P0-A 节点心跳：node-agent 每 30s 写 nodes 表（起 pod 后等 ~35s）
aws dynamodb scan --table-name claude-sbx-nodes --region us-east-1 \
  --query 'Items[].{node:node_id.S,free_mem:free_mem_mib.N,last_seen:last_seen.S}'
# 期望：每台 node-agent 节点一条，last_seen 随周期刷新
#   ⚠️ 若为空：node-agent 心跳失败。查 node-agent 日志 stderr 有无 [heartbeat] failed；
#      确认 stage2 已给 node-agent IAM 加 dynamodb:PutItem on nodes 表 + env DYNAMODB_NODES_TABLE

# P0-B leader 选举：控制面 2 副本，locks 表只有一个 reconciler 锁、单一 owner
aws dynamodb get-item --table-name claude-sbx-locks --key '{"lock_id":{"S":"reconciler"}}' \
  --region us-east-1 --query 'Item.{owner:owner.S,rvn:rvn.N}'
# 期望：owner 为某副本，rvn 持续自增（每 ~10s +1）= leader 在续租
# 故障转移：kubectl delete pod <leader pod> → 等 ~40s → owner 转移到另一副本

# P0-D S3 强一致：suspend 返回 suspended ⟺ S3 确有快照
curl -s -X POST $BASE/sandboxes/$SID/suspend -H "Authorization: Bearer $API_KEY" | \
  python3 -c "import sys,json;print(json.load(sys.stdin).get('state'))"   # → suspended
aws s3 ls "s3://<snapshot-bucket>/sbx/$SID/" --region us-east-1
# 期望：vm.mem + vm.snapshot（Full 全量快照模式下还会有 rootfs.ext4）都在 → 不变式成立

# P0-E reconcile 漂移：制造 running 但节点无 VM 的漂移记录，等一轮对账（~20-40s）
NODE_IP=$(aws dynamodb scan --table-name claude-sbx-nodes --region us-east-1 --query 'Items[0].ip.S' --output text)
aws dynamodb put-item --table-name claude-sbx-sandboxes --region us-east-1 --item \
  "{\"id\":{\"S\":\"drift-test\"},\"tenant_id\":{\"S\":\"t\"},\"state\":{\"S\":\"running\"},\"driver\":{\"S\":\"firecracker\"},\"node\":{\"S\":\"$NODE_IP\"},\"tap_idx\":{\"N\":\"99\"},\"updated_at\":{\"S\":\"2020-01-01T00:00:00+00:00\"}}"
sleep 40
aws dynamodb get-item --table-name claude-sbx-sandboxes --key '{"id":{"S":"drift-test"}}' \
  --region us-east-1 --query 'Item.{state:state.S,reason:reconcile_reason.S}'
# 期望：state=orphaned, reason=runtime_unknown（reconcile 检出漂移并自动标记）
aws dynamodb delete-item --table-name claude-sbx-sandboxes --key '{"id":{"S":"drift-test"}}' --region us-east-1
```

> 完整 P0 真机测试报告见 **[docs/P0编排加固-真机测试报告-2026-07-07.md](P0编排加固-真机测试报告-2026-07-07.md)**。

**验证 P1/P2 可观测性**（若执行了 Step 6.2）：

```bash
kubectl get pods -n monitoring
kubectl get prometheus sandbox-monitoring-prometheus -n monitoring -o json | \
  jq '{availableReplicas:.status.availableReplicas,podAnnotations:.spec.podMetadata.annotations}'
kubectl get prometheusrules -n monitoring

# 期望：所有 monitoring Pod Ready；Prometheus availableReplicas=1；
# 启用 AMP 时 podAnnotations 含 sandbox.platform/amp-remote-write-role。
```

完整验收还应覆盖：29/29 targets（数量随集群规模变化）、remote-write failed=0、
AMP 查询到 2 个控制面和每个 node-agent、AMG datasource health=`OK`、Dashboard
存在。启用 P2 时还需验证 correlation ID 跨两组件、X-Ray 父子链路和临时 AMG
service account 残留为 0，最后 `terraform plan -detailed-exitcode` 返回 0。详见
[P2 可观测性真机测试报告](P2可观测性-真机测试报告-2026-08-12.md)。

> **排障：**
> - **create/exec 全 503 `control plane not configured`** → 没配 API_KEYS。测试环境快速放行：`kubectl set env deployment/sandbox-control-plane -n sandbox-system ALLOW_UNAUTHENTICATED=1`（生产严禁）。
> - **create 卡住无响应（~90-120s）** → `_pick_node` 探到不可达节点的 `/health` 阻塞。P0 后正常情况节点来自心跳表（死节点按 last_seen 自动剔除），但若心跳表为空回退到 `FC_NODES` 且里面有抖动节点会阻塞。先查心跳表 `aws dynamodb scan --table-name claude-sbx-nodes`；若心跳未起，临时改 `kubectl set env deployment/sandbox-control-plane -n sandbox-system FC_NODES=<稳定IP>`。
> - **nodes 表为空 / 节点发现不到** → node-agent 心跳失败。查 `kubectl logs -n sandbox-system <node-agent-pod>` 有无 `[heartbeat] failed`；确认 node-agent IAM 有 `dynamodb:PutItem` on nodes 表、env 有 `DYNAMODB_NODES_TABLE`。
> - **create 报 `ResourceNotFoundException`** → 漏了 Step 1（DynamoDB 表）。
> - **控制面 Pending / 节点 NotReady 抖动** → cordon 抖动节点，把控制面固定到稳定节点：`kubectl cordon <抖动节点>; kubectl delete pod -n sandbox-system -l app=sandbox-control-plane`。
> - **节点上 FC 资产核查**（SSM 用 `AWS-RunShellScript`，或经 node-agent 容器）：
>   ```bash
>   NA=$(kubectl get pod -n sandbox-system -l app=node-agent -o name | head -1)
>   kubectl exec -n sandbox-system $NA -- ls -l /usr/local/bin/firecracker /opt/sbx/vmlinux /opt/sbx/rootfs.ext4 /dev/kvm
>   ```
> - **LiteLLM**（若部署）：OOMKilled → 调大 limits；单节点 Pending → `--replicas=1`。

---

## Step 10: 使用 API

```bash
# port-forward 本地访问
kubectl port-forward -n sandbox-system svc/sandbox-control-plane 18000:80 &
BASE_URL="http://localhost:18000"
API_KEY="<Step 6 生成的 API_KEY>"

# 创建沙盒
curl -s $BASE_URL/sandboxes \
  -X POST -H "Content-Type: application/json" \
  -H "Authorization: Bearer ${API_KEY}" \
  -d '{"cpu":2,"mem_mib":4096,"tenant_id":"user-1","services":[{"port":8080}]}'

# 等待就绪（timeout: 整数秒 0~600，默认 30；非法值返回 400）
curl -H "Authorization: Bearer ${API_KEY}" \
  "$BASE_URL/sandboxes/{id}/wait?state=running"

# 执行命令
curl -s $BASE_URL/sandboxes/{id}/exec \
  -X POST -H "Authorization: Bearer ${API_KEY}" \
  -d '{"cmd":"claude --version"}'

# 挂起（快照到 S3 + 释放内存）
curl -s -X POST -H "Authorization: Bearer ${API_KEY}" \
  $BASE_URL/sandboxes/{id}/suspend

# 恢复（~1.2s）
curl -s -X POST -H "Authorization: Bearer ${API_KEY}" \
  $BASE_URL/sandboxes/{id}/resume

# 销毁
curl -s -X DELETE -H "Authorization: Bearer ${API_KEY}" \
  $BASE_URL/sandboxes/{id}
```

---

## 清理（避免费用）

> ⏱ 顺序：stage2 → phase3（删除 EKS 与沙盒节点，停止主要计算费用）→ stage1。

```bash
ACCT=$(aws sts get-caller-identity --query Account --output text)
S3_BUCKET="my-sandbox-snapshots-${ACCT}"

# 0. 若做过 Step 6.5（端口暴露）：先删 sandbox-proxy Ingress + ingress-nginx（NLB），
#    否则残留 NLB 占 ENI 会让后面 VPC destroy 卡住。
kubectl delete ingress sandbox-proxy -n sandbox-system --ignore-not-found
helm uninstall ingress-nginx -n ingress-nginx 2>/dev/null || true
#    （下面 stage2 destroy 传 create_ingress_nginx=false，terraform 里本就无此 NLB 记录，故手动删）

# 1. 删 stage2（var 必须与 apply 时一致，含 fc_nodes 和所有可观测性开关）。
#    最稳妥做法是 destroy 复用 apply 时的同一份 tfvars。
cd terraform/stage2-control-plane && terraform destroy -auto-approve \
  -var="node_arch=${NODE_ARCH}" \
  -var="fc_nodes=placeholder" \
  -var="sandbox_image=public.ecr.aws/amazonlinux/amazonlinux:2023" \
  -var="control_plane_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/sandbox-control-plane:latest" \
  -var="node_agent_image=${ACCT}.dkr.ecr.us-east-1.amazonaws.com/node-agent:latest" \
  -var="snapshot_s3_bucket=${S3_BUCKET}" \
  -var="enable_fargate=false" \
  -var="create_ingress_nginx=false" \
  -var="api_keys=placeholder" \
  -var="litellm_master_key=placeholder"

# 若启用了模式 A/B/C，上面的 destroy 还必须带同一组：
#   -var="enable_observability_stack=true"
#   -var="enable_amp_remote_write=true"
#   -var="enable_p2_observability=true"
#   -var="grafana_admin_password=<至少16字符的占位值>"
#   -var="enable_amp_remote_write=true"
#   -var="managed_grafana_workspace_id=<原 workspace id>"
#   -var="managed_grafana_vpc_id=<原 vpc id>"
#   -var='managed_grafana_subnet_ids=["<原subnet-a>","<原subnet-b>"]'
#   -var="managed_grafana_security_group_id=<原 AMG SG>"
# 这会删除 Terraform 创建的 AMP、查询 IAM policy 和 Interface Endpoint；
# 不会删除外部已有的 AMG workspace。销毁前先导出需保留的 Dashboard。

# ⚠️ 若卡在删 sandbox-system namespace（node-agent pod 在 NotReady 节点上无法优雅终止）：
#   kubectl delete pods -n sandbox-system --all --force --grace-period=0
# 强删后 destroy 会在 1-2 分钟内继续完成。

# 2. 删孤儿 pod ENI（节点终止后不自动清理，会让 VPC destroy 卡 7+ 分钟）
VPC_ID=$(aws ec2 describe-vpcs --region us-east-1 \
  --filters "Name=tag:Name,Values=claude-sbx-vpc" --query 'Vpcs[0].VpcId' --output text)
if [ "$VPC_ID" != "None" ] && [ -n "$VPC_ID" ]; then
  for eni in $(aws ec2 describe-network-interfaces --region us-east-1 \
      --filters "Name=vpc-id,Values=$VPC_ID" "Name=status,Values=available" \
      --query 'NetworkInterfaces[].NetworkInterfaceId' --output text); do
    aws ec2 delete-network-interface --region us-east-1 --network-interface-id "$eni" 2>/dev/null || true
  done
fi

# 4. 删 EKS 集群 + 沙盒节点（var 要与 apply 时一致）
MY_IP=$(curl -s https://checkip.amazonaws.com)
ACCT=$(aws sts get-caller-identity --query Account --output text)
cd ../phase3 && terraform destroy -auto-approve \
  -var="node_arch=${NODE_ARCH}" \
  -var="kubernetes_version=${KUBERNETES_VERSION}" \
  -var="sandbox_instance_type=${SANDBOX_INSTANCE_TYPE}" \
  -var="sandbox_az_index=${SANDBOX_AZ_INDEX}" \
  -var="system_instance_type=${SYSTEM_INSTANCE_TYPE}" \
  -var="system_node_count=${SYSTEM_NODE_COUNT}" \
  -var="rootfs_s3_uri=s3://my-sandbox-snapshots-${ACCT}/${ROOTFS_KEY}" \
  -var="endpoint_public_access_cidrs=[\"${MY_IP}/32\"]"
# 私有部署（Step 2-P）：把最后一行换成与 apply 相同的
#   -var="endpoint_public_access=false" -var="nodes_in_private_subnets=true" \
#   -var="enable_nat_gateway=true" -var="create_ssm_jump_host=true" [-var="enable_vpc_endpoints=true" ...]
# VPC 删除卡住 >5min → 删 eks-cluster-sg：
#   SG=$(aws ec2 describe-security-groups --region us-east-1 \
#     --filters "Name=group-name,Values=eks-cluster-sg-claude-sbx-*" \
#     --query 'SecurityGroups[0].GroupId' --output text)
#   [ "$SG" != "None" ] && aws ec2 delete-security-group --region us-east-1 --group-id "$SG"
#
# 若私有子网仍被 GuardDutyManaged endpoint 占用：
#   aws ec2 describe-vpc-endpoints --region "$AWS_REGION" \
#     --filters "Name=vpc-id,Values=${VPC_ID}" \
#     --query 'VpcEndpoints[?Tags[?Key==`GuardDutyManaged`]].VpcEndpointId' --output text
# 确认 endpoint 属于本次待删除 VPC 后，删除它并重新执行 phase3 destroy：
#   aws ec2 delete-vpc-endpoints --region "$AWS_REGION" --vpc-endpoint-ids <vpce-id>

# 5. 显式删除 delete_on_termination=false 遗留的 sandbox 状态 EBS。
#    只删已 available、且带本集群和 sandbox 节点组标签的卷。
for vol in $(aws ec2 describe-volumes --region "$AWS_REGION" \
    --filters "Name=status,Values=available" \
      "Name=tag:eks:cluster-name,Values=claude-sbx" \
      "Name=tag:Name,Values=sandbox_*" \
    --query 'Volumes[].VolumeId' --output text); do
  aws ec2 delete-volume --region "$AWS_REGION" --volume-id "$vol"
done

# 6. 删 DynamoDB（建议彻底删，不要保留）
#    stage1 共 5 张表：sandboxes / events / tap-idx / nodes / locks
#    ⚠️ 彻底删而非保留 —— 保留会遗留上一轮脏数据：旧沙盒记录(下次重建后节点 IP 全变、
#       reconcile 起来会把它们全标 orphaned)、旧 node 心跳、locks 锁、tap_idx counter
#       接着上次的值继续涨。重建仅需 ~10s（PAY_PER_REQUEST 空表零费用），无保留的理由。
cd ../stage1-dynamodb && terraform destroy -auto-approve

# 7. 清理残留（不清理会阻塞下次重建）
aws logs delete-log-group --log-group-name /aws/eks/claude-sbx/cluster --region us-east-1 2>/dev/null || true
aws ecr delete-repository --repository-name claude-sbx --force --region us-east-1 2>/dev/null || true
aws ecr delete-repository --repository-name sandbox-control-plane --force --region us-east-1 2>/dev/null || true
aws ecr delete-repository --repository-name node-agent --force --region us-east-1 2>/dev/null || true
# 只删除本轮上传的架构 rootfs；不要无条件清空可能含历史快照的共享 bucket。
aws s3 rm "s3://${S3_BUCKET}/${ROOTFS_KEY}" --region us-east-1 2>/dev/null || true
# aws s3 rb s3://${S3_BUCKET} --force --region us-east-1 2>/dev/null || true
```

---
