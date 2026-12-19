# 新加坡 A1 上的抢机服务

迁移基线为 GitHub 主分支 `f2bea59`。交接后由 VPS 独立运行，GitHub 端保留已停用的工作流，
并将仓库变量 `HUNTER_OWNER` 保持为 `vps`。只有精确的 `github` 才能通过备用工作流的正式写入检查。
批准接管之前只允许启动一次性检查。三个运行模式共享同一把进程锁。

## 查看与预检

```bash
sudo systemctl show oci-a1-hunter@run.service -p ActiveState -p UnitFileState
sudo journalctl -u oci-a1-hunter@run.service -n 30 --no-pager
sudo journalctl -u oci-a1-hunter@run.service -p warning --no-pager
```

仅在本机正式服务未运行时，用 `sudo systemctl start oci-a1-hunter@check.service` 执行预检。
用 `sudo journalctl -u oci-a1-hunter@check.service -n 18 --no-pager` 查看结果。
以日志末尾 `dry_run_ok` 和退出码 0 为准。预检会查询 OCI 实例、存储、子网、镜像和容量报告，不会创建或更新实例、写 GitHub 或启停其他工作流。容量报告的 `available` 不保证交付。

每周期向系统日志写一条 `oci_cycle` JSON。按 AMD 与 A1 分列实际请求开始时间、同一目标两次尝试间隔、网络耗时和 HTTP 结果。
`idle_s` 表示距最近一次收到响应的写请求开始已过多少秒。未收到响应的尝试单计，查询、容量预检、创建和扩容分别统计 429。
`telemetry.json` 只保存计时数据，损坏不会解除未决请求。系统日志是本地告警渠道，服务不发送邮件或发布 Issue。

每次遇到限流，SQLite 都保存实际截止时间和连续限流次数。重启后两个目标共同等待剩余时间。
如果 A1 扩容时发生重启，服务会读取原记录并单独告警。存在匹配的工作请求时要确认其成功和原实例已按目标规格运行。
响应不完整的 `unconfirmed` 记录始终需要人工核对，不能依靠一次规格查询自动清除。

## 目录与凭据

- 代码位于 `/opt/oci-a1-hunter`。systemd 模板为 `/etc/systemd/system/oci-a1-hunter@.service`，只使用系统 Python、SQLite、OpenSSL。
- `/etc/oci-a1-hunter` 仅 root 可访问。systemd 用本机密钥保护 `oci.cred` 并将签名凭据和 `user.ocid` 只读提供给隔离的服务用户。请勿把签名密钥、用户标识或包含它们的配置纳入仓库。主机密钥丢失后需重新部署凭据。
- 租户、专用 compartment 与创建 AMD 所用的 SSH 公钥取自原 A1 的 IMDSv2，使用原 A1 的就绪通知 #2 校验身份。当前参数沿用 0 GB 外部存储预留、AMD Micro 单台及原 A1 的 4 核 24 GB 原地扩容目标。如其他区间用量变化，先更新预留量。
- 持久状态位于 `/var/lib/oci-a1-hunter/journal.db`。交接前的预检只导入临时副本。交接后，通知、待核实记录、限流和完成状态保存在本地 SQLite 中，不再写 GitHub Issues，也不需要给 VPS 配置 GitHub 令牌。通过 `journalctl` 查看执行结果。

## 批准后的交接流程

1. 先核实 GitHub 主分支版本、运行参数、历史记录与最新预检。确认可承受 A1 扩容重启及潜在费用。
2. 只停用 `hunt.yml`，让现有轮次退出。将仓库变量 `HUNTER_OWNER` 设为 `vps`。核实没有正在执行或排队的任务，确认 AMD 和 A1 均无未决请求。留存 GitHub 记录和密钥。
3. 经本人批准后，由管理员将已审核的完整基线提交号写入 root 拥有且只有 root 可写的 `/etc/oci-a1-hunter.approved`。未提供时，导入和正式服务均拒绝执行。只读检查无需该文件。
4. 一次性运行 `oci-a1-hunter@import.service`，核查退出码及日志。它会复核仓库版本、工作流停用状态、执行队列和每条机器人记录，并拒绝覆盖现有数据库。再运行一次 `@check` 验证交接数据。
5. 核实后才启用并启动 `oci-a1-hunter@run.service`，检查首轮实际提交和复查记录。正式服务沿用原退避规则和容量不足后的分段等待，每轮约 50 分钟，配额或人工复核状态按小时复查。两项目标确认后自动结束。若在 A1 重启前未收齐响应，保留未决状态并人工核实工作请求。

## 恢复

不要并行启动 GitHub 和 VPS。交接后 VPS 无需 GitHub 凭据，也不轮询仓库变量。回切前先停止并禁用 VPS 正式服务，撤销许可文件，核对数据库、OCI 实际状态与工作请求。先处理两端记录差异，尤其是身份摘要、未决请求、暂停及成功通知。核实后才可将仓库变量设为 `github` 并恢复工作流。不要删除数据库来解除暂停，也不要重跑缺少新保护的旧版作业。
