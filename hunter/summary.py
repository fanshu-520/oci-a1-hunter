"""Per-run diagnostics. Keep only counters, timestamps and allowlisted states."""

from dataclasses import dataclass
from time import monotonic

from .oci import AMD_SHAPE, SHAPE, is_capacity_error


STATES = {
    "missing", "ready", "pending", "checked", "no_capacity", "waiting", "retry",
    "rate_limited", "resize_plan", "resize_review", "resized", "quota_paused", "conflict",
}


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
    def __init__(self, *, legacy: bool = False):
        self.started = monotonic()
        self.legacy = legacy
        self.targets = {"AMD": Target(), "A1": Target()}
        self.cycles = self.retries = self.throttles = 0
        self.warnings: set[str] = set()

    def observe(self, method: str, path: str, status: int, data: object, *, shape: str = "") -> None:
        """Record instance writes only. A capacity report is also a POST."""
        if status == 429:
            self.throttles += 1
        if method == "PUT" and path.startswith("/20160918/instances/"):
            target = self.targets["A1"]
        elif method == "POST" and path == "/20160918/instances":
            if self.legacy and shape not in (SHAPE, AMD_SHAPE):
                return  # Never attribute an unidentified legacy launch to AMD.
            target = self.targets["A1" if shape == SHAPE else "AMD"]
        else:
            return
        target.submissions += 1
        target.last_submission = monotonic()
        target.throttles += int(status == 429)
        target.capacity += int(is_capacity_error(status, data))

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.add(message)
            print(f"::warning::{message}", flush=True)

    def cycle(self, status: str, lines: list[str]) -> None:
        """Capture each target independently, even when AMD masks an A1 review."""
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
                elif value in STATES and states.get(name) != "rate_limited":
                    states[name] = value
                elif value not in STATES:
                    states[name] = "retry"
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
