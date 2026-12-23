# OCI 新加坡实例自动化（oci-a1-hunter）

**正式抢机由原新加坡 A1 上的 systemd 服务负责。** 进度、告警和恢复步骤见
[VPS 运行手册](docs/vps.md)。GitHub 保留源码、测试和备用工作流。仓库变量
`HUNTER_OWNER` 缺失或不精确等于 `github` 时，即便工作流被重新启用，也会跳过正式提交和续派。
交接后的状态以 VPS 本地记录为准，历史 Issues 不再实时更新。禁止同时启用两个正式执行端。

**正式轮先请求创建 AMD Micro，再按条件请求原地扩容 A1，两个操作都跳过容量报告。**
AMD 确认无容量、因配额问题暂停或已就绪，且没有未决创建时，等 5 秒再处理 A1。
先完成的任务单独记录，另一项继续运行。脚本不会新建第二台 A1。

| 优先级 | 实例 | 目标 | 进入条件 |
| --- | --- | --- | --- |
| 1 | `kenny-amd-sg` | `VM.Standard.E2.1.Micro`，1/8 OCPU / 1 GB | 没有同名或同规格实例，没有未决创建，费用检查通过 |
| 2 | `kenny-a1-sg` | `VM.Standard.A1.Flex`，从 1 OCPU / 6 GB 升至 2 OCPU / 12 GB | AMD 无容量、配额暂停或已就绪并通知，且无未决创建。须匹配[原 A1 就绪通知 #2](https://github.com/fanshu-520/oci-a1-hunter/issues/2) |

[工作流](.github/workflows/hunt.yml) 保持 `HUNT_A1=false`、`HUNT_AMD=true`。A1 的新建开关与扩容开关独立。
VPS 模板使用 `apply`。VPS 需通过本机许可、独占锁和身份检查，备用工作流仅允许 `main` 正式轮提交。
OCI 会重启运行中的实例。请先确认备份、可接受的停机时间、租户用量与计费规则。
详见[扩容与异常恢复](docs/resize.md)。

目标区域为 `ap-singapore-1`。两台机器使用 Canonical Ubuntu 24.04、50 GB 启动卷和公网 IP。
原地扩容保留实例 ID，不新增卷。

## 查看进度

[8 小时同段实测](docs/retry-comparison.md)汇总了 AMD 创建和 A1 扩容的提交次数、间隔与限流情况。可下载[脱敏汇总 CSV](docs/retry-comparison.csv)。

VPS 使用 `sudo journalctl -u oci-a1-hunter@run.service -n 30 --no-pager` 查看最近一轮。
[每小时看板](https://github.com/fanshu-520/oci-a1-hunter/issues/6)由独立服务发布脱敏汇总。对比各自的尝试间隔、限流和无响应次数时，需选相同长度的时间窗口。
下面有关 Actions、机器人 Issue 和续派的说明仅适用于正式回切 GitHub 后的运行方式。

在 [Actions](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml)
找到 `正式抢机 · main`，确认 `Check capacity and hunt enabled targets` 步骤正在执行。
再看[机器人 Issue](https://github.com/fanshu-520/oci-a1-hunter/issues?q=is%3Aissue+author%3Agithub-actions%5Bbot%5D)。
请求进行中、明确无容量或遇到普通 429 时，机器人只更新已有记录的正文，不改标题、不关闭或重开 Issue、
不评论，也不另发失败通知。配额暂停提醒、跨轮限流记录和成功通知保留。
AMD 就绪通知和 A1 扩容成功通知分别确认对应实例的 `RUNNING` 状态。公网 IP 请到 OCI 控制台查看。

## 运行方式

以下为备用 GitHub 工作流。切换前必须先完成 [VPS 交接核对](docs/vps.md)，停用 VPS 后才可将 `HUNTER_OWNER` 调回 `github`。

1. 打开 [Run workflow](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml)，选择 `main` 或已审查的可信分支。
   默认勾选 `dry_run`，对仍需处理的 AMD 和 A1 做一次只读检查，包括容量预检。
   它单独排队，不创建或修改实例，不写 Issue，不停用工作流，不派发正式轮。
2. 确认摘要为 `dry_run_ok`。如果已有正式轮运行，日常检查到此即可。
   需要启动正式抢机时，选择 `main` 并取消勾选 `dry_run`。正式轮可提交真实的 AMD 创建请求，扩容行为由模式决定。其他分支只能运行 dry run。
3. 一个正式轮约 50 分钟，包含多个检查周期。仅在 OCI 明确拒绝分配容量且复查通过后[缩短等待](#重试间隔)。
   需要重试时由工作流续派到 `main`。每小时第 3 分钟的定时触发作为备份，GitHub 可能推迟或跳过。

## 两个任务如何衔接

当前配置为 `HUNT_A1=false`、`HUNT_AMD=true`。每个周期先检查专用区间实例、机器人通知和待核实记录。
同名或同规格实例尚未终止、已有 AMD 就绪通知但清单找不到原机，均不得自动补建。
若仍需创建 AMD，通过子网、存储和 x86 镜像检查后，直接向 OCI 提交 `POST /20160918/instances`。

| AMD 结果 | 本周期如何处理 A1 |
| --- | --- |
| 创建明确返回无容量 | 解除 AMD 待核实标记后，等待 5 秒再处理 A1 |
| AMD 配额不足，已确认拒绝并保存暂停提醒 | AMD 暂停创建，等待 5 秒后 A1 仍可继续 |
| 唯一的目标 AMD 已确认 `RUNNING` | 就绪通知成功并处理完创建记录后，等待 5 秒再处理 A1 |
| 创建已受理、结果不明、实例冲突、通知未确认或其他错误 | 暂缓新扩容，保留已有记录 |
| OCI 限流 | 两个任务一起退避，跳过后续尝试 |

- **提交前**，VPS 核对本机许可、锁、数据库及宿主身份。备用 Actions 核对当前 `main` 提交和工作流启用状态。
  两端都复查最新实例清单。创建与扩容各有独立的
  待核实记录。确认机器人已保存对应记录后才发起请求。若 AMD 状态在等待期间发生变化，
  放弃本次扩容。
- **扩容时**，核对原 A1 的 ID、可用域、运行状态、规格及 ETag。正式轮 `apply` 直接向
  `PUT /20160918/instances/{原实例 ID}` 提交 2/12 条件更新。脚本不单独发送停机、启动或重建请求。
- **再次尝试前**，若扩容明确因无容量失败，或收到 HTTP 412，先确认原机仍以 1/6 运行，
  下一周期重新检查并读取最新 ETag。若响应不明，保留记录，只复查原请求。
- **A1 先完成时**，单独通知扩容成功并关闭对应记录，保留 AMD 自动续派。后续核对已有通知，
  不重复扩容。A1 待核实或扩容失败时，AMD 仍按自己的检查结果继续运行。
- **停用前**，确认两台实例 ID 不同，AMD 与原 A1 均按目标规格运行，通知成功且未决记录已处理。
  在 `off` 模式下，沿用关闭扩容时的双机就绪收尾规则。

dry run 只读预检。正式轮 `plan` 仍预检 A1，AMD 照常提交创建请求。
`AVAILABLE` 不能保证创建或扩容成功。历史 `HUNT_A1=true` 新建模式沿用原预检与降档规则，
当前工作流未启用该模式。

## 重试间隔

常规检查随机等待 120–180 秒。新一轮开始、出错或限流后，重新计算 AMD 连续无容量的次数。

- **AMD 首次明确无容量**时，保留基础等待。若 A1 也明确无容量且本轮剩余至少 185 秒，分两段各等 60–90 秒，
  限流保护可延长两段。中间只额外尝试一次原 A1 扩容。先重查 AMD 清单，核对同一条已解除待核实标记的无容量记录，
  确认没有在途请求，再按原流程检查 A1。此次不创建 AMD。
- **AMD 连续第二次及以后明确无容量**时，根据当前小时的记录选择基础等待。只剩 A1 时基础等待为 60–90 秒。
  两个任务始终串行，先检查 AMD，等满 5 秒后再按条件处理 A1。正式 VPS 可按下节逐步缩短等待。
- 其他失败或结果不明时不加速。遇到 429 时两项任务一起退避，连续限流时指数退避，遵守更长的 `Retry-After`。

### VPS 自适应调速

只在 VPS 正式运行、AMD 新建与原 A1 扩容 `apply` 同时启用、基准等待 120 秒时生效。
每连续 **8 个完整周期**确认同一组合缺货并且记录已复核、没有未决请求，等待下限就降低 5 秒。
从 60 秒依次降到 55、50、45、40、35、30、25、20 秒。每档另加 0–4 秒随机等待。
这是周期结束后的等待。双目标的两次同类提交之间还要加上串行间隔和接口耗时。

- 当两边均明确缺货、AMD 已就绪或配额暂停后只剩 A1 缺货、A1 已完成后只剩 AMD 缺货时，分别计数。
  切换组合清零计数，快档回到 60 秒，慢档保护保留。补试不增加计数。出错、未决、时钟回拨或重启后须重新取得 8 个合格样本。
  最近档位跨轮保留，24 小时未更新且冻结结束后失效。
- 正常换轮通常重新计数。唯一例外是同一进程在 20 秒档持续双缺货且不处于退避或冻结中。
  旧轮等满、宿主、写入锁、数据库、配置、记录与时钟全部复核通过时，内存中最多沿用 6 个合格样本。
  新轮先做一次完整检查，中间只补试一次 A1，再做第二次完整检查。仅在上述交接持续有效时，
  补试前后两段常规等待各收窄至 60–64 秒。两次完整检查均确认双缺货才可恢复 20–24 秒。
  重启后不会从数据库恢复这些样本。
- **可选的短等待试验**只对 VPS 上显式设置了 `HUNT_PROBE_15=true` 的双目标正式进程生效。默认关闭。
  同一进程在 20 秒档累计至少 400 秒、16 个已等满且双写确认缺货的合格周期后，
  在轮内有足够时间时可把 20–24 秒减为 15–19 秒。常规等待、补试与停顿不计入上述时长。
  仍先做所有查询与防重检查，AMD 和 A1 间隔至少 5 秒。末段保留 20–24 秒。
  记录异常、请求序列变化、无响应、在途、目标变化、限流或服务端要求暂停时，当前进程退出试验。
  试验资格不持久化。持久档位仍是 20 秒，首次限流按原规则退至至少 25 秒。见 [VPS 手册](docs/vps.md#短等待试验)。
- 任何 OCI 请求遇到 429 都先给两个任务一起退避。首次等待 120–180 秒，连续触发时为 240、480、600 秒，
  服务端要求更久就等更久。即使跨轮或重启也不提前请求。退避结束后，先按基础间隔或更慢的保护档重新积累样本。
  满 8 次后可以使用退档后的等待值，冻结期内不能继续降低快档的等待下限。
- 若 503 响应带有有效且未过期的 `Retry-After`，两个任务也完整退避。调用记录保留 HTTP 503，
  不增加 HTTP 429 计数。扩容明确因缺货被拒绝时，等暂停结束后再读取原机，结果不明时保持待核实。
- 快档遇到 429 将等待下限调高 5 秒，并在退避结束后暂停继续提速 2 小时。6 小时内或上次冻结
  结束后 1 小时内再次触发，暂停期依次增至 6、12 小时。仍在冻结期内又触发则调高 10 秒，最多退到 60 秒。
  退到 60 秒档且仍在冻结时，双目标或只剩 A1 至少等 65 秒，只剩 AMD 至少等 70 秒，保留原先更长的等待。
- 如果退回基础档后仍频繁限流，依据复发间隔维持原档或增加 5、10 秒。此时保护下限最高为 120 秒，另加 0–4 秒抖动。
  已有的更长等待和 `Retry-After` 始终优先。高于 60 秒的档位在完整退避结束 6 小时后或冻结结束时（取较早者），才可每 8 个合格样本回落 5 秒。
  恢复到 60 秒后，仍须等完整冻结期结束才能再次低于 60 秒。
- 在 VPS 服务环境设置 `HUNT_STEADY_RETRY=false` 可关闭自适应调速，按[运行手册](docs/vps.md)安全重启。
  此开关同时撤掉额外慢档保护。调速记录读写或校验失败时本轮不再加速，已知的慢档仍可生效。
  两种情况都保留限流截止和未决记录。备用 Actions 一直使用基础等待。

比较同一时段两个目标各自的非 429 写响应数及最长间隔，并单独核查无响应、其他错误和未决请求。
响应数增加表示能覆盖更多尝试时点，不能推算实际分配到容量的概率。

### 分时重试

仅在当前 AMD 优先模式、基准等待 120 秒且已满足连续缺货条件时使用下表。等待不包含 API 耗时。
从上至下取首个符合的条件。服务器要求的等待、共同退避、防重复和身份检查始终优先。

| 本小时 AMD 明确缺货与限流样本 | 等待范围 |
| --- | --- |
| 至少两次 429，且占比达到 25% | 100–130 秒 |
| 还有其他 429 记录 | 75–90 秒 |
| 至少 8 次且没有 429 | 60–70 秒 |
| 少于 8 次且没有 429 | 参考前三天同一小时最近一个样本量至少 10 的时段。限流率达到 25% 时等 75–90 秒，零限流等 60–70 秒，其他情况等 60–90 秒 |

上表决定基础等待。VPS 取得[自适应调速](#vps-自适应调速)资格后可使用更短的档位。
该小时曾触发 AMD 429 时，即使配额记录随后关闭，仍保留限流样本。

首次上线用本仓库 #143–179 中最后 24 个小时段的 AMD 响应计数作参考。没有固定的早晚高峰。
按时间自动淘汰超过 72 小时的样本。仅在已有 AMD 记录正文附加小时编号、采样数和 429 次数，
不为统计另发请求。记录缺失或无法解析时回到已有有效样本或默认间隔。补试 A1 不计入 AMD 样本。

## 如何读运行摘要

每轮末尾汇总两个目标已收到响应的提交、明确缺货、429、待核实周期和距离上次提交的时间。
人工复核、记录异常和长时间待核实会在 Actions 中产生去重警告。先看最后一条的总体状态，再看两个分项。
AMD 明确无容量时，即使 A1 分项为 `resized`、`resize_plan` 或 `resize_review`，
总体状态仍为 `no_capacity`，工作流会继续抢 AMD。此时应保留密钥。
AMD 分项 `quota_paused` 表示创建因限额或配额不足暂停，A1 仍可继续。
A1 因配额不足暂停时分项为 `resize_review`，不影响 AMD。
GitHub 页面上的 `pending` 表示工作流在排队，以下表格里的 `pending` 是脚本对实例的判断。

| 总体状态 | 含义与处理 |
| --- | --- |
| `dry_run_ok` | 只读检查通过，实际能否分配资源以正式请求结果为准。 |
| `dry_run_incomplete` | 检查出错、实例冲突或仍待核实。先处理摘要中的具体原因。 |
| `no_capacity` | 仍有目标暂无容量，下一周期复查。 |
| `quota_paused` | AMD 因限额或配额不足暂停，保留定时复查。核实请求未受理且配额问题解决后，手动关闭对应提醒。 |
| `rate_limited` | OCI 返回 429，两项任务暂停。同一轮连续限流时指数退避，始终遵守更长的 `Retry-After`。 |
| `pending` | 创建或扩容已受理、响应不明或实例正在变更。保留机器人提醒，等待复查。 |
| `retry` | 可能涉及权限、实例冲突、通知或停用失败。脚本继续复查，持续出现时排查具体原因。 |
| `retired` | 已确认 main 换版或工作流停用，旧轮停止写入和续派。发布者需确认新版本实际运行。 |
| `hold_failed` | 轮末仍无法保存待核实提醒，停止自派发。每小时定时仍可能运行，立即核对 OCI 和 Issues 权限。 |
| `resize_plan` | AMD 已就绪，A1 扩容仅检查。保留每小时定时复查。 |
| `resize_review` | 身份、工作请求、实例状态或配置需要核实。停止自派发，保留每小时复查。 |
| `resized` | 已复查原 A1 为 2/12 且运行中，AMD 已就绪，通知已处理，工作流已停用。 |
| `amd_ready` | AMD 已就绪并通知，A1 尚无法核实。停止自派发，保留定时复查和密钥。请核对 A1 与原通知。 |
| `already_exists` | 两台目标均已确认 `RUNNING`，通知已处理，工作流已成功停用。按下方清单收尾。 |

正式轮以 `no_capacity`、`rate_limited`、`pending` 或 `retry` 结束时自动续派。
总体状态为 `amd_ready`、`quota_paused`、`resize_plan` 或 `resize_review` 时等待定时复查。
续派步骤记录下一轮链接。响应丢失时按时间、分支、版本和正式轮身份回查，结果不明不重复派发。
只有 CLI 未启动或明确被限流，且查询确认未找到新轮时，才允许一次退避后的补派。仍须确认下一轮已进入抢机步骤。
当服务端 `Retry-After` 超过基准等待时，机器人在休眠前将截止时间保存到单独的 Issue。
后续运行先检查该记录，到期前不会请求 OCI。请保留记录，正式轮会在到期后自动关闭它。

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
  另列 1,500 / 9,000。请以本租户合同和实际账单为准。单台 2/12 运行 31 天会用掉 1,488 / 8,928，
  同租户其他 A1 用量也要计算。AMD 仅允许一台 Micro。
- 根据 2026-12-17 的运维记录，`a1-hunter-quota` 给当时的 1/6 → 4/24 原地变更预留了新旧规格叠加的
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

上述历史记录未列出工作请求列表权限。实际授权以租户为准。
按 [Oracle 权限表](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/corepolicyreference.htm)，
`ListWorkRequests` 单独要求 `WORKREQUEST_INSPECT`。新工作可以像
[Oracle 官方 SDK](https://github.com/oracle/oci-python-sdk/blob/master/src/oci/core/compute_client_composite_operations.py#L2523-L2557)
一样，按扩容响应中的 ID 直接查进度。若旧记录只有摘要，恢复仍需列表权限。
脚本不会修改 IAM。详见 [VPS 预检](docs/vps.md#查看与预检)。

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
| `plan` | A1 只读核实并查询容量。正式轮仍可直接创建 AMD。 |
| `apply`（本仓库默认） | 正式轮通过安全检查后直接提交 2/12 原地更新，运行中的实例会重启。 |
| `off` | 关闭扩容，按原流程确认两台运行后停用。未决扩容须先核实。 |

`HUNT_RESERVED_STORAGE_GBS` 取值为 0–200 的整数，默认 0。其他区间的卷用量需要手动预留并随用量更新。
例如，区间外已用 60 GB，设置为 `60` 后，目标区间现有卷与计划新增卷合计最多可用 140 GB。

## 日常运维

- **待核实提醒** 由 `github-actions[bot]` 创建。请保留正文和隐藏标记。
  标记只记录状态和可用的实例 ID 哈希，跨轮核对时不会公开完整 ID 或重试令牌。
  实例就绪并通知成功后，脚本会自动关闭提醒。手动关闭前，先到 OCI 控制台确认请求已失败或实例已终止，
  没有在途创建且残留卷已计入用量。保持 Issues 启用，读取待核实提醒失败会暂停创建。
- **配额暂停**时，脚本把对应的机器人 Issue 更新为暂停提醒。确认请求未被受理且限额或配额问题已解决后，
  手动关闭这条提醒，后续检查会恢复对应操作。脚本不会自动提额。
- **链条中断** 时，先看正式轮最后的摘要、续派步骤和机器人 Issue。上轮应续派且超过约 70 分钟没有正式轮时，
  排除未决创建和费用风险后，从 `main` 手动派发正式轮。确认新轮实际进入抢机步骤。
- **进度汇报** 由 Muse 侧的任务负责，每小时检查、每天 18:00（UTC+8）汇报。
  仓库工作流负责检查、创建 AMD、按模式扩容 A1 和写入 Issue。

## 完成后的检查

1. 在 OCI 控制台确认两台实例均为 `RUNNING`，私下记录公网 IP。
2. 确认 SSH 入站来源已限制为 Kenny 的公网 IP `/32`，再用 `ssh ubuntu@<公网IP>` 登录验证。
3. 若已扩容，核对原实例 ID、2/12、应用与网络，再与维护者核实是否需要调整原先的过渡配额。
4. 核实两台就绪通知和待核实提醒的关闭状态，确认工作流已停用且正式轮已经结束。
   随后删除 GitHub Secret `OCI_API_KEY` 和 OCI 专用用户 `a1-hunter-bot` 的 API 密钥。
5. 检查 Always Free 用量与账单，确认无超额。
6. 停用 Muse 侧每小时检查与每日汇报；仓库改回 Private 或归档由 Kenny 决定。

注意：Always Free 闲置实例可能被甲骨文回收，重要数据另行备份；
不要用假负载骗闲置检测。若到 2027-01-13 仍未抢齐，
报告并建议轮换 API 密钥或重新评估。

## 收到 HTTP 500 后会不会重复下单

**只看 `HTTP 500 InternalError` 无法判断请求是否已受理。** 对 AMD 创建和 A1 扩容，
请在同一次检查中查看对应目标的分项结果和机器人 Issue。日志只显示允许公开的错误码，
脚本还会读取 OCI 响应中的错误消息。总体 `no_capacity` 可能只反映 AMD 的结果。

| 写请求的返回结果 | 脚本如何处理 |
| --- | --- |
| 错误响应带有工作请求 ID、实例 ID、生命周期状态，或标准缺货消息明确指向另一目标规格 | 保留待核实状态，不据此重发。若同时收到 429 或带有效等待时间的 503，两项任务均退避。 |
| 500 或 503，错误码为 `OutOfHostCapacity`、`OutOfCapacity`，或结构化错误符合已知缺货整句（含已知规格、可用域后缀）。未知错误码、配额、否定语句和非 JSON 响应不按缺货处理 | 按明确容量不足处理。AMD 须确认待核实记录已解除，A1 还须确认原机仍以 1 OCPU / 6 GB 运行。按[重试间隔](#重试间隔)等待，重新检查后才可提交。 |
| 500 或 503 但没有上述容量证据，或遇到 502、504、超时、响应丢失 | 保留待核实记录。后续只查询该目标的实际结果，禁止盲目重发。 |
| 429 | 两个目标一起退避，遵守 `Retry-After`。 |

例如，AMD 创建请求可能已被 OCI 受理，但响应在途中丢失。脚本在发送请求前就已写入
待核实 Issue。即使 GitHub 更换运行器，新一轮也会先读取这条记录。短暂空列表或一次 404
均不足以再次创建。确认唯一匹配的 AMD 已为 `RUNNING` 后，脚本才会通知并关闭记录。

记录 PATCH 响应异常时，先直接读取同一条机器人 Issue。已生效的写入无需重发。仅在原状态、
正文、标题和版本均未变化且 main 仍可写时，按 2、5、15 秒间隔有限补写。这里不会重放 OCI 请求。
已关闭的 AMD 就绪通知也会核对实例 ID 摘要，出现替换或多个不同摘要时暂停自动收尾。

**看到“待核实”时请保留 Issue。** 长时间没有进展时，核对 OCI 实例清单、工作请求及审计日志。
确认请求未生效、没有在途操作并核实存储占用后，才可按[恢复说明](docs/resize.md#异常处理)处理。
状态判断见 [is_capacity_error](hunter/oci.py)。

## 常见情况

| 现象 | 含义 | 处理 |
| --- | --- | --- |
| `Out of host capacity` | OCI 明确拒绝分配容量 | 解除对应记录前核实结果，等下一周期 |
| 扩容返回 HTTP 412 | 实例版本可能已变化 | 核实原 1/6 仍在运行，下一周期重新获取 ETag |
| 结果不明的操作冲突 | 请求可能已受理 | 保留记录，仅复查原请求，不重复提交 |
| 实例冲突或已停机 | 同名、同规格、ID 或状态需要核对 | 到控制台核实，暂停重复创建 |
| `NotAuthorizedOrNotFound` | 权限或资源归属问题 | 检查策略语句、compartment、子网归属 |
| `LimitExceeded` / `QuotaExceeded` | 限额或配额不足 | 暂停对应操作并提醒，核实控制台配额与用量 |
| 鉴权失败 / 401 | 密钥不匹配 | 检查 user OCID、fingerprint、私钥是否同一把 |
| 容量预检返回 403 | 可能缺少容量报告权限 | 检查 dry run 或 `plan` 所需权限。正式轮 AMD 创建和 A1 `apply` 不调用容量报告 |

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
| [hunter/hourly.py](hunter/hourly.py) | 香港时间的限流计数和等待范围 |
| [hunter/summary.py](hunter/summary.py) | 脱敏统计和告警 |
| [hunter/dispatch.py](hunter/dispatch.py) | 正式轮续派、查询与防重复 |
| [tests/](tests/) | 离线测试与模拟客户端 |

工作流先运行离线测试，再加载 OCI 凭据。发布步骤见 [AGENTS.md](AGENTS.md#修改与发布)。

## TODO 待办

- [x] 实现 AMD 优先、现有 A1 从 1/6 原地更新到 2/12，隔离新建、扩容与通知记录。
- [x] AMD 无容量时也检查 A1，任一任务先完成均保留另一任务。
- [x] 正式轮直接提交创建和扩容请求，按周期复查，遇限流时两个任务一起退避。
- [ ] 确认 AMD 实际就绪，核对 PAYG 用量、重启安排及 A1 扩容结果。以原实例 ID 和 2/12 运行状态为准。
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
- 2026-12-17，正式轮 AMD 创建与 A1 `apply` 改为直接请求。变更前的版本保存在
  [`backup/pre-direct-20261217-a62d32f`](https://github.com/fanshu-520/oci-a1-hunter/tree/backup/pre-direct-20261217-a62d32f)
  （[`a62d32f`](https://github.com/fanshu-520/oci-a1-hunter/commit/a62d32ff8f7bb43439863bbaa6dba41433a396b5)）。
- 2026-12-21，将现有 A1 的原地扩容目标从 4/24 改为 2/12，达到后仅继续未完成的 AMD 任务。保留历史记录、配额与重试策略。
