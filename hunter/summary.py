"""Per-run diagnostics. Keep only counters, timestamps and allowlisted states."""

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, time

from .oci import AMD_SHAPE, SHAPE, is_capacity_error


STATES = {
    "missing", "ready", "pending", "checked", "no_capacity", "waiting", "retry",
    "rate_limited", "resize_plan", "resize_review", "resized", "quota_paused", "conflict",
}
OVERALL = STATES | {"dry_run_ok", "dry_run_incomplete", "hold_failed", "retired",
                    "amd_ready", "a1_ready", "already_exists"}


def _utc(epoch):
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _source(method, path, shape, legacy):
    """Only fixed categories enter the journal. Paths may contain instance IDs."""
    if method == "PUT" and path.startswith("/20160918/instances/"):
        return "a1_resize", "A1"
    if method == "POST" and path == "/20160918/instances":
        if legacy and shape not in (SHAPE, AMD_SHAPE):
            return "unknown_create", None
        return ("a1_create", "A1") if shape == SHAPE else ("amd_create", "AMD")
    if method == "POST" and path == "/20160918/computeCapacityReports":
        return "capacity", None
    return "query", None


@dataclass
class Target:
    submissions: int = 0
    capacity: int = 0
    throttles: int = 0
    pending_checks: int = 0
    pending_since: float | None = None
    last_submission: float | None = None
    latest: str = "未检查"


