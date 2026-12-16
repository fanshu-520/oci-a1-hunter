# AGENTS.md — oci-a1-hunter 规矩

本仓库是 Kenny 的新加坡甲骨文（OCI）免费机自动抢机项目。任何 agent（或人）
改这个仓库、跑这个工作流之前，先读完本文件。规矩与代码冲突时，先停下来
向 Kenny 说明，不要自行放宽规矩。

## 目标（不要扩大）

在 Kenny 的 OCI 账号主区域 `ap-singapore-1`（Pay As You Go）抢两台
Always Free 机器，各抢 1 台：

| 机器 | 规格 | 实例名 | 备注 |
| --- | --- | --- | --- |
| A1（ARM） | `VM.Standard.A1.Flex`，先试 2 OCPU/12 GB，无容量同轮降级试 1 OCPU/6 GB | `kenny-a1-sg` | 降级抢到后，后续在容量允许时扩容到 2/12 |
| AMD（x86） | `VM.Standard.E2.1.Micro`，1/8 OCPU/1 GB | `kenny-amd-sg` | 免费额度最多 2 台，Kenny 只抢 1 台，不要自作主张加第二台 |

系统均为 Canonical Ubuntu 24.04（A1 用 aarch64 镜像，AMD 用 x86 镜像），
启动盘各 50 GB，分配公网 IP，SSH 公钥来自 Secret `OCI_SSH_PUBLIC_KEY`。

## 硬性上限（PAYG 账号，超了真扣钱）

- A1 总量不得超过 2 OCPU / 12 GB。旧教程的 4 OCPU/24 GB 已超出当前
  Always Free 额度（1,500 OCPU 小时 + 9,000 GB 小时/月），禁止照抄。
- AMD 只建 1 台 `VM.Standard.E2.1.Micro`，不建其他任何 AMD/付费规格。
- 启动卷和普通块卷合计不得超过 200 GB Always Free 块存储额度（两台各 50 GB）。
  其他区间如有用量，请在仓库变量 `HUNT_RESERVED_STORAGE_GBS` 里预留。
- 不创建目标之外的任何云资源（数据库、负载均衡、额外卷、预留 IP 等）。
- OCI 侧已有保护，不要删除或放宽：配额策略 `a1-hunter-quota`
  （A1 上限 2 核/12 GB、存储 200 GB，作用于 compartment `a1-hunter`）
  和预算告警 `a1-hunter-budget`（每月 1 单位、1% 阈值告警）。
- 创建前必须先查已有实例：同规格或同名实例已存在就绝不重复创建。

## 密钥与隐私（本仓库是 Public）

- OCI API 私钥只存在 GitHub Secret `OCI_API_KEY` 里，由 Kenny 本人填入。
  任何 agent 不得索要、查看、打印、提交或转存私钥，也不得让 Kenny 把
  私钥发到聊天或文件里。
- 日志、Issue、摘要、提交信息里禁止出现：私钥、Authorization 头、
  实例公网 IP（成功通知只写实例名/规格/状态，IP 到控制台看）。
- 其余 Secrets：`OCI_TENANCY_OCID`、`OCI_USER_OCID`、
  `OCI_COMPARTMENT_OCID`、`OCI_FINGERPRINT`、`OCI_SSH_PUBLIC_KEY`。
  不要新增需要 Kenny 手工填的 Secret，除非没有别的办法且已向他说明。
- 专用 IAM 用户 `a1-hunter-bot`（组 `a1-hunters`）权限只限
  compartment `a1-hunter` 内的实例/卷/网络使用等最小集合，
  不要给它管理员权限或控制台密码。

## 工作流安全（不要削弱）

- 触发方式只有 `schedule`（每小时备份）和 `workflow_dispatch`，
  以及无容量轮次结束时的自触发。禁止加入 `pull_request` /
  `pull_request_target` 等会让外部代码带着 Secrets 运行的触发。
- 唯一第三方 Action 是官方 `actions/checkout`，必须锁定完整 commit SHA，
  且 `persist-credentials: false`。新增 Action 需 Kenny 同意并同样锁 SHA。
- 权限保持最小：`contents: read`、`issues: write`、`actions: write`。
- `hunt.py` 只用 Python 标准库 + 系统 `openssl` 签名，不引入第三方包。
- 手动运行默认 `dry_run=true`（只检查不创建）；正式抢机靠自触发链条
  （每轮内部每 2 分钟重试约 50 分钟，无容量/限流时自动派发下一轮）。

## 运行与改动规矩

- Kenny 已授权 full access：出问题先自行修复，特别严重才找他。
  但「没抢到」不等于「在跑」——检查进度必须同时确认 Issue 和
  Actions 确实有运行在进行；链条断了（超过约 70 分钟无运行）先重启链条。
- 改 `hunt.py` 后：先本地跑 `python3 -m unittest discover -b` 全过，
  行为变化同步更新测试；推送后先跑一轮 dry run 验证，
  再手动派发 `dry_run=false` 的正式轮（正式轮串行排队，dry run 单独执行），
  确认新轮在跑才算改完。
- `no_capacity` / `rate_limited` / `pending` / `retry` 触发下一轮。
  创建待核实期间保留机器人提醒。任一台确认运行后建 Issue 通知，另一台继续抢。
  只有两个不同的目标实例均为 RUNNING 且通知成功才停用工作流。
  非容量错误要写进运行摘要并保持链条存活，不能让一台的失败拖死另一台。
- 容量报告说 AVAILABLE 不等于能创建成功（新加坡经常报告有量、
  创建时 Out of host capacity），以创建结果为准，不要据此向 Kenny 报喜。

## 沟通规矩

- 一律用简体中文向 Kenny 汇报。
- 每天 18:00（UTC+8）汇报进度，无容量也报；任一台抢到立即通知，
  并发邮件到 Kenny 的邮箱（地址见 Muse 记忆，不写进本仓库）。
- 汇报要说清：A1/AMD 各自状态、链条是否连续、最新一轮编号。
  不要把「已调度」说成「已运行」，不要没验证就说抢到了。

## 抢齐之后（清理清单，缺一不可）

1. 到 OCI 控制台确认两台实例 Running，记下公网 IP。
2. 若 A1 是 1 OCPU/6 GB 降级规格：扩容到 2/12 前先向 Kenny 说明
   扩容需停机、重启同样需要容量、没容量会停着等，挑时机再操作。
3. 把 SSH 入站来源从 `0.0.0.0/0` 收紧到 Kenny 的公网 IP `/32`
   （当前全开是临时状态，不要长期保持）。
4. 删除 GitHub Secret `OCI_API_KEY`；删除 OCI 专用用户
   `a1-hunter-bot` 的 API 密钥。
5. 检查 Always Free 用量与账单，确认无超额收费。
6. 停用每小时检查与每日汇报任务；仓库改回 Private 或归档由 Kenny 决定。
7. 若到 2027-01-13 仍未抢齐：向 Kenny 报告并建议轮换 API 密钥或重新评估。
