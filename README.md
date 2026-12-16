# 甲骨文新加坡免费机自动抢机（oci-a1-hunter）

在 Kenny 的甲骨文（OCI）新加坡主区域 `ap-singapore-1`（Pay As You Go 账号）
自动蹲守 Always Free 容量，抢两台免费机，各 1 台：

| 机器 | 规格 | 实例名 | 系统 |
| --- | --- | --- | --- |
| A1（ARM） | `VM.Standard.A1.Flex`：先试 2 OCPU/12 GB，无容量同轮降级试 1 OCPU/6 GB | `kenny-a1-sg` | Canonical Ubuntu 24.04 aarch64（自动选最新） |
| AMD（x86） | `VM.Standard.E2.1.Micro`：1/8 OCPU/1 GB | `kenny-amd-sg` | Canonical Ubuntu 24.04 x86（自动选最新） |

两台启动盘各 50 GB（合计 100 GB，在 200 GB Always Free 块存储额度内），
都分配公网 IP。实例名称和规格匹配且状态为 `RUNNING` 时才发就绪通知，
另一台继续抢。两台都就绪且 Issue 处理成功后才尝试停用工作流。降级抢到的 1 OCPU/6 GB A1，
后续在容量允许时扩容到 2 OCPU/12 GB（扩容需停机，重启同样需要容量）。