class Summary:
    def __init__(self, *, legacy: bool = False, state_dir: Path | None = None, readonly: bool = False):
        self.started = monotonic()
        self.legacy = legacy
        self.targets = {"AMD": Target(), "A1": Target()}
        self.cycles = self.retries = self.throttles = 0
        self.warnings: set[str] = set()
        self.file = state_dir / "telemetry.json" if state_dir is not None else None
        self.readonly = readonly
        self.request_start = None
        self.samples = []
        self._schedule = None
        self.checked_until = self.retry_until = 0
        self.times = {"since": time()}
        if self.file is not None:
            try:
                saved = json.loads(self.file.read_bytes())
                keys = {"since", "AMD", "A1", "AMD_attempt", "A1_attempt", "AMD_pending", "A1_pending"}
                if (not isinstance(saved, dict) or not saved.keys() <= keys or "since" not in saved
                        or any(type(t) not in (int, float) or not 0 <= t <= self.times["since"]
                               for t in saved.values())):
                    raise ValueError
                self.times = saved
            except FileNotFoundError:
                pass
            except (OSError, ValueError, RecursionError):
                self._warn("本机计时记录异常，仅重置统计，不更改抢机记录。")

    def start_request(self):
        if self.file is not None:
            self.request_start = (time(), monotonic())

    def schedule(self, wait: int, floor: int, reason: str) -> None:
        """Attach the planned delay to one cycle, independently of actual write intervals."""
        self._schedule = None
        if (type(wait) is int and 0 <= wait <= 10**9 and type(floor) is int and 0 <= floor <= 10**9
                and type(reason) is str
                and reason in {"adaptive", "pressure", "standard", "backoff", "resume", "review"}):
            self._schedule = dict(wait_s=wait, floor_s=floor, reason=reason)

    def observe(self, method: str, path: str, status: int | None, data: object, *, shape: str = "") -> None:
        """Record instance writes only. A capacity report is also a POST."""
        source, name = _source(method, path, shape, self.legacy)
        if self.file is not None:
            start, tick = self.request_start or (time(), monotonic())
            self.request_start = None
            elapsed = max(0, round((monotonic() - tick) * 1000))
            http = int(status) if isinstance(status, int) and 100 <= status <= 599 else None
            self.samples.append((source, name, http, start, elapsed))
        if status == 429:
            self.throttles += 1
        if name is None or status is None:
            return
        target = self.targets[name]
        target.submissions += 1
        target.last_submission = monotonic()
        target.throttles += int(status == 429)
        target.capacity += int(is_capacity_error(status, data, shape=SHAPE if name == "A1" else AMD_SHAPE))

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.add(message)
            print(f"::warning::{message}", flush=True)

    def cycle(self, status: str, lines: list[str]) -> None:
        """Capture each target independently, even when AMD masks an A1 review."""
        schedule, self._schedule = self._schedule, None
        self.cycles += 1
        self.retries += int(status == "retry")
        now = monotonic()
        states = {}
        for line in lines:
            label, _, detail = line.partition("：")
            name = "A1" if label == "A1 扩容" else label
            if name in self.targets:
                value = detail.partition("，")[0]
                if "HTTP 429" in detail:
                    states[name] = "rate_limited"
                elif value == "missing":
                    # A failed launch can leave a trailing pre-launch inventory state.
                    states.setdefault(name, value)
                elif states.get(name) != "rate_limited":
                    states[name] = value if value in STATES else "retry"
            for name in self.targets:
                if line.startswith(f"{name} 实例冲突"):
                    states[name] = "conflict"
            if any(term in line for term in ("记录写入结果", "无法保存待核实", "记录未能关闭")):
                self._warn("未能确认机器人记录，请核对对应 Issue 和 OCI 工作请求。")

        if status in ("resize_review", "quota_paused", "hold_failed") or any(
                s in ("resize_review", "quota_paused", "conflict") for s in states.values()):
            self._warn("有目标需要人工核实。请查看分项状态、实例清单及机器人记录。")
        for name, value in states.items():
            target = self.targets[name]
            target.latest = value
            if value == "pending":
                target.pending_checks += 1
                if target.pending_since is None:
                    target.pending_since = now
                if now - target.pending_since >= 600:
                    self._warn(f"{name} 在本轮待核实已达 10 分钟，请检查实例及工作请求。")
            elif value not in ("rate_limited", "retry"):
                target.pending_since = None
        if self.file is not None:
            # All log and disk I/O happens after the OCI result has been reconciled.
            try:
                self._local_cycle(status, states, schedule)
            except (OSError, ValueError, OverflowError):
                self._warn("本机计时摘要未能写入，请核查日志及存储空间。")
            finally:
                self.samples.clear()
                self.checked_until = self.retry_until = 0

    def _local_cycle(self, status, states, schedule):
        now = time()
        requests = {}
        targets = {name: {"state": states.get(name, "skipped"), "writes": []} for name in self.targets}
        for source, name, http, start, elapsed in self.samples:
            counts = requests.setdefault(source, dict(count=0, http_429=0, no_response=0, elapsed_ms=0))
            counts["count"] += 1
            counts["http_429"] += int(http == 429)
            counts["no_response"] += int(http is None)
            counts["elapsed_ms"] += elapsed
            if name is None:
                continue
            prior = self.times.get(name + "_attempt")
            interval = None if prior is None or start < prior else round((start - prior) * 1000)
            targets[name]["writes"].append(dict(attempt_utc=_utc(start), elapsed_ms=elapsed,
                                                interval_ms=interval, http=http))
            self.times[name + "_attempt"] = start
            if http is not None:
                self.times[name] = start

        for name, row in targets.items():
            pending = name + "_pending"
            if row["state"] == "pending":
                self.times.setdefault(pending, now)
            elif row["state"] not in ("skipped", "retry", "rate_limited", "resize_review"):
                self.times.pop(pending, None)
            row.update(last_submit_utc=_utc(self.times.get(name)),
                       last_attempt_utc=_utc(self.times.get(name + "_attempt")),
                       idle_s=max(0, int(now - self.times.get(name, self.times["since"]))),
                       pending_s=max(0, int(now - self.times.get(pending, now))))

        result = dict(event="oci_cycle", mode="check" if self.readonly else "run", utc=_utc(now),
                      cycle=self.cycles, status=status if status in OVERALL else "unknown",
                      requests=requests, targets=targets)
        # Keep the original clock precision for comparison with SQLite REAL.
        # The cycle ends after response parsing, so utc + wait_s is not the gate.
        result["first_request_unix"] = self.samples[0][3] if self.samples else None
        for key, value in (("checked_until_unix", self.checked_until), ("retry_until_unix", self.retry_until)):
            if type(value) in (int, float) and 0 < value < 253_402_300_800:
                result[key] = value
        if schedule is not None:
            result["schedule"] = schedule
        # A new shared pause ends OCI traffic. A resumed pause has no samples.
        # Extreme Retry-After values can exceed the optional schedule's limit.
        if "retry_until_unix" in result and self.samples:
            source, _, http = self.samples[-1][:3]
            if http in (429, 503):
                result["backoff"] = dict(source=source, http=http)
        print(json.dumps(result, separators=(",", ":")), flush=True)
        if self.readonly:
            return
        tmp = tempfile.NamedTemporaryFile(dir=self.file.parent, prefix="telemetry.", suffix=".tmp",
                                          mode="w", encoding="ascii", delete=False)
        try:
            with tmp:
                json.dump(self.times, tmp, allow_nan=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self.file)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def render(self) -> str:
        now = monotonic()
        lines = [
            "## 本轮汇总（已脱敏）",
            "",
            f"用时 {int(now - self.started)} 秒，检查 {self.cycles} 次，"
            f"重试状态 {self.retries} 次，OCI 全部请求共遇到 {self.throttles} 次 429。",
            "",
            "| 目标 | 提交 | 明确无容量 | 429 | 其他响应 | 待核实周期 | 距上次提交 | 最近分项 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
        for name, target in self.targets.items():
            other = target.submissions - target.capacity - target.throttles
            age = (f"本轮未提交（{int(now - self.started)} 秒）" if target.last_submission is None
                   else f"{int(now - target.last_submission)} 秒")
            lines.append(f"| {name} | {target.submissions} | {target.capacity} | {target.throttles} "
                         f"| {other} | {target.pending_checks} | {age} | {target.latest} |")
        lines += ["", "表内按收到响应的实例创建和扩容请求计数，预检、查询和未收到响应的请求不计入提交。"]
        lines.extend(f"- ⚠️ {warning}" for warning in sorted(self.warnings))
        return "\n".join(lines)
