# 甲骨文新加坡免费 A1 自动创建（GitHub Actions 加固版）

每 10 分钟检查一次新加坡 `ap-singapore-1` 的 Ampere A1 容量，有货时自动创建一台：

- 规格：`VM.Standard.A1.Flex`，2 OCPU / 12 GB（当前 Always Free A1 额度）
- 镜像：Canonical Ubuntu 24.04 ARM64（自动选最新平台镜像）
- 启动盘：50 GB
- 名称：`kenny-a1-sg`，分配公网 IP
- 成功后自动创建 GitHub Issue 通知你，并自动停用定时工作流

## 安全设计

- 仓库必须设为 **Private**，且只有你一个人有写权限；GitHub 账号开启 MFA / Passkey。
- 工作流只有定时和手动两种触发方式，没有 `pull_request` / `pull_request_target`，
  外部代码无法带着 Secrets 运行。
- 唯一用到的 Action 是官方 `actions/checkout`，并锁定到完整 commit SHA。
- 脚本不安装任何第三方 Python 包，只用标准库和系统自带的 `openssl` 做 OCI 请求签名。
- 甲骨文那边使用一个**专用 IAM 用户**，只给它在专用 compartment 里创建实例所需的权限，
  不给管理员、账单和身份管理权限。
- 每次创建前先检查是否已有 A1 实例、现有启动盘总量是否会超过 200 GB，
  避免重复创建和超额。
- 私钥只放在 GitHub Secrets 里，绝不要提交到仓库，也不要发到聊天里。

残余风险：GitHub Secrets 不是零风险。任何能改这个仓库工作流的人，理论上都能让
工作流把密钥带出去；你同时也在信任 GitHub 本身。所以专用用户 + 最小权限 +
抢到后立即删密钥，这三件事不要省。

## 费用

- 甲骨文：规格和启动盘都在 Always Free 额度内时，实例本身不收费。
  前提是账号里没有其他 A1 实例共用额度、块存储总量不超过 200 GB，
  且没有附加付费资源。Pay As You Go 账号超额部分会按量收费，
  所以脚本把规格锁死在 2 OCPU / 12 GB，并做了防重复和启动盘检查；
  创建后仍请到控制台核对 Always Free 用量和账单。
- GitHub Actions：私有仓库使用 `ubuntu-slim` 小型运行器，每 10 分钟跑一次，
  每次约 1 分钟。按当前价格估算约每月 4,320 分钟、约 8.64 美元，
  在 GitHub Free 每月 12 美元的包含额度内（价格以 GitHub 账单页为准）。
  如果改成每 5 分钟，约每月 17.28 美元，会超出免费额度；
  账号没有付款方式时，额度用完后工作流会停跑。
- GitHub 定时任务可能延迟或被丢弃，容量也可能在两次检查之间被抢完，
  所以这套方案提高的是概率，不保证一定抢到。

## Pay As You Go 账号额外保护（重要）

PAYG 账号的容量和限额通常比纯免费账号宽松，抢到的概率更高，
但超出 Always Free 额度的用量会真实收费。脚本的规格已经锁死，
建议你再加两层保护：

1. **预算告警（软提醒）**：Billing & Cost Management → Budgets → Create Budget，
   月预算金额填 `1`（账号币种），范围选根 compartment；
   再加两条告警规则：Actual Spend 和 Forecast Spend，
   阈值都设为预算的 1%，收件人填你的邮箱。
   预算只是发邮件提醒，不会阻止消费，也不是实时拦截。
2. **Compartment 配额（硬上限）**：Governance & Administration →
   Quotas，在根 compartment 新建配额策略，把专用 compartment 的
   A1 和块存储锁在免费额度内：

```text
set compute-core quota standard-a1-core-count to 2 in compartment a1-hunter
set compute-core quota standard-a1-core-regional-count to 2 in compartment a1-hunter
set compute-memory quota standard-a1-memory-count to 12 in compartment a1-hunter
set compute-memory quota standard-a1-memory-regional-count to 12 in compartment a1-hunter
set block-storage quota total-storage-gb to 200 in compartment a1-hunter
```