> 最新进度请同时查看 [Actions](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml) 和 [Issues](https://github.com/fanshu-520/oci-a1-hunter/issues)。
> 容量报告显示 AVAILABLE 仍可能创建失败，OCI 接受请求后也需等待实例运行。
>
> 本仓库的规矩（上限、密钥、改动流程、清理清单）见 [AGENTS.md](AGENTS.md)，
> 改代码或运维前先读它。

## 怎么运行

GitHub 的定时触发对本仓库大量延迟/丢弃（实测每小时定时也曾数小时不投递），
所以实际运行方式是**自触发长循环**：

- 正式轮运行约 50 分钟，通常每 2 分钟检查一次。A1 优先试 2 核 12 GB，
  仅在明确无容量时降级试 1 核 6 GB。AMD 独立尝试。遇到限流时暂停并退避。
- 正式轮以 `no_capacity`、`rate_limited`、`pending` 或 `retry` 结束时自动派发下一轮。
- 每小时定时（cron `3 * * * *`）只作备份，链条断了时兜底重启。
- 手动运行默认 `dry_run=true`，单独运行，不创建实例、不写 Issue、不续派。
  检查不完整或有请求待核实时会返回 `dry_run_incomplete`，请看摘要。
- 仓库为 **Public**，GitHub Actions 分钟免费，长循环不产生分钟费用；
  Secrets 不随公开仓库公开，成功通知不写公网 IP。
- Muse 侧每小时检查一次 Issues 和正式轮运行状态，每天 18:00（UTC+8）向 Kenny 汇报进度。

## 安全设计

- 工作流只有 `schedule` + `workflow_dispatch` + 自触发，
  没有 `pull_request` / `pull_request_target`，外部代码无法带着 Secrets 运行。
- 唯一 Action 是官方 `actions/checkout`，锁定完整 commit SHA，
  `persist-credentials: false`；权限最小化：
  `contents: read`、`issues: write`、`actions: write`。
- `hunt.py` 只用 Python 标准库 + 系统 `openssl` 做 OCI RSA-SHA256 签名，
  不安装第三方包；私钥运行时写入临时文件（0600），结束覆写删除，
  日志不打印私钥、Authorization 头和公网 IP。
- OCI 侧使用专用 IAM 用户 `a1-hunter-bot`（组 `a1-hunters`），
  权限只限专用 compartment `a1-hunter` 内的实例/卷/网络等最小集合，
  无管理员权限、无控制台密码。API 私钥由 Kenny 本人填入 GitHub Secret，
  不经过聊天或文件。
- 创建前复查同名或同规格实例。根 compartment 已有 A1 或无法核实时暂停创建 A1。
  存储用量无法核实或预计超过 200 GB 时暂停所有创建。

残余风险：GitHub Secrets 不是零风险。任何能改本仓库工作流的人，
理论上都能让工作流把密钥带出去；同时也在信任 GitHub 本身和账号安全。
所以专用用户 + 最小权限 + 抢齐后立即删密钥，这三件事不要省。

## 费用与保护

- OCI：规格与启动盘都在 Always Free 额度内时不收费。当前 A1 免费额度为
  每月 1,500 OCPU 小时 + 9,000 GB 小时（约合持续运行 2 OCPU/12 GB），
  旧教程的 4 OCPU/24 GB 已超额，PAYG 账号超额部分真实收费，禁止照抄。
  AMD 免费额度最多 2 台 E2.1.Micro，本项目只抢 1 台。
- 已加两层保护（2026-12-13 配置）：配额策略 `a1-hunter-quota`
  把 compartment `a1-hunter` 的 A1 锁在 2 核/12 GB、块存储锁在 200 GB；
  预算 `a1-hunter-budget` 每月 1 单位、实际/预测支出 1% 阈值邮件告警
  （预算只是软提醒，不阻止消费）。
- GitHub Actions：公开仓库分钟免费。改回私有仓库的话长循环会远超免费额度。

## 已配置的 OCI 资源（2026-12-13）

- Compartment `a1-hunter`；VCN `a1-vcn`（10.0.0.0/16）+ 公网子网
  （10.0.0.0/24）+ Internet 网关 + 默认路由。账号原有 VCN 未动。
- IAM 组 `a1-hunters`、专用用户 `a1-hunter-bot`、策略 `a1-hunter-policy`：

```text
Allow group a1-hunters to manage instance-family in compartment a1-hunter
Allow group a1-hunters to use volume-family in compartment a1-hunter
Allow group a1-hunters to use virtual-network-family in compartment a1-hunter
Allow group a1-hunters to read app-catalog-listing in tenancy
Allow group a1-hunters to manage compute-capacity-reports in tenancy
Allow group a1-hunters to inspect compartments in tenancy
Allow group a1-hunters to inspect instance-family in tenancy
```

- 配额策略 `a1-hunter-quota`（根 compartment）：

```text
set compute-core quota standard-a1-core-count to 2 in compartment a1-hunter
set compute-core quota standard-a1-core-regional-count to 2 in compartment a1-hunter
set compute-memory quota standard-a1-memory-count to 12 in compartment a1-hunter
set compute-memory quota standard-a1-memory-regional-count to 12 in compartment a1-hunter
set block-storage quota total-storage-gb to 200 in compartment a1-hunter
```

- 建议首次登录前将 SSH 入站来源收紧到 Kenny 的公网 IP `/32`，脚本不会修改安全列表。

## GitHub Secrets 与变量

| Secret | 必填 | 内容 |
| --- | --- | --- |
| `OCI_TENANCY_OCID` | 是 | Tenancy OCID |
| `OCI_USER_OCID` | 是 | 专用用户 `a1-hunter-bot` 的 OCID |
| `OCI_FINGERPRINT` | 是 | API 密钥指纹 |
| `OCI_API_KEY` | 是 | API 私钥全文（Kenny 本人填入；工作流映射为脚本的 `OCI_PRIVATE_KEY_PEM`） |
| `OCI_COMPARTMENT_OCID` | 是 | `a1-hunter` compartment 的 OCID |
| `OCI_SSH_PUBLIC_KEY` | 是 | SSH 公钥（一行，Ed25519；私钥在 Kenny 手机上） |
| `OCI_SUBNET_OCID` | 否 | 多个公网子网时指定；当前自动选用唯一公网子网 |
| `OCI_IMAGE_OCID` / `OCI_AMD_IMAGE_OCID` | 否 | 指定 A1 / AMD 镜像；当前自动选最新 Ubuntu 24.04 |
| `OCI_AVAILABILITY_DOMAIN` | 否 | 当前自动查询（新加坡只有一个可用域） |

脚本统计目标 compartment 和可用域内的启动卷、块卷，并预留计划新增容量。
其他区间的用量不会自动统计。若有共用额度的卷，请按实际用量设置仓库变量
`HUNT_RESERVED_STORAGE_GBS`（整数 0–200，单位 GB，默认 0），用量变化时同步更新。

## 日常运维

- **待核实 Issue**：创建已受理、响应不明确或实例仍在变更时，机器人会开提醒，
  暂停该机型的重复创建。实例就绪并通知成功后自动关闭。只有在 OCI 控制台确认请求
  已失败且没有在途实例时，才手动关闭提醒以恢复尝试。
- 请启用仓库 Issues 并保留工作流的 `issues: write` 权限。无法读取提醒时暂停创建；
  若轮末仍无法保存提醒（`hold_failed`），本轮停止自派发。每小时定时仍可能运行，
  请立即核对 OCI 实例及 Issues 权限。
- 改代码时先跑本地测试，推送后手动跑 dry run 验证，再派发 `dry_run=false`。
  正式轮串行排队，不会取消正在运行的旧轮。请在 Actions 确认新版本已实际开始运行。
- 若目标未齐、超过约 70 分钟没有正式轮，先查运行摘要和待核实 Issue，
  排除异常后手动派发 `dry_run=false`。

## 抢齐之后立刻做

1. OCI 控制台确认两台实例 Running，记下公网 IP，
   `ssh ubuntu@<公网IP>` 登录验证。
2. A1 若是 1 OCPU/6 GB：扩容到 2/12 前确认容量情况
   （停机改规格、重启需容量，没容量会停着等），挑时机操作。
3. 建议确认 SSH 入站来源已收紧到 Kenny 公网 IP `/32`。
4. 删除 GitHub Secret `OCI_API_KEY`；删除 OCI 专用用户
   `a1-hunter-bot` 的 API 密钥。
5. 检查 Always Free 用量与账单，确认无超额。
6. 停用 Muse 侧每小时检查与每日汇报；仓库改回 Private 或归档由 Kenny 决定。

注意：Always Free 闲置实例可能被甲骨文回收，重要数据另行备份；
不要用假负载骗闲置检测。若到 2027-01-13 仍未抢齐，
报告并建议轮换 API 密钥或重新评估。

## 常见情况

| 现象 | 含义 | 处理 |
| --- | --- | --- |
| 容量报告 `OUT_OF_HOST_CAPACITY` | 还没放量 | 正常，继续等 |
| 报告 AVAILABLE 但创建 Out of host capacity | 容量被抢先或报告不准 | 正常，下次继续，不要报喜 |
| AMD 无容量 | 新加坡连小机器也紧 | 正常，三规格一起继续蹲 |
| `NotAuthorizedOrNotFound` | 权限或资源归属问题 | 检查策略语句、compartment、子网归属 |
| `LimitExceeded` | 服务限额不足 | 控制台 Limits 查 A1/AMD 限额 |
| 鉴权失败 / 401 | 密钥不匹配 | 检查 user OCID、fingerprint、私钥是否同一把 |
| 运行摘要出现非容量错误 | 创建被拒（权限/限额等） | 链条会继续重试；持续出现需排查 |

## 本地测试

```bash
python3 -m unittest discover -b
```

工作流在加载 OCI 凭据前也会运行这套离线测试，覆盖签名验签、容量与存储检查、
防重复、降级、通知恢复和停用逻辑，不需要真实甲骨文账号。

## 时间线

- 2026-12-13：建专用 compartment/VCN/IAM/配额/预算，脚本上线，
  dry run 通过；首次真实创建 Out of host capacity。
- 2026-12-14：发现 GitHub 定时触发大量丢弃；仓库改 Public + 长循环，
  晚间再改为工作流自触发链条，每小时定时作备份；Kenny 授权 full access。
- 2026-12-15：自触发链实测连续接续无断档。
- 2026-12-16：加抢 1 台 AMD；A1 增加 1核6G 降级档；
  每天 18:00 进度汇报；加入 AGENTS.md 立规矩。
