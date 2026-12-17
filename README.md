# OCI 新加坡实例自动化（oci-a1-hunter）

**每次先检查 AMD Micro。AMD 暂无容量时，同一次检查也可以给原 A1 扩容。**
两个任务在同一工作流中串行执行。处理完 AMD 后，等 5 秒再向 OCI 发送 A1 专用请求。
先完成的任务单独通知，另一项继续运行。脚本不会新建第二台 A1。

| 优先级 | 实例 | 目标 | 进入条件 |
| --- | --- | --- | --- |
| 1 | `kenny-amd-sg` | `VM.Standard.E2.1.Micro`，1/8 OCPU / 1 GB | 没有同名或同规格实例，没有未决创建，费用检查通过 |
| 2 | `kenny-a1-sg` | `VM.Standard.A1.Flex`，从 1 OCPU / 6 GB 升至 4 OCPU / 24 GB | AMD 明确无容量或已就绪并通知，且无未决创建。须匹配[原 A1 就绪通知 #2](https://github.com/fanshu-520/oci-a1-hunter/issues/2) |

[工作流](.github/workflows/hunt.yml) 保持 `HUNT_A1=false`、`HUNT_AMD=true`。A1 的新建开关与扩容开关独立。
本仓库已启用 `apply`。只有 `main` 正式轮可在检查通过后提交原地更新。
OCI 会重启运行中的实例。请先确认备份、可接受的停机时间、租户用量与计费规则。
详见[扩容与异常恢复](docs/resize.md)。

目标区域为 `ap-singapore-1`。两台机器使用 Canonical Ubuntu 24.04、50 GB 启动卷和公网 IP。
原地扩容保留实例 ID，不新增卷。

## 查看进度

在 [Actions](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml)
找到 `正式抢机 · main`，确认 `Check capacity and hunt enabled targets` 步骤正在执行。
再看[机器人 Issue](https://github.com/fanshu-520/oci-a1-hunter/issues?q=is%3Aissue+author%3Agithub-actions%5Bbot%5D)。
“等待下一次尝试”表示上次请求被明确拒绝，“待核实”表示禁止重复下单。
AMD 就绪通知和 A1 扩容成功通知分别确认对应实例的 `RUNNING` 状态。公网 IP 请到 OCI 控制台查看。

## 运行方式

1. 打开 [Run workflow](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml)，选择 `main` 或已审查的可信分支。
   默认勾选 `dry_run`，只检查一次。它单独排队，不创建或修改实例，不写 Issue，不停用工作流，不派发正式轮。
2. 确认摘要为 `dry_run_ok`。如果已有正式轮运行，日常检查到此即可。
   需要启动正式抢机时，选择 `main` 并取消勾选 `dry_run`。正式轮可提交真实的 AMD 创建请求，扩容行为由模式决定。其他分支只能运行 dry run。
3. 正式轮串行执行，每轮约 50 分钟，通常每 2 分钟检查一次。需要重试时由工作流续派到 `main`。
   每小时第 3 分钟的定时触发作为备份，GitHub 可能推迟或跳过定时任务。

## 两个任务如何衔接

脚本每次先核对专用区间的实例清单和机器人记录。同名或同规格的实例尚未终止时不重复创建。
若已有 AMD 就绪通知但清单找不到原机，脚本暂停补建，需人工核实。
需要创建 AMD 时，先检查子网、存储、x86 镜像和容量。

| AMD 结果 | 本次如何处理 A1 |
| --- | --- |
| 容量预检明确无容量 | 等待 5 秒后检查 A1，允许尝试扩容 |
| 创建明确返回无容量 | 成功解除 AMD 待核实标记后，才允许尝试扩容 |
| 唯一的目标 AMD 已确认 `RUNNING` | 就绪通知成功并处理完创建记录后，允许尝试扩容 |
| 创建已受理、结果不明、实例冲突、通知未确认或其他错误 | 暂缓新扩容，保留已有记录 |
| OCI 限流 | 按退避时间等待，跳过后续尝试 |

预检返回 `OUT_OF_HOST_CAPACITY` 或 `AVAILABLE` 且数量为 0 时视为无容量。
新加坡有时会省略 `availableCount` 或返回 `null`，此时 `AVAILABLE` 允许尝试。
AMD 正式创建可以在预检 403 时直接尝试，A1 扩容必须通过容量预检。
预检通过只表示允许尝试。AMD 的名称、规格和 ID 核实无误且为 `RUNNING` 才发出就绪通知。

- **提交前**，核对当前 `main` 提交、工作流启用状态和最新实例清单。创建与扩容各有独立的
  待核实记录。只有确认机器人已保存对应记录后才发起请求。若 AMD 状态在等待期间发生变化，
  放弃本次扩容。
- **扩容时**，核对原 A1 的 ID、可用域、运行状态和规格。只有 `apply` 可向原 ID 提交带 ETag 的
  4/24 条件更新。每个约 50 分钟的正式轮最多提交一次。脚本不单独发送停机、启动或重建请求。
- **A1 先完成时**，单独通知扩容成功并关闭对应记录，保留 AMD 自动续派。后续核对已有通知，
  不重复扩容。A1 待核实、冷却或扩容失败时，AMD 仍按自己的检查结果继续运行。
- **停用前**，确认两台实例 ID 不同，AMD 与原 A1 均按目标规格运行，通知成功且未决记录已处理。
  在 `off` 模式下，沿用关闭扩容时的双机就绪收尾规则。

## 如何读运行摘要

每轮可能有多条检查记录。先看最后一条的总体状态，再看 AMD 与 A1 的分项结果。
AMD 明确无容量时，即使 A1 分项为 `resized`、`resize_plan` 或 `resize_review`，
总体状态仍为 `no_capacity`，工作流会继续抢 AMD。此时应保留密钥。
GitHub 页面上的 `pending` 表示工作流在排队，以下表格里的 `pending` 是脚本对实例的判断。

| 总体状态 | 含义与处理 |
| --- | --- |
| `dry_run_ok` | 本次检查通过，实际容量还需看每个规格的预检和创建结果。 |
| `dry_run_incomplete` | 检查出错、实例冲突或仍待核实。先处理摘要中的具体原因。 |
| `no_capacity` | 仍有目标暂无容量或处于扩容冷却期，自动复查。 |
| `rate_limited` | OCI 返回 429，暂停本次尝试并退避。 |
| `pending` | 创建或扩容已受理、响应不明或实例正在变更。保留机器人提醒，等待复查。 |
| `retry` | 可能涉及权限、配额、实例冲突、通知或停用失败。脚本继续复查，持续出现时排查具体原因。 |
| `hold_failed` | 轮末仍无法保存待核实提醒，停止自派发。每小时定时仍可能运行，立即核对 OCI 和 Issues 权限。 |
| `resize_plan` | AMD 已就绪，A1 扩容仅检查。保留每小时定时复查。 |
| `resize_review` | 身份、工作请求、实例状态或配置需要核实。停止自派发，保留每小时复查。 |
| `resized` | 已复查原 A1 为 4/24 且运行中，AMD 已就绪，通知已处理，工作流已停用。 |
| `amd_ready` | AMD 已就绪并通知，A1 尚无法核实。停止自派发，保留定时复查和密钥。请核对 A1 与原通知。 |
| `already_exists` | 两台目标均已确认 `RUNNING`，通知已处理，工作流已成功停用。按下方清单收尾。 |

正式轮以 `no_capacity`、`rate_limited`、`pending` 或 `retry` 结束时自动续派。
总体状态为 `amd_ready`、`resize_plan` 或 `resize_review` 时等待定时复查。

## 安全设计

- 工作流只接受定时和手动派发事件，自触发也使用 `workflow_dispatch`。唯一的 Action
  是锁定完整提交 SHA 的官方 `actions/checkout`，关闭凭据持久化。权限为
  `contents: read`、`issues: write` 和 `actions: write`。[工作流配置](.github/workflows/hunt.yml)
- 脚本使用 Python 标准库和系统 OpenSSL 签名。API 私钥由 Kenny 本人写入 GitHub Secret。
  运行时临时文件权限为 `0600`，退出时尽力覆写并删除。公开输出中禁止出现私钥、授权头和实例公网 IP。
- 只有受信任的代码才可使用 Secrets。修改工作流或运行前先阅读 [AGENTS.md](AGENTS.md)。
  保留专用 IAM 用户、最小权限、配额与预算保护，完成后按清单撤销密钥。

## 费用与保护

- Oracle 的 PAYG 价格接口列出 A1 每月前 [3,000 OCPU 小时](https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?partNumber=B93297&currencyCode=USD)
  和 [18,000 GB 小时](https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?partNumber=B93298&currencyCode=USD)
  单价为零。[Always Free 文档](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
  另列 1,500 / 9,000。请以本租户合同和实际账单为准。单台 4/24 运行 31 天会用掉 2,976 / 17,856，
  同租户其他 A1 用量也要计算。AMD 仅允许一台 Micro。
- 根据 2026-12-17 的运维记录，`a1-hunter-quota` 给原地变更预留了新旧规格叠加的
  5 OCPU / 30 GB，块存储上限 200 GB。这不是可长期使用的免费额度。脚本不会修改配额。
  `a1-hunter-budget` 每月 1 单位，实际或预测支出达 1% 时邮件提醒，无法阻止超支。
- 创建前检查目标区间内的同名或同规格实例。脚本无法覆盖其他区间，
  仍需在控制台核对租户内的实例和当月已用额度。
- 启动卷和普通块卷共用 200 GB。脚本合计目标区间与可用域中尚未终止的卷、区间外预留量
  和计划新增量。A1 在本区间的 50 GB 启动卷已计入现有用量，无需再填入区间外预留量。
  读取失败、分页不完整或预计超过 200 GB 时暂停创建。
- 当前公开仓库使用 GitHub 托管的标准 runner。改为私有仓库前，先评估长循环的分钟数和费用。
  [GitHub Actions 使用条款](https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features#actions)

## OCI 资源配置记录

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

- 配额策略 `a1-hunter-quota`（根 compartment，按 2026-12-17 的项目记录，实际状态请在控制台核对）

```text
set compute-core quota standard-a1-core-count to 5 in compartment a1-hunter
set compute-core quota standard-a1-core-regional-count to 5 in compartment a1-hunter
set compute-memory quota standard-a1-memory-count to 30 in compartment a1-hunter
set compute-memory quota standard-a1-memory-regional-count to 30 in compartment a1-hunter
set block-storage quota total-storage-gb to 200 in compartment a1-hunter
```

- 首次登录前将 SSH 入站来源收紧到 Kenny 的公网 IP `/32`。脚本不会修改安全列表。

## GitHub Secrets 与变量

| Secret | 必填 | 内容 |
| --- | --- | --- |
| `OCI_TENANCY_OCID` | 是 | Tenancy OCID |
| `OCI_USER_OCID` | 是 | 专用用户 `a1-hunter-bot` 的 OCID |
| `OCI_FINGERPRINT` | 是 | API 密钥指纹 |
| `OCI_API_KEY` | 是 | API 私钥全文（Kenny 本人填入；工作流映射为脚本的 `OCI_PRIVATE_KEY_PEM`） |
| `OCI_COMPARTMENT_OCID` | 是 | 专用区间 `a1-hunter` 的 OCID，缺失或使用租户根 OCID 时拒绝运行 |
| `OCI_SSH_PUBLIC_KEY` | 是 | SSH 公钥（一行，Ed25519；私钥在 Kenny 手机上） |
| `OCI_SUBNET_OCID` | 否 | 多个公网子网时指定；当前自动选用唯一公网子网 |
| `OCI_IMAGE_OCID` / `OCI_AMD_IMAGE_OCID` | 否 | 分别指定 A1 / AMD 镜像。暂停期间忽略 A1 设置。校验系统版本、架构和可用状态，留空时自动选择最新匹配镜像 |
| `OCI_AVAILABILITY_DOMAIN` | 否 | 当前自动查询（新加坡只有一个可用域） |

在 **Settings → Secrets and variables → Actions → Variables** 中配置仓库变量。变更在新轮开始时读取。
本仓库工作流未设置或清空 `A1_RESIZE_MODE` 时使用 `apply`。**暂停扩容请显式设为 `plan`，不要删除变量。**
其他仓库运行此工作流时使用 `plan`。直接运行脚本默认 `plan`，手动 dry run 始终只读。

| `A1_RESIZE_MODE` | A1 扩容行为 |
| --- | --- |
| `plan` | 只核实 A1 和容量。不会发送更新。 |
| `apply`（本仓库默认） | 允许原地升至 4/24，运行中的实例会重启。 |
| `off` | 关闭扩容，按原流程确认两台运行后停用。未决扩容须先核实。 |

`HUNT_RESERVED_STORAGE_GBS` 取值为 0–200 的整数，默认 0。其他区间的卷用量需要手动预留并随用量更新。
例如，区间外已用 60 GB，设置为 `60` 后，目标区间现有卷与计划新增卷合计最多可用 140 GB。

## 日常运维

- **待核实提醒** 由 `github-actions[bot]` 创建。请保留正文和隐藏标记。
  标记只记录状态和可用的实例 ID 哈希，跨轮核对时不会公开完整 ID 或重试令牌。
  实例就绪并通知成功后，脚本会自动关闭提醒。手动关闭前，先到 OCI 控制台确认请求已失败或实例已终止，
  没有在途创建且残留卷已计入用量。保持 Issues 启用，读取待核实提醒失败会暂停创建。
- **链条中断** 时，先看正式轮最后的摘要、续派步骤和机器人 Issue。上轮应续派且超过约 70 分钟没有正式轮时，
  排除未决创建和费用风险后，从 `main` 手动派发正式轮。确认新轮实际进入抢机步骤。
- **进度汇报** 由 Muse 侧的任务负责，每小时检查、每天 18:00（UTC+8）汇报。
  仓库工作流负责检查、创建 AMD、按模式扩容 A1 和写入 Issue。

## 完成后的检查

1. 在 OCI 控制台确认两台实例均为 `RUNNING`，私下记录公网 IP。
2. 确认 SSH 入站来源已限制为 Kenny 的公网 IP `/32`，再用 `ssh ubuntu@<公网IP>` 登录验证。
3. 若已扩容，核对原实例 ID、4/24、应用与网络，再核实是否应将过渡配额收回到 4/24。
4. 核实两台就绪通知和待核实提醒的关闭状态，确认工作流已停用且正式轮已经结束。
   随后删除 GitHub Secret `OCI_API_KEY` 和 OCI 专用用户 `a1-hunter-bot` 的 API 密钥。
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
| 实例冲突或已停机 | 同名、同规格、ID 或状态需要核对 | 到控制台核实，暂停重复创建 |
| `NotAuthorizedOrNotFound` | 权限或资源归属问题 | 检查策略语句、compartment、子网归属 |
| `LimitExceeded` | 服务限额不足 | 控制台 Limits 查 A1/AMD 限额 |
| 鉴权失败 / 401 | 密钥不匹配 | 检查 user OCID、fingerprint、私钥是否同一把 |
| 容量预检返回 403 | 缺少容量报告权限 | 检查容量报告权限。AMD 正式轮可尝试创建，A1 暂停扩容 |

## 工程与验证

Python 3.11+、系统 OpenSSL、Git 和 Make。运行时无第三方 Python 依赖。离线测试不需要云凭据。

```bash
make test        # 单元测试、签名验签和跨轮恢复模拟
make check       # 测试与 Git 差异检查
make actionlint  # 工作流静态检查，需要本地安装 actionlint
```

| 路径 | 职责 |
| --- | --- |
| [hunt.py](hunt.py) | 入口、双任务调度、创建保护、通知和工作流收尾 |
| [hunter/oci.py](hunter/oci.py) | 请求签名、分页、容量、限流与实例核对 |
| [hunter/github.py](hunter/github.py) | GitHub 请求与机器人通知查询 |
| [hunter/resize.py](hunter/resize.py) | A1 条件更新、跨轮记录、工作请求与成功核实 |
| [tests/](tests/) | 离线测试与模拟客户端 |

工作流先运行离线测试，再加载 OCI 凭据。发布步骤见 [AGENTS.md](AGENTS.md#修改与发布)。

## TODO 待办

- [x] 实现 AMD 优先、现有 A1 从 1/6 原地更新到 4/24，隔离新建、扩容与通知记录。
- [x] AMD 无容量时也检查 A1，任一任务先完成均保留另一任务。
- [ ] 确认 AMD 实际就绪，核对 PAYG 用量、重启安排及 A1 扩容结果。以原实例 ID 和 4/24 运行状态为准。
- [ ] 扩容后复核应用、账单、临时配额余量和密钥清理。

## 时间线

- 2026-12-13：建专用 compartment/VCN/IAM/配额/预算，脚本上线，
  dry run 通过；首次真实创建 Out of host capacity。
- 2026-12-14：发现 GitHub 定时触发大量丢弃；仓库改 Public + 长循环，
  晚间再改为工作流自触发链条，每小时定时作备份；Kenny 授权 full access。
- 2026-12-15：自触发链实测连续接续无断档。
- 2026-12-16：加抢 1 台 AMD；A1 增加 1核6G 降级档；
  每天 18:00 进度汇报；加入 AGENTS.md 立规矩。
- 2026-12-16 发布 [`57de359`](https://github.com/fanshu-520/oci-a1-hunter/commit/57de359bc9a2c96f2e9477fa1f0803c4e5ea5821)，
  增加费用检查、跨轮核实和通知重试，兼容容量报告缺少数量的情况。
  49 项离线测试与 [第 64 轮 dry run](https://github.com/fanshu-520/oci-a1-hunter/actions/runs/49765847591) 通过，
  [第 65 轮](https://github.com/fanshu-520/oci-a1-hunter/actions/runs/49765956432) 在 `main` 启动正式抢机。
- 2026-12-16 21:23（UTC+8），[A1 就绪](https://github.com/fanshu-520/oci-a1-hunter/issues/2)，
  随后由 [`0a44aca`](https://github.com/fanshu-520/oci-a1-hunter/commit/0a44acaca53eff7cffb5e9a13763f8cf08d9b539)
  暂停 A1 检测，集中抢 AMD。
- 2026-12-17，增加创建前记录、跨轮 ID 核对和 AMD 就绪后的双机确认。发布与恢复步骤见 [AGENTS.md](AGENTS.md)。
- 2026-12-17，项目记录显示曾手动尝试扩容至 4/24，配额检查通过后因主机无容量失败。
  新增 AMD 就绪后的可选扩容阶段，保留原 A1 和既有区间配额。
- 2026-12-17，改为每次优先检查 AMD，明确无容量时也可原地扩容 A1。两个任务分别通知和核实。