配额名称以控制台 Quotas 页面的可用配额列表为准；如果某条语句被拒绝，
先核对名称，不要为了省事把配额开大。配额只限制 `a1-hunter` compartment，
账号里其他 compartment 的资源不在保护范围内，所以创建前仍要确认
整个账号没有其他 A1 实例在共用免费额度。

## 配置步骤

### 1. 在甲骨文建专用 compartment 和网络

1. 登录甲骨文控制台，确认右上角区域是 **Singapore（ap-singapore-1）**，
   且这是账号的主区域（Home Region）。Always Free 实例只能在主区域创建。
2. Identity & Security → Compartments，新建 compartment，名字用 `a1-hunter`。
   记下它的 OCID。
3. Networking → Virtual Cloud Networks，切换到 `a1-hunter` compartment，
   用 VCN 向导（Start VCN Wizard → Create VCN with Internet Connectivity）
   建一个带公网子网的 VCN。
4. 打开公网子网的安全列表（Security List），把 SSH（22 端口）的来源
   从 `0.0.0.0/0` 改成你自己的公网 IP `/32`。IP 会变的话，登录前再改。

> 如果你已经有现成的 VCN / 公网子网，也可以不建新的：
> 把 `OCI_COMPARTMENT_OCID` 设为实例要放的 compartment，
> 把公网子网 OCID 填到 `OCI_SUBNET_OCID`，并按实际 compartment 名字改下面的策略。
> 但专用 compartment 隔离更干净，推荐按上面做。

### 2. 建专用 IAM 用户、组和策略

在 Identity & Security → Domains → Default domain（老账号在 Identity 下）：

1. 新建组 `a1-hunters`。
2. 新建用户 `a1-hunter-bot`，加入 `a1-hunters` 组。
   这个用户只用来跑脚本，不要给它控制台管理员权限。
3. Identity & Security → Policies，在根 compartment 新建策略，
   把下面语句整段粘贴进去（compartment 名字不同就改名字）：

```text
Allow group a1-hunters to manage instance-family in compartment a1-hunter
Allow group a1-hunters to use volume-family in compartment a1-hunter
Allow group a1-hunters to use virtual-network-family in compartment a1-hunter
Allow group a1-hunters to read app-catalog-listing in tenancy
Allow group a1-hunters to manage compute-capacity-reports in tenancy
Allow group a1-hunters to inspect compartments in tenancy
Allow group a1-hunters to inspect instance-family in tenancy
```

说明：`manage compute-capacity-reports` 名字看起来大，但它只对应
“创建容量报告”这一个只读性质的接口；`inspect instance-family in tenancy`
是让脚本能检查根 compartment 是否已有 A1，避免共用额度超额。

4. 打开用户 `a1-hunter-bot` 的详情，Resources → API Keys → Add API Key →
   Generate API Key Pair，下载私钥 `.pem` 文件并妥善保存，
   然后点 Add。页面会给出配置预览，里面有 `user`、`fingerprint`、
   `tenancy`、`region` 四个值，后面填 Secrets 要用。

### 3. 准备 SSH 公钥

在你自己的电脑上生成一对 SSH 密钥（已有可跳过）：

```bash
ssh-keygen -t ed25519 -f ~/.ssh/oci_a1 -C "oci-a1-sg"
cat ~/.ssh/oci_a1.pub
```

把输出的那一行公钥填到 GitHub Secret `OCI_SSH_PUBLIC_KEY`。
私钥 `~/.ssh/oci_a1` 留在你电脑上，不要上传到任何地方。

### 4. 建 GitHub 私有仓库并上传文件

1. 在 GitHub 新建仓库，选 **Private**，不要勾选初始化 README。
2. 把本文件夹里的全部文件上传到仓库根目录，包括隐藏的 `.github` 文件夹。
   网页上传容易漏掉 `.github`，更稳妥的是用 git：

