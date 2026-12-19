"""Resize the original A1 in place after the AMD check, never replace it."""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

from .github import bot_issue, find_marker
from .oci import (
    AMD_SHAPE, DISPLAY_NAME, IAAS_HOST, SHAPE, Config, HuntError, OciClient,
    capacity_report, check_root_a1, classify, describe_error, existing_a1, existing_amd,
    inventory, is_capacity_error, is_quota_error, throttled,
)

SOURCE = (1, 6)
TARGET = (4, 24)
# Escalate unconfirmed submissions for review. This never authorizes replay.
REVIEW_AFTER = 50 * 60
MARKER = "<!-- oci-a1-hunter:resize-4x24:"
RECORD = re.compile(re.escape(MARKER) +
                    r"([a-f0-9]{64}):(pending|rejected|idle|quota):([0-9]{1,12}):(-|unconfirmed|[a-f0-9]{64}) -->")


def mode() -> str:
    value = os.getenv("A1_RESIZE_MODE", "plan").strip().lower()
    return value if value in {"apply", "plan", "off"} else "invalid"


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Record:
    number: int
    instance: str
    state: str
    timestamp: int
    work: str = "-"


def read_record(issues: list[dict]) -> Record | None:
    """Reuse the bot issue list, keeping resize records separate from launch holds."""
    record = None
    for issue in issues:
        body = issue.get("body") or ""
        if not bot_issue(issue) or MARKER not in body:
            continue
        match = RECORD.search(body)
        if not match or record or body.count(MARKER) != 1:
            raise HuntError("A1 扩容记录重复或损坏，暂停写入并核实")
        record = Record(issue["number"], match[1], match[2], int(match[3]), match[4])
    return record


def success_marker(instance_id: str) -> str:
    return f"<!-- oci-a1-hunter:resized-4x24:{digest(instance_id)} -->"


@dataclass
class Journal:
    api: Callable
    path: str
    record: Record | None

    def save(self, instance_id: str, state: str, work: str = "-", *, reason: str = "") -> None:
        """A verified pending record must exist before UpdateInstance is sent."""
        key = digest(instance_id)
        now = int(time.time())
        title = "A1 原地扩容记录"
        if state == "quota":
            title = "A1 扩容因配额或服务限制暂停"
            note = "请检查 OCI 配额与服务限制，核实原机和在途请求。解决后关闭本提醒即可恢复。"
        elif state == "rejected":
            note = "请保留记录，脚本将在退避后核对原 A1 规格与状态。"
        elif state == "pending":
            note = ("请勿关闭。脚本会复查原实例。若长时间未完成，请核对 OCI 工作请求、"
                    "运行状态和实际规格。确认没有在途操作后再按 README 处理。")
        else:
            note = reason + "已核实原实例仍按 1 OCPU / 6 GB 运行。"
        marker = f"{MARKER}{key}:{state}:{now}:{work} -->"
        payload = {"title": title, "body": f"{note}\n\n{marker}"}
        if self.record:
            changes = payload if state == "quota" else {"body": payload["body"]}
            code, issue = self.api("PATCH", f"{self.path}/{self.record.number}", changes)
            expected = 200
        else:
            code, issue = self.api("POST", self.path, payload)
            expected = 201
        if (code != expected or not isinstance(issue, dict) or issue.get("state") != "open"
                or not bot_issue(issue) or not issue.get("number") or marker not in (issue.get("body") or "")
                or (self.record and issue["number"] != self.record.number)):
            raise HuntError("无法确认 A1 扩容记录写入结果，暂停提交并核实")
        self.record = Record(issue["number"], key, state, now, work)

    def finish(self, instance_id: str, *, amd_ready: bool) -> None:
        marker = success_marker(instance_id)
        if not find_marker(self.api, self.path, marker):
            note = ("AMD 已就绪，确认工作流停用后按 README 收尾。" if amd_ready else
                    "仍在等待 AMD，工作流会继续抢机，请保留 API 密钥。")
            payload = {
                "title": f"新加坡 A1 已达到 4 OCPU / 24 GB：{DISPLAY_NAME}",
                "body": f"`{DISPLAY_NAME}` · `{SHAPE}` · 4 OCPU / 24 GB · `RUNNING`\n\n"
                        f"请核对应用、账单和区间配额。{note}\n\n{marker}",
            }
            if self.api("POST", self.path, payload)[0] != 201:
                raise HuntError("A1 扩容成功通知未确认，将重试通知")
        if self.record:
            code, issue = self.api("PATCH", f"{self.path}/{self.record.number}", {"state": "closed"})
            if code != 200 or not isinstance(issue, dict) or issue.get("state") != "closed":
                raise HuntError("A1 扩容记录未能关闭")
            self.record = None


def header(headers: dict, name: str) -> str:
    return next((value for key, value in headers.items() if key.lower() == name), "")


def size(instance: dict) -> tuple:
    config = instance.get("shapeConfig")
    if not isinstance(config, dict):
        return ()
    values = config.get("ocpus"), config.get("memoryInGBs")
    return values if all(type(value) in (int, float) for value in values) else ()


