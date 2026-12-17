# OCI 新加坡免费机自动抢机（oci-a1-hunter）

**当前只抢 1 台 AMD Micro。** 2026-12-16 21:23（UTC+8），[机器人通知 #2](https://github.com/fanshu-520/oci-a1-hunter/issues/2)
确认 A1 当时已按 1 OCPU / 6 GB 运行。A1 主动检测已暂停。脚本不会补建、启停或扩容这台机器。

| 机型 | 实例名 | 规格 | 当前策略 |
| --- | --- | --- | --- |
| AMD（x86） | `kenny-amd-sg` | `VM.Standard.E2.1.Micro`，1/8 OCPU / 1 GB | 检查容量，最多创建 1 台 |
| A1（ARM） | `kenny-a1-sg` | `VM.Standard.A1.Flex`，1 OCPU / 6 GB | 保留现有实例，跳过 A1 镜像、根区间和容量查询 |

两台机器的目标配置均为新加坡主区域 `ap-singapore-1`、Canonical Ubuntu 24.04、50 GB 启动卷和公网 IP。
[工作流](.github/workflows/hunt.yml) 明确设置 `HUNT_A1=false`、`HUNT_AMD=true`。
脚本默认也只检查 AMD，未指定 `DRY_RUN` 时只读运行。正式创建仅允许在 GitHub Actions 的 `main` 分支执行。

## 查看进度

在 [Actions](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml)
找到 `正式抢机 · main`，确认 `Check capacity and hunt enabled targets` 步骤正在执行。
再看[机器人 Issue](https://github.com/fanshu-520/oci-a1-hunter/issues?q=is%3Aissue+author%3Agithub-actions%5Bbot%5D)。
“等待下一次尝试”表示上次请求被明确拒绝，“待核实”表示禁止重复下单。
只有“已就绪”才表示确认了 `RUNNING`。公网 IP 请到 OCI 控制台查看。

## 运行方式

1. 打开 [Run workflow](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml)，选择 `main` 或已审查的可信分支。
   默认勾选 `dry_run`，只检查一次。它单独排队，不创建实例、不写 Issue、不停用工作流、不派发正式轮。
2. 确认摘要为 `dry_run_ok`。如果已有正式轮运行，日常检查到此即可。
   需要启动正式抢机时，选择 `main` 并取消勾选 `dry_run`。正式轮可以提交真实的 AMD 创建请求。其他分支只能运行 dry run。
3. 正式轮串行执行，每轮约 50 分钟，通常每 2 分钟检查一次。未完成时由工作流续派到 `main`。
   每小时第 3 分钟的定时触发作为备份，GitHub 可能推迟或跳过定时任务。

## AMD 创建与收尾

1. 读取专用区间的实例和机器人的未关闭记录。发现同名或同规格的未终止实例时停止下单。
   若要创建，先检查子网、存储和 x86 镜像，再向 OCI 查询 AMD 容量。
2. `OUT_OF_HOST_CAPACITY` 或 `AVAILABLE` 且数量为 0 时等待下轮，不新建 Issue。
   新加坡有时会省略 `availableCount` 或返回 `null`，此时 `AVAILABLE` 允许尝试创建。
   正式轮遇到预检 403 时可直接尝试创建。预检成功本身不能证明抢到了机器。
3. 提交前核对当前 `main` 提交、工作流启用状态和最新实例列表。只有确认机器人已保存
   **待核实**记录才向 OCI 发送请求。明确拒绝后复用该 Issue 等待下次尝试。
   创建请求已受理、超时或响应不明时保留记录，下一轮先核实，防止重复创建。
4. AMD 确认运行后，脚本用已读取的实例清单核对 A1 和原就绪通知，不额外请求 OCI 查询 A1。
   两台实例必须各自唯一、规格正确、ID 不同且均为 `RUNNING`。
   只有两台通知均确认且待核实提醒已处理，才会自动停用工作流。
   A1 无法确认时，脚本只报告 AMD 就绪，保留每小时定时复查。

## 如何读运行摘要

每轮可能有多条检查记录。先看最后一条的总体状态，再看 AMD 的结果和错误原因。
GitHub 页面上的 `pending` 表示工作流在排队，以下表格里的 `pending` 是脚本对实例的判断。

| 总体状态 | 含义与处理 |
| --- | --- |
| `dry_run_ok` | 本次检查通过，实际容量还需看每个规格的预检和创建结果。 |
| `dry_run_incomplete` | 检查出错、实例冲突或仍待核实。先处理摘要中的具体原因。 |
| `no_capacity` | AMD 暂无容量，自动重试。 |
| `rate_limited` | OCI 返回 429，暂停本次尝试并退避。 |
| `pending` | 创建已受理、响应不明或实例正在变更。保留机器人提醒，等待复查。 |
| `retry` | 可能涉及权限、配额、实例冲突、通知或停用失败。脚本继续复查，持续出现时排查具体原因。 |
| `hold_failed` | 轮末仍无法保存待核实提醒，停止自派发。每小时定时仍可能运行，立即核对 OCI 和 Issues 权限。 |
| `amd_ready` | AMD 已就绪并通知，A1 尚无法核实。停止自派发，保留定时复查和密钥。请核对 A1 与原通知。 |
| `already_exists` | 两台目标均已确认 `RUNNING`，通知已处理，工作流已成功停用。按下方清单收尾。 |

正式轮以 `no_capacity`、`rate_limited`、`pending` 或 `retry` 结束时自动续派。
如果上轮是 `amd_ready`，没有连续抢机任务属于预期行为。无需重新派发或恢复 A1 检测。

## 安全设计

- 工作流只接受定时和手动派发事件，自触发也使用 `workflow_dispatch`。唯一的 Action
  是锁定完整提交 SHA 的官方 `actions/checkout`，关闭凭据持久化。权限为
  `contents: read`、`issues: write` 和 `actions: write`。[工作流配置](.github/workflows/hunt.yml)
- 脚本使用 Python 标准库和系统 OpenSSL 签名。API 私钥由 Kenny 本人写入 GitHub Secret。
  运行时临时文件权限为 `0600`，退出时尽力覆写并删除。公开输出中禁止出现私钥、授权头和实例公网 IP。
- 只有受信任的代码才可使用 Secrets。修改工作流或运行前先阅读 [AGENTS.md](AGENTS.md)。
  保留专用 IAM 用户、最小权限、配额与预算保护，完成后按清单撤销密钥。

## 费用与保护

- 本项目采用的 A1 免费额度为
  每月 1,500 OCPU 小时 + 9,000 GB 小时（约合持续运行 2 OCPU/12 GB），
  PAYG 账号的超额部分可能产生费用。
  AMD 免费额度最多 2 台 E2.1.Micro，本项目只抢 1 台。[OCI 免费额度说明](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
- 已加两层保护（2026-12-13 配置）：配额策略 `a1-hunter-quota`
  把 compartment `a1-hunter` 的 A1 锁在 2 核/12 GB、块存储锁在 200 GB；
  预算 `a1-hunter-budget` 每月 1 单位、实际/预测支出 1% 阈值邮件告警
  （预算只是软提醒，不阻止消费）。
- 创建前检查目标区间内的同名或同规格实例。脚本无法覆盖其他区间，
  仍需在控制台核对租户内的实例和当月已用额度。
- 启动卷和普通块卷共用 200 GB。脚本合计目标区间与可用域中尚未终止的卷、区间外预留量
  和计划新增量。A1 在本区间的 50 GB 启动卷已计入现有用量，无需再填入区间外预留量。
  读取失败、分页不完整或预计超过 200 GB 时暂停创建。
- 当前公开仓库使用 GitHub 托管的标准 runner。改为私有仓库前，先评估长循环的分钟数和费用。
  [GitHub Actions 使用条款](https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features#actions)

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

在 **Settings → Secrets and variables → Actions → Variables** 设置可选仓库变量
`HUNT_RESERVED_STORAGE_GBS`，取值为 0–200 的整数，默认 0。其他区间的卷用量需要手动预留并随用量更新。
例如，区间外已用 60 GB，设置为 `60` 后，目标区间现有卷与计划新增卷合计最多可用 140 GB。

## 日常运维

- **待核实提醒** 由 `github-actions[bot]` 创建。请保留正文和隐藏标记。
  标记只记录状态和可用的实例 ID 哈希，跨轮核对时不会公开完整 ID 或重试令牌。
  实例就绪并通知成功后，脚本会自动关闭提醒。手动关闭前，先到 OCI 控制台确认请求已失败或实例已终止，
  没有在途创建且残留卷已计入用量。保持 Issues 启用，读取待核实提醒失败会暂停创建。
- **链条中断** 时，先看正式轮最后的摘要、续派步骤和机器人 Issue。AMD 未就绪且超过约 70 分钟没有正式轮时，
  排除未决创建和费用风险后，从 `main` 手动派发正式轮。确认新轮实际进入抢机步骤。
- **进度汇报** 由 Muse 侧的任务负责，每小时检查、每天 18:00（UTC+8）汇报。
  仓库工作流负责检查、创建实例和写入 Issue。

## 抢齐之后立刻做

1. 在 OCI 控制台确认两台实例均为 `RUNNING`，私下记录公网 IP。
2. 确认 SSH 入站来源已限制为 Kenny 的公网 IP `/32`，再用 `ssh ubuntu@<公网IP>` 登录验证。
3. 保持现有 A1 的 1 OCPU / 6 GB。将来若考虑扩容至 2/12，先与 Kenny 确认。
   改规格需停机，容量不足可能无法重新启动。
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
| 容量预检返回 403 | 缺少容量报告权限 | dry run 会提示检查不完整，正式轮可能直接尝试创建。检查容量报告权限 |

## 本地测试

```bash
python3 -m unittest discover -b
```

工作流在加载 OCI 凭据前也会运行这套离线测试，覆盖签名验签、容量与存储检查、
A1 暂停、跨轮防重复、通知恢复和停用逻辑，不需要真实甲骨文账号。
发布代码前，先在可信分支验证候选提交，再更新 `main`。详见 [修改与发布](AGENTS.md#修改与发布)。

## TODO 待办

- [ ] **新功能：自动扩容 A1 到 4 OCPU / 24 GB**（仅待办，尚未实现，不要直接动手，
  实现前先与 Kenny 确认）。背景：账号为 Pay As You Go，A1 免费额度为每月前
  3,000 OCPU 小时 + 18,000 GB 小时，即 4核24G 全天候免费（纯免费账号才降到
  2核12G）。现有 A1 为 1核6G；2026-12-17 手动扩容一次，配额放行后因
  Out of host capacity 失败。配额策略 `a1-hunter-quota` 已永久调到 5 OCPU / 30 GB
  （改规格时旧+新叠加计算，4/24 上限会拦截 1/6→4/24；存储仍 200 GB）。
  实现思路（待确认）：在现有抢机链条中每轮顺带尝试一次改规格，蹲到容量自动
  升到 4/24 并通知；注意改规格需停机重启、失败时实例状态核实、防重复尝试、
  以及扩容成功后的配额与文档更新。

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