```bash
cd oci-a1-hunter
git init
git add .
git commit -m "OCI A1 hunter"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

3. 定时工作流只在默认分支上运行，确保 `hunt.yml` 在 `main` 分支。

### 5. 填 GitHub Secrets

仓库 → Settings → Secrets and variables → Actions → New repository secret，
逐个添加：

| Secret | 必填 | 内容 |
| --- | --- | --- |
| `OCI_TENANCY_OCID` | 是 | 配置预览里的 `tenancy` |
| `OCI_USER_OCID` | 是 | 配置预览里的 `user`（专用用户） |
| `OCI_FINGERPRINT` | 是 | 配置预览里的 `fingerprint` |
| `OCI_PRIVATE_KEY_PEM` | 是 | 下载的 `.pem` 私钥全文，含 BEGIN/END 行 |
| `OCI_COMPARTMENT_OCID` | 是 | `a1-hunter` compartment 的 OCID |
| `OCI_SSH_PUBLIC_KEY` | 是 | 上一步的 SSH 公钥（一行） |
| `OCI_SUBNET_OCID` | 否 | 多个公网子网时指定用哪个；只有一个可不填 |
| `OCI_IMAGE_OCID` | 否 | 指定镜像时填；不填则自动选最新 Ubuntu 24.04 ARM |
| `OCI_AVAILABILITY_DOMAIN` | 否 | 一般不填，脚本自动查询 |

### 6. 先手动 Dry Run，再启用

1. 仓库 → Actions → OCI A1 Hunter (Singapore) → Run workflow，
   `dry_run` 保持 `true`，运行。
2. 打开这次运行的日志，确认鉴权、可用域、子网、镜像都正常，
   容量报告显示 `OUT_OF_HOST_CAPACITY` 是正常情况，说明还没放量。
3. Dry run 通过后，什么都不用做：定时任务会每 10 分钟自动检查，
   有货时直接创建。想立刻试一次，也可以手动运行并把 `dry_run` 改为 `false`。

### 7. 抢到之后立刻做

脚本成功后会创建 GitHub Issue 并停用定时工作流，你会收到邮件通知。
然后请立即：

1. 删除 GitHub Secret `OCI_PRIVATE_KEY_PEM`（其余 Secrets 也可一并删）。
2. 到甲骨文控制台删除用户 `a1-hunter-bot` 的 API 密钥。
3. SSH 登录验证：`ssh -i ~/.ssh/oci_a1 ubuntu@<公网IP>`。
4. 到 Billing / Cost Analysis 核对用量，确认在 Always Free 额度内。
5. 给系统打补丁，确认 SSH 来源 IP 限制仍然有效。

注意：Always Free 闲置实例可能被甲骨文回收，重要数据请另行备份；
如果长期不用又怕回收，可以考虑升级 Pay As You Go，但那会改变收费规则，
请先想清楚再决定，不要用假负载去骗闲置检测。

如果 30 天还没抢到，建议轮换一次 API 密钥（删旧建新、更新 Secret），
或者停下来重新评估是否继续。

## 常见报错

| 日志 | 含义 | 处理 |
| --- | --- | --- |
| 容量报告 `OUT_OF_HOST_CAPACITY` | 还没放量 | 正常，继续等 |
| 创建时 `Out of host capacity` | 容量被别人抢先 | 正常，下次继续 |
| `NotAuthorizedOrNotFound` | 权限或资源归属问题 | 检查策略语句、compartment 名字、子网是否在目标 compartment |
| `LimitExceeded` | 服务限额不足 | 到控制台 Limits 查看 A1 限额；免费账号限额可能为 0，需要申请或升级 |
| 鉴权失败 / 401 | 密钥不匹配 | 检查 user OCID、fingerprint、私钥是否为同一把 |
| 多个公网子网无法判断 | 自动选择不唯一 | 把选定的子网 OCID 填到 `OCI_SUBNET_OCID` |
| 找不到 ARM 镜像 | 镜像版本不对 | 检查工作流里的系统版本，或填 `OCI_IMAGE_OCID` |
| GitHub 额度用完停跑 | 私有仓库分钟数耗尽 | 等下个账期，或降低频率，或加付款方式 |

## 本地测试

```bash
python3 -m unittest -v test_hunt.py
```

测试覆盖签名、容量判断、防重复、子网/镜像选择和完整的模拟运行流程，
不需要真实甲骨文账号。
