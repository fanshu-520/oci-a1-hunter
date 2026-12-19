# AGENTS.md — oci-a1-hunter 规矩

本仓库是 Kenny 的新加坡甲骨文（OCI）免费机自动抢机项目。任何 agent（或人）
改这个仓库、跑这个工作流之前，先读完本文件。规矩与代码冲突时，先停下来
向 Kenny 说明，不要自行放宽规矩。

## 目标（不要扩大）

**每次优先检查 AMD，两个任务串行执行，分别确认完成。** Kenny 的 OCI 主区域为 `ap-singapore-1`，账号为 PAYG。
2026-12-16 21:23（UTC+8）的 [Issue #2](https://github.com/fanshu-520/oci-a1-hunter/issues/2)
确认了原 A1 的 1 OCPU / 6 GB 状态。Kenny 已要求实现后续的 4/24 原地扩容。

| 顺序 | 实例 | 规格与允许操作 |
| --- | --- | --- |
| 1 | `kenny-amd-sg` | 最多创建一台 `VM.Standard.E2.1.Micro`，1/8 OCPU / 1 GB |
| 2 | `kenny-a1-sg` | 原 `VM.Standard.A1.Flex` 从 1 OCPU / 6 GB 更新至 4 OCPU / 24 GB，禁止补建 |

系统均为 Canonical Ubuntu 24.04，启动盘各 50 GB，分配公网 IP，SSH 公钥来自
`OCI_SSH_PUBLIC_KEY`。A1 用 aarch64，AMD 用 x86 镜像。

[工作流](.github/workflows/hunt.yml) 保持 `HUNT_A1=false`、`HUNT_AMD=true`。
A1 新建逻辑和扩容互斥。Kenny 已确认潜在费用和重启风险，授权本仓库按 `apply` 原地更新这台 A1。
Kenny 已批准在当前正式轮跳过容量报告。AMD 直接 POST 创建，A1 在 `apply` 下直接 PUT 扩容。
两个任务使用同一正式轮，禁止并发发起创建与扩容。不得跳过身份、费用、状态或防重复检查。
工作流仅在本仓库默认 `apply`。如需暂停，显式设置仓库变量 `A1_RESIZE_MODE=plan`。
删除变量会恢复自动扩容。变更下轮生效，dry run 始终只读。
遵循[扩容与恢复手册](docs/resize.md)，不更新或重开原就绪通知。

## 硬性上限（PAYG 账号，超了真扣钱）

- 唯一允许的 A1 原地更新目标为 4 OCPU / 24 GB。禁止向历史新建列表增加 4/24。
  [价格与用量说明](README.md#费用与保护)列出 PAYG 价目和免费文档差异，禁止保证零费用。
  2026-12-17 运维记录中的 5/30 仅用于新旧规格叠加的配额检查，禁止当作新建或扩容目标。
- AMD 只建 1 台 `VM.Standard.E2.1.Micro`，不建其他任何 AMD/付费规格。
- 启动卷和普通块卷合计不得超过 200 GB Always Free 块存储额度（两台各 50 GB）。
  其他区间如有用量，在仓库变量 `HUNT_RESERVED_STORAGE_GBS` 中预留实际占用量
  （0–200 GB，默认 0）。检查目标可用域的启动卷、块卷、预留量及计划新增量。
  区间内现有 A1 启动卷已计入用量，勿重复预留。暂停目标的未决请求也要预留空间。
  列表不完整、容量未知或预计超额时暂停所有创建。
- 不创建目标之外的任何云资源（数据库、负载均衡、额外卷、预留 IP 等）。
- OCI 侧已有保护，不要删除或放宽：配额策略 `a1-hunter-quota`
  （项目记录为 A1 5 核/30 GB、存储 200 GB，作用于 compartment `a1-hunter`）
  和预算告警 `a1-hunter-budget`（每月 1 单位、1% 阈值告警）。
- 每次创建前复查实例。同规格或同名实例尚未终止时，禁止重复创建。
  必须指定专用区间。将来即使获准恢复 A1，根区间已有 A1 或查询失败时也须暂停创建 A1。
  脚本无法核算其他子区间和当月已消耗的全部免费额度，需在控制台核实。

## 密钥与隐私（本仓库是 Public）

- OCI API 私钥只存在 GitHub Secret `OCI_API_KEY` 里，由 Kenny 本人填入。
  任何 agent 不得索要、查看、打印、提交或转存私钥，也不得让 Kenny 把
  私钥发到聊天或文件里。
- 日志、Issue、摘要、提交信息里禁止出现：私钥、Authorization 头、
  实例公网 IP（成功通知只写实例名/规格/状态，IP 到控制台看）。
- 其余必填 Secrets 包括 `OCI_TENANCY_OCID`、`OCI_USER_OCID`、
  `OCI_COMPARTMENT_OCID`、`OCI_FINGERPRINT`、`OCI_SSH_PUBLIC_KEY`。
  可选的镜像、子网和可用域设置见 [README](README.md#github-secrets-与变量)。
  不要新增需要 Kenny 手工填的 Secret，除非没有别的办法且已向他说明。
- 专用 IAM 用户 `a1-hunter-bot`（组 `a1-hunters`）权限只限
  compartment `a1-hunter` 内的实例/卷/网络使用等最小集合，
  不要给它管理员权限或控制台密码。

## 工作流安全（不要削弱）

- 触发方式只有 `schedule`（每小时第 3 分钟备份）和 `workflow_dispatch`
  （手动运行和续派到 `main`）。禁止加入 `pull_request` /
  `pull_request_target` 等会让外部代码带着 Secrets 运行的触发。
- 唯一使用的 Action 是官方 `actions/checkout`，必须锁定完整 commit SHA，
  且 `persist-credentials: false`。新增 Action 需 Kenny 同意并同样锁 SHA。
- 权限保持最小：`contents: read`、`issues: write`、`actions: write`。
- `hunt.py` 只用 Python 标准库 + 系统 `openssl` 签名，不引入第三方包。
- 手动默认 `dry_run=true`，只检查一次。保持独立并发组，禁止在 dry run 创建或更新实例、
  写入 Issue、停用工作流或派发正式轮。正式轮共用同一并发组，保持
  `cancel-in-progress: false`，启动前检查工作流仍为 `active`。
- 正式轮只在 `main` 运行。创建、更新、处理就绪通知和停用前，核对当前分支、
  `GITHUB_SHA` 与远端 `main` 一致，工作流仍启用。无法确认时禁止继续执行这些操作。

## 创建与就绪判断

- `HUNT_A1=false` 的正式轮在安全检查通过后，直接向 `/20160918/instances` 提交 AMD 创建请求。
  dry run 保留两个目标的只读容量预检。正式轮 `plan` 仍预检 A1，AMD 创建逻辑不变。
- 历史 `HUNT_A1=true` 模式保持原预检与降档逻辑。仅在 2/12 预检或创建明确无容量时，
  才可同轮降到 1/6。其他错误、超时和普通 5xx 禁止降档。两个机型的错误分别处理。
  `OUT_OF_HOST_CAPACITY` 或 `AVAILABLE` 且数量为 0 表示无容量。新加坡的 `AVAILABLE` 可能
  省略 `availableCount` 或返回 `null`。历史模式预检 403 时正式轮可直接尝试创建。预检不作为就绪证据。
- 创建前复查实例，先保存并验证 `github-actions[bot]` 的开放待核实 Issue，再发起请求。
  同一请求保持稳定的 `opc-retry-token`。未确认写入时禁止下单。不要在公开内容中写入 OCID 或令牌。
- 创建与扩容各自复用固定标题的记录 Issue。请求中、明确无容量或普通 429 时，已有记录只 PATCH
  `body`，不改标题、不关闭或重开、不评论、不另发失败通知。保留配额暂停提醒、跨轮限流记录和成功通知。
- 请求已受理、超时、普通 5xx 或冲突结果不明时，保留待核实标记，禁止重发。本轮有 ID 时按原 ID 复查，跨轮用 ID 的 SHA-256
  摘要核对。旧版无摘要提醒仍应阻止下单。短暂空列表、单次 404 或 `PROVISIONING`
  都不能作为再次创建的依据。重复提醒、停机、多个匹配或 ID 冲突时人工核对。
- AMD 必须唯一，名称与规格均匹配，有有效 ID 且为 `RUNNING` 才发就绪通知。
  就绪通知按实例去重，包含已关闭的通知。成功后自动关闭对应待核实提醒。
  若已有 AMD 就绪通知但清单中缺失原实例，必须人工核实，禁止自动补建。

## A1 扩容与收尾

- 每周期先处理 AMD。创建明确无容量且待核实标记已解除、配额不足且已保存暂停提醒，
  或已就绪且通知和记录处理完毕时，再等 5 秒处理 A1。AMD 有在途请求、结果不明、实例冲突
  或 OCI 限流时禁止发起新扩容。
- `off` 关闭扩容，`plan` 只核实原 A1 和容量，`apply` 才允许更新实例。
  A1 参数错误、待核实、配额暂停或失败时保留 AMD 流程，禁止重复提交或提前停用。
- 原 A1 必须唯一，且匹配原机器人就绪通知。提交更新前复查清单。AMD 缺失时须确认仍无匹配，
  AMD 已就绪时须确认仍为同一台且 ID 与 A1 不同。核实 A1 原可用域、专用区间、
  1/6、运行状态、根区间和 ETag。禁止单独停机、启机或重建。
- 独立机器人记录必须在 PUT 前保存并验证。用原 ID、ETag 和重试令牌，有工作请求则核实匹配的摘要。
  若扩容明确因无容量失败或收到 HTTP 412，先确认原机仍按 1/6 运行，下一周期重查并读取新 ETag。
  同一正式轮内可按周期重试。超时、普通 5xx 和结果不明的冲突仅复查原请求，禁止重发。
- 原 A1 已按 4/24 运行且对应工作请求已成功（如有）后，单独通知扩容成功并关闭扩容记录。
  即使此时 AMD 仍无容量，也要保留 AMD 自动续派。后续使用已有扩容通知核实，不重复提交。
- 两台目标实例均确认运行、ID 不同、对应通知成功且未决记录已处理，才允许自动停用工作流。
  通知或停用失败时重试对应收尾步骤。不得自动更改配额、预算或密钥。
- `off` 下仅用共享清单和旧通知核对两台不同实例均为 `RUNNING`。无法确认 A1 则
  `amd_ready` 保留定时复查。原始 1/6 就绪通知不代表扩容成功。

## 运行与恢复

Kenny 已授权 full access。出问题先自行修复，特别严重时向 Kenny 说明。

排查 [HTTP 500](README.md#收到-http-500-后会不会重复下单) 时，按目标分别核对写请求响应、
分项状态和机器人记录。容量不足的判断统一使用 `hunter/oci.py` 中的 `is_capacity_error`。
禁止仅凭 HTTP 500、`InternalError` 或总体 `no_capacity` 解除待核实状态。
修改重试逻辑时须覆盖明确容量不足可重试、未知 5xx 跨轮不重发和记录写入失败三种情况。

1. 同时检查 [Actions](https://github.com/fanshu-520/oci-a1-hunter/actions/workflows/hunt.yml)
   和 [Issues](https://github.com/fanshu-520/oci-a1-hunter/issues)。核对 `main`、提交 SHA、
   正式轮输入和 `Check capacity and hunt enabled targets` 步骤。排队、dry run 和跳过的步骤
   都不能计作正式轮在运行。
2. 正式轮约 50 分钟，常规等待 120–180 秒。只有明确无容量且复查通过才可[加速](README.md#重试间隔)。
   新轮、出错或限流后重新计数。AMD 首次明确无容量时保持原等待时长。若同次 A1 也明确无容量，
   分两段各等 60–90 秒，中间只额外尝试一次原 A1 扩容。必须重查 AMD 清单、核对同一条已解除
   待核实标记的无容量记录并排除在途请求，保留全部安全检查，不提交 AMD 创建。
   AMD 连续第二次及以后明确无容量时，按[分时重试](README.md#分时重试)在 60–130 秒内调整。只剩 A1 明确无容量时等待 60–90 秒。
   其他失败或结果不明时不加速。遇 HTTP 429 时两个任务一起等待。
   同一 runner 连续限流时指数退避，始终遵守更长的 `Retry-After`。`no_capacity`、`rate_limited`、
   `pending`、`retry` 可续派。确认续派成功还要检查下一轮是否已实际执行。
   [运行摘要说明](README.md#如何读运行摘要)
3. 发现 `hold_failed` 时立即核对 OCI 创建结果和 Issues 读写权限。
   自派发已中断，每小时备份仍可能触发。确认创建已失败或实例已终止、没有在途请求、
   残留卷已计入用量之后，才可手动关闭对应待核实提醒。实例正常就绪时由脚本自动关闭待核实提醒。
4. `QuotaExceeded` 或 `LimitExceeded` 明确拒绝后，复用对应机器人 Issue 暂停并提醒。
   AMD 分项 `quota_paused` 允许 A1 继续，A1 分项 `resize_review` 不影响 AMD。
   核实请求未被受理且配额问题已解决后，手动关闭该提醒，后续检查恢复对应操作。禁止自动提额。
5. AMD 明确无容量时，即使 A1 分项为 `resized`、`resize_plan` 或 `resize_review`，
   总体状态仍为 `no_capacity`，必须保持 AMD 续派。
   总体状态为 `resize_plan`、`resize_review`、`quota_paused` 或 `amd_ready` 时停止续派，保留每小时复查。
   上一轮应续派但超过约 70 分钟无正式轮时，先查上轮摘要、续派步骤和待核实提醒。
   排除重复创建和超额风险后，从 `main` 派发 `dry_run=false` 并确认启动。

## 修改与发布

- 修改 `hunt.py`、`hunter/` 或工作流时，同步更新受影响的测试与文档。在仓库根目录运行
  `make check`，底层运行 `python3 -m unittest discover -b`。覆盖任一目标先完成、限流、关闭扩容、
  历史双机模式及新 runner 接管。涉及工作流时运行 `make actionlint` 并核对续派与分支条件。
- 定时触发和续派会读取 `main`。先将候选提交推到可信分支，手动运行
  `dry_run=true`，核对实际 SHA、`dry_run_ok` 及跳过续派的结果。
  遇到 `dry_run_incomplete` 时先处理原因，再验证。
- 将验证过的版本发布到 `main`，核对远端提交，再手动派发 `dry_run=false`。
  正式轮可能排队，确认新版本的抢机步骤实际执行后才算上线。
- 仅更新文档时也要核对链接和远端提交。旧轮确认 SHA 已变化会以 `retired` 结束且不再续派，须确认新版正式轮已实际执行。

## 沟通规矩

- 一律用简体中文向 Kenny 汇报。
- 每天 18:00（UTC+8）汇报进度，无容量也报；任一台抢到立即通知，
  并发邮件到 Kenny 的邮箱（地址见 Muse 记忆，不写进本仓库）。
- 汇报要说清：A1/AMD 各自状态、链条是否连续、最新一轮编号。
  不要把「已调度」说成「已运行」，不要没验证就说抢到了。

## 抢齐之后（清理清单，缺一不可）

1. 到 OCI 控制台确认两台实例均为 `RUNNING`，私下记录公网 IP。核实两台就绪通知、
   待核实提醒已关闭、工作流已停用，且没有仍在执行的正式轮，再进行密钥清理。
2. 若已启用扩容，核实原 A1 为 4/24、应用可用且无在途工作请求。复核 5/30 过渡配额，
   与 Kenny 确认是否收回余量。若仍在等待扩容，不得提前清理密钥。
3. 首次登录前确认 SSH 入站来源已收紧到 Kenny 的公网 IP `/32`，禁止长期开放 `0.0.0.0/0`。
4. 删除 GitHub Secret `OCI_API_KEY`；删除 OCI 专用用户
   `a1-hunter-bot` 的 API 密钥。
5. 检查 Always Free 用量与账单，确认无超额收费。
6. 停用每小时检查与每日汇报任务；仓库改回 Private 或归档由 Kenny 决定。
7. 若到 2027-01-13 仍未抢齐：向 Kenny 报告并建议轮换 API 密钥或重新评估。