def instance_path(instance_id: str) -> str:
    return "/20160918/instances/" + quote(instance_id, safe="")


def get_original(client: OciClient, cfg: Config, instance_id: str) -> tuple[dict, str]:
    status, data, headers = client.request("GET", IAAS_HOST, instance_path(instance_id))
    if status == 429:
        throttled(client, headers)
    if status != 200 or not isinstance(data, dict):
        raise HuntError(f"无法读取 A1 原实例：{describe_error(status, data)}")
    if (data.get("id") != instance_id or data.get("shape") != SHAPE
            or data.get("compartmentId") != cfg.compartment_ocid or data.get("displayName") != DISPLAY_NAME):
        raise HuntError("A1 实例身份或区间发生变化，禁止更新")
    return data, header(headers, "etag")


def work_status(client: OciClient, cfg: Config, instance_id: str, work: str) -> str:
    """Only a matching, definitively failed operation can release a pending request."""
    requests = client.list_all(IAAS_HOST, "/20160918/workRequests",
                               {"compartmentId": cfg.compartment_ocid, "resourceId": instance_id})
    for item in requests:
        work_id = item.get("id")
        if not isinstance(work_id, str) or digest(work_id) != work:
            continue
        if item.get("status") == "FAILED":
            path = "/20160918/workRequests/" + quote(work_id, safe="") + "/errors"
            errors = client.list_all(IAAS_HOST, path)
            if any(is_quota_error(None, error) for error in errors):
                return "QUOTA"
            if errors and all(is_capacity_error(None, error) for error in errors):
                return "NO_CAPACITY"
            return "FAILED"
        # Only classify rejection causes from the errors of a failed operation.
        status = item.get("status")
        return status if status in ("SUCCEEDED", "CANCELED") else "UNKNOWN"
    return "UNKNOWN"


def snapshot_matches(client: OciClient, cfg: Config, a1_id: str, amd_id: str | None, expected: tuple) -> bool:
    """An absent AMD must still be absent. A ready one must still be the same instance."""
    current = inventory(client, cfg)
    a1, amd = existing_a1(current), existing_amd(current)
    amd_unchanged = not amd if amd_id is None else (
        classify(amd, AMD_SHAPE) == "ready" and amd[0]["id"] == amd_id
    )
    return (amd_unchanged and len(a1) == 1 and a1[0]["id"] == a1_id and a1_id != amd_id
            and a1[0]["shape"] == SHAPE and a1[0]["displayName"] == DISPLAY_NAME
            and a1[0].get("lifecycleState") == "RUNNING" and size(a1[0]) == expected)


def step(client: OciClient, cfg: Config, instance_id: str, amd_id: str | None, *,
         journal: Journal, guard: Callable, dry_run: bool, precheck: bool,
         already_notified: bool) -> tuple[str, str]:
    """Observe an existing update or submit one conditional PUT per check."""
    record = journal.record
    write = mode() == "apply" and not dry_run
    if record and record.instance != digest(instance_id):
        return "resize_review", "扩容记录与原 A1 不匹配，请人工核实"
    original, etag = get_original(client, cfg, instance_id)
    state = original.get("lifecycleState")
    if state in {"STARTING", "STOPPING", "MOVING", "UPDATING", "PROVISIONING", "REBOOTING"}:
        return "pending", "原实例正在变更，仅复查"
    if state != "RUNNING":
        return "resize_review", "原 A1 未运行，不自动启停，请核实 OCI 实例状态"
    if record and record.work == "unconfirmed":
        if size(original) == TARGET or time.time() - record.timestamp >= REVIEW_AFTER:
            return "resize_review", "扩容响应记录不完整，请核实工作请求后再收尾"
        return "pending", "扩容响应记录不完整，保留原记录并复查"
    if record and record.work != "-":
        try:
            work = work_status(client, cfg, instance_id, record.work)
        except HuntError:
            if client.retry_after:
                raise
            return "resize_review", "无法核实扩容工作请求，请检查读取权限和 OCI 控制台"
        if work == "QUOTA":
            if write and size(original) == SOURCE:
                guard()
                journal.save(instance_id, "quota")
            return "resize_review", "扩容工作请求因配额或服务限制失败，请核实原机和工作请求"
        if work == "NO_CAPACITY" and size(original) == SOURCE and write:
            guard()
            journal.save(instance_id, "idle", reason="工作请求因容量不足失败。")
            return "no_capacity", "工作请求因容量不足失败，已核实原实例仍按 1/6 运行"
        if work in {"FAILED", "CANCELED", "NO_CAPACITY"}:
            return "resize_review", "扩容工作请求失败或取消，请核实实例和工作请求"
        if work != "SUCCEEDED":
            if time.time() - record.timestamp >= REVIEW_AFTER:
                return "resize_review", "扩容工作请求尚未确认成功，请核实 OCI 状态"
            return "pending", "等待原扩容工作请求成功，不重复提交"
    if size(original) == TARGET:
        if not snapshot_matches(client, cfg, instance_id, amd_id, TARGET):
            return "pending", "等待实例清单与 4/24 运行状态一致"
        if not write:
            return "resize_plan", "A1 已按 4/24 运行，只读检查不执行收尾"
        guard()
        journal.finish(instance_id, amd_ready=amd_id is not None)
        return "resized", "已复查原 A1 为 4 OCPU / 24 GB 且 RUNNING，扩容通知已确认"
    if already_notified:
        return "resize_review", "原实例与此前扩容成功记录不符，禁止再次提交"
    if size(original) != SOURCE:
        return "resize_review", "原 A1 未处于约定的 1/6 或 4/24 规格，禁止更新"
    if record and record.state == "quota":
        return "resize_review", "A1 扩容因配额或服务限制暂停，请核实对应提醒"
    if record and record.state == "rejected":
        if write:
            guard()
            journal.save(instance_id, "idle")
        return "retry", "上次请求被拒绝，已复查原实例仍为 1/6"
    if record and record.state == "pending":
        if time.time() - record.timestamp >= REVIEW_AFTER:
            return "resize_review", "原请求仍未核实，请检查 OCI 工作请求及原实例，不自动重发"
        return "pending", "原请求待核实，仅复查，不重复扩容"
    ad = original.get("availabilityDomain")
    if not ad or not etag or etag == "*":
        return "resize_review", "必须确认原可用域和有效 ETag"
    check_root_a1(client, cfg)
    target = {"ocpus": TARGET[0], "memoryInGBs": TARGET[1]}
    if not write:
        if not precheck:
            return "resize_review", "只读检查需要启用容量预检"
        availability = capacity_report(client, cfg, ad, SHAPE, target)
        print(f"A1 4/24 容量预检：{availability}")
        return "resize_plan", f"扩容只读预检 4/24：{availability}，未提交更新"

    # Re-read both targets immediately before committing this single change.
    if not snapshot_matches(client, cfg, instance_id, amd_id, SOURCE):
        return "resize_review", "提交前实例清单已变化，取消本次扩容"
    guard()
    # A runner can die after a PUT but before recording its work request.
    # Do not infer that a missing response record means no work request existed.
    journal.save(instance_id, "pending", "unconfirmed")
    body = {"shape": SHAPE, "shapeConfig": target}
    # A confirmed rejection ends the previous operation, even with an unchanged ETag.
    # A pending operation (including a lost response) never reaches this branch.
    token = secrets.token_hex(32)
    try:
        code, data, headers = client.request(
            "PUT", IAAS_HOST, instance_path(instance_id), body=body,
            extra_headers={"if-match": etag, "opc-retry-token": token},
        )
    except (HuntError, OSError, http.client.HTTPException):
        # Keep the original unconfirmed marker, including its timestamp.
        return "pending", "扩容响应丢失，保留记录并核实原实例"
    print(f"A1 直接扩容：{describe_error(code, data)}")
    work_id = header(headers, "opc-work-request-id")
    if 200 <= code < 300:
        journal.save(instance_id, "pending", digest(work_id) if work_id else "-")
        return "pending", "扩容请求已受理，等待原实例按 4/24 运行"
    if work_id:
        # An error carrying a work ID is not a definitive synchronous rejection.
        try:
            journal.save(instance_id, "pending", digest(work_id))
        finally:
            if code == 429:
                throttled(client, headers)
        return "pending", "扩容响应附带工作请求，等待核实，不自动重发"
    if is_quota_error(code, data):
        journal.save(instance_id, "quota")
        return "resize_review", "A1 扩容因配额或服务限制暂停，请核实对应提醒"
    if is_capacity_error(code, data) or code in (412, 429):
        # A throttled response must not trigger another immediate OCI call.
        if code == 429:
            try:
                journal.save(instance_id, "rejected")
            finally:
                throttled(client, headers)
        # If readback fails, the next check must re-read 1/6 before release.
        try:
            after, _ = get_original(client, cfg, instance_id)
        except HuntError:
            journal.save(instance_id, "rejected")
            raise
        if after.get("lifecycleState") == "RUNNING" and size(after) == SOURCE:
            reason = "更新条件变化（HTTP 412）。" if code == 412 else "OCI 返回主机容量不足。"
            journal.save(instance_id, "idle", reason=reason)
            if code == 412:
                return "retry", "更新条件已变化，原 A1 仍按 1/6 运行，下次重新读取 ETag"
            return "no_capacity", "扩容无容量，已复查原 A1 仍按 1/6 运行"
        journal.save(instance_id, "rejected")
        return "pending", "本次更新被拒绝，等待核实原实例规格和状态"
    # An ambiguous response without a work ID cannot confirm the absence of
    # work. Only a successful response above may record "-" for that case.
    if code == 409:
        return "pending", "扩容操作冲突，保留记录并复查原实例，不自动重发"
    return "pending", f"扩容结果待核实（{describe_error(code, data)}），不自动重发"
