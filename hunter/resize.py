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
from .local_journal import LocalJournal
from .oci import (
    AMD_SHAPE, DISPLAY_NAME, IAAS_HOST, SHAPE, Config, HuntError, OciClient, ResolutionError, SigningError,
    TemporaryReadError, capacity_report, check_root_a1, classify, describe_error, existing_a1, existing_amd,
    inventory, is_capacity_error, is_quota_error, note_throttle, throttled,
)

SOURCE = (1, 6)
TARGET = (2, 12)
TARGET_KEY = f"{TARGET[0]}x{TARGET[1]}"
TARGET_SHORT = f"{TARGET[0]}/{TARGET[1]}"
TARGET_LABEL = f"{TARGET[0]} OCPU / {TARGET[1]} GB"
# Escalate unconfirmed submissions for review. This never authorizes replay.
REVIEW_AFTER = 50 * 60
MARKER_PREFIX = "<!-- oci-a1-hunter:resize-"
MARKER = f"{MARKER_PREFIX}{TARGET_KEY}:"
# The VPS journal and the standby workflow may still have a pre-switch record.
RECORD = re.compile(re.escape(MARKER_PREFIX) + rf"({TARGET_KEY}|4x24):" +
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
    target: str = TARGET_KEY


def read_record(issues: list[dict]) -> Record | None:
    """Reuse the bot issue list, keeping resize records separate from launch holds."""
    record = None
    for issue in issues:
        body = issue.get("body") or ""
        if not bot_issue(issue):
            continue
        if not isinstance(body, str):
            raise HuntError("A1 扩容记录正文无效，暂停写入并核实")
        if MARKER_PREFIX not in body:
            continue
        match = RECORD.search(body)
        if (not match or record or body.count(MARKER_PREFIX) != 1
                or type(issue.get("number")) is not int or issue["number"] <= 0):
            raise HuntError("A1 扩容记录重复或损坏，暂停写入并核实")
        target, instance, state, timestamp, work = match.groups()
        if state != "pending" and work != "-":
            raise HuntError("A1 扩容记录状态与工作请求不符，暂停写入并核实")
        record = Record(issue["number"], instance, state, int(timestamp), work, target)
    return record


def success_marker(instance_id: str) -> str:
    return f"<!-- oci-a1-hunter:resized-{TARGET_KEY}:{digest(instance_id)} -->"


@dataclass
class Journal:
    api: Callable
    path: str
    record: Record | None
    durable_rejection: bool = False
    local_store: LocalJournal | None = None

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
        saved = (read_record([issue]) if code == expected and isinstance(issue, dict)
                 and issue.get("state") == "open" else None)
        if (not saved or (self.record and saved.number != self.record.number)
                or saved != Record(saved.number, key, state, now, work)):
            raise HuntError("无法确认 A1 扩容记录写入结果，暂停提交并核实")
        self.record = saved

    def finish(self, instance_id: str, *, amd_ready: bool) -> None:
        marker = success_marker(instance_id)
        if not find_marker(self.api, self.path, marker):
            note = ("AMD 已就绪，确认工作流停用后按 README 收尾。" if amd_ready else
                    "仍在等待 AMD，工作流会继续抢机，请保留 API 密钥。")
            payload = {
                "title": f"新加坡 A1 已达到 {TARGET_LABEL}：{DISPLAY_NAME}",
                "body": f"`{DISPLAY_NAME}` · `{SHAPE}` · {TARGET_LABEL} · `RUNNING`\n\n"
                        f"请核对应用、账单和区间配额。{note}\n\n{marker}",
            }
            code, issue = self.api("POST", self.path, payload)
            confirmed = (code == 201 and isinstance(issue, dict) and bot_issue(issue)
                         and type(issue.get("number")) is int and issue["number"] > 0
                         and issue.get("state") == "open" and isinstance(issue.get("body"), str)
                         and marker in issue["body"])
            # A lost receipt may still have created the notice. Reconcile without replaying it.
            if not confirmed and not find_marker(self.api, self.path, marker):
                raise HuntError("A1 扩容成功通知未确认，将重试通知")
        if self.record:
            code, issue = self.api("PATCH", f"{self.path}/{self.record.number}", {"state": "closed"})
            if (code != 200 or not isinstance(issue, dict) or not bot_issue(issue)
                    or type(issue.get("number")) is not int or issue["number"] != self.record.number
                    or issue.get("state") != "closed"):
                raise HuntError("A1 扩容记录未能关闭")
            self.record = None


def header(headers: dict, name: str) -> str:
    return next((value for key, value in headers.items() if key.lower() == name), "")


def instance_etag(headers: dict) -> str:
    """Keep one opaque version for If-Match. Never turn a wildcard or list into a write."""
    values = [value for key, value in headers.items() if key.lower() == "etag"]
    if len(values) != 1 or not isinstance(values[0], str):
        return ""
    tag = values[0].strip(" \t")
    # A comma inside a quoted entity tag belongs to the tag (RFC 9110 section 8.8.3).
    if re.fullmatch(r'"[!\x23-\x7e\x80-\xff]*"', tag):
        return tag
    # Retain compatibility with single unquoted OCI version values.
    if (tag == "*" or tag.startswith("W/") or not tag.isascii() or not tag.isprintable()
            or any(c in tag for c in ' ",')):
        return ""
    return tag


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
    return data, instance_etag(headers)


def check_work_access(client: OciClient, cfg: Config, instance_id: str, *, store=None) -> None:
    """Probe optional listing separately from recovery by exact work ID."""
    status, data, headers = client.request(
        "GET", IAAS_HOST, "/20160918/workRequests",
        query={"compartmentId": cfg.compartment_ocid, "resourceId": instance_id, "limit": 1},
    )
    if status == 429:
        throttled(client, headers)
    if (store is not None and store.readonly and status == 404 and isinstance(data, dict)
            and data.get("code") == "NotAuthorizedOrNotFound"):
        # Exercise the local, read-only part without inventing a work request
        # or granting a service principal compartment-wide listing access.
        store.lookup_work_id("0" * 64)
        print("A1 工作请求列表不可用（HTTP 404 NotAuthorizedOrNotFound），本机未记录在途请求。"
              "新工作按精确 ID 核验，读取失败保持待核实，禁止重发。")
        return
    if status != 200 or not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise HuntError(f"扩容工作请求只读检查失败（{describe_error(status, data)}），请核实专用区间 WORKREQUEST_INSPECT 权限")
    # This one-row probe cannot disprove in-flight work. It can still detect
    # contradictory or unfinished work and stop the deployment.
    if len(data) > 1 or any(
            not isinstance(row.get("id"), str) or not row["id"].strip()
            or row.get("compartmentId") != cfg.compartment_ocid
            or any(k in row and row[k] != instance_id for k in ("resourceId", "instanceId"))
            or row.get("status") not in ("SUCCEEDED", "FAILED", "CANCELED")
            for row in data):
        raise HuntError("原 A1 的工作请求仍在处理或归属不明，请先核实")
    if store is not None and store.readonly:
        # A readable list does not guarantee the local work ID can be saved.
        store.lookup_work_id("0" * 64)
    print("A1 工作请求列表只读检查通过")


def _updated_instance(resources: object, instance_id: str) -> bool:
    """Only a unique update of the original instance can release the hold."""
    if not isinstance(resources, list):
        return False
    found = False
    for resource in resources:
        if (not isinstance(resource, dict)
                or not all(isinstance(resource.get(key), str) and resource[key].strip()
                           for key in ("entityType", "identifier"))
                or resource.get("actionType") not in ("CREATED", "UPDATED", "DELETED", "RELATED", "IN_PROGRESS")):
            return False
        instance = resource["entityType"].lower() == "instance"
        if instance != (resource["identifier"] == instance_id):
            return False
        if instance:
            if found or resource["actionType"] != "UPDATED":
                return False
            found = True
    return found


def work_status(client: OciClient, cfg: Config, instance_id: str, work: str,
                work_id: str | None = None) -> str:
    """Only a matching, definitively failed operation can release a pending request."""
    if work_id is not None:
        # Never substitute a list entry for a failed or contradictory exact lookup.
        if not isinstance(work_id, str) or not work_id or digest(work_id) != work:
            return "UNKNOWN"
        path = "/20160918/workRequests/" + quote(work_id, safe="")
        code, item, headers = client.request("GET", IAAS_HOST, path)
        if code == 429:
            throttled(client, headers)
        # The transport already applied the longest valid Retry-After to both targets.
        if code == 503:
            raise TemporaryReadError("原扩容工作请求查询暂时不可用（HTTP 503）")
        if code != 200:
            raise HuntError("无法读取原扩容工作请求")
        if not isinstance(item, dict) or item.get("id") != work_id:
            return "UNKNOWN"
    else:
        # Historical journals and standby Actions contain only the digest.
        requests = client.list_all(IAAS_HOST, "/20160918/workRequests",
                                   {"compartmentId": cfg.compartment_ocid, "resourceId": instance_id})
        matches = [item for item in requests if isinstance(item.get("id"), str)
                   and item["id"].strip() and digest(item["id"]) == work]
        if len(matches) != 1:
            return "UNKNOWN"
        item = matches[0]
    # A filtered summary can omit detail fields, but explicit contradictions
    # invalidate both the summary and the full response before any error lookup.
    if (work_id is not None or "compartmentId" in item) and item.get("compartmentId") != cfg.compartment_ocid:
        return "UNKNOWN"
    if any(key in item and item[key] != instance_id for key in ("resourceId", "instanceId")):
        return "UNKNOWN"
    if work_id is not None or "operationType" in item:
        operation = item.get("operationType")
        if not isinstance(operation, str) or not re.fullmatch(r"update[ _-]?instance", operation.strip(), re.I | re.ASCII):
            return "UNKNOWN"
    if (work_id is not None or "resources" in item) and not _updated_instance(item.get("resources"), instance_id):
        return "UNKNOWN"
    status = item.get("status")
    if status == "FAILED":
        path = "/20160918/workRequests/" + quote(item["id"], safe="") + "/errors"
        errors = client.list_all(IAAS_HOST, path)
        if any(is_quota_error(None, error) for error in errors):
            return "QUOTA"
        # WorkRequestError requires a machine-readable code. A message alone
        # cannot authorize another PUT, even if it resembles a capacity error.
        if errors and all(isinstance(error, dict) and isinstance(error.get("code"), str)
                          and error["code"].strip() and isinstance(error.get("message", ""), str)
                          and is_capacity_error(None, error, shape=SHAPE) for error in errors):
            return "NO_CAPACITY"
        return "FAILED"
    # Only classify rejection causes from the errors of a failed operation.
    return status if status in ("SUCCEEDED", "CANCELED") else "UNKNOWN"


def snapshot_matches(client: OciClient, cfg: Config, a1_id: str, amd_id: str | None,
                     expected: tuple, ad: str, on_amd_change: Callable[[list[dict]], None] | None = None) -> bool:
    """An absent AMD must still be absent. A ready one must still be the same instance."""
    current = inventory(client, cfg)
    a1, amd = existing_a1(current), existing_amd(current)
    amd_unchanged = not amd if amd_id is None else (
        classify(amd, AMD_SHAPE) == "ready" and amd[0]["id"] == amd_id
    )
    # This may be the only list that shows a newly appeared AMD. Retain that
    # evidence before returning, including on the final completion check.
    if amd and not amd_unchanged and on_amd_change is not None:
        on_amd_change(amd)
    return (amd_unchanged and len(a1) == 1 and a1[0]["id"] == a1_id and a1_id != amd_id
            and a1[0]["shape"] == SHAPE and a1[0]["displayName"] == DISPLAY_NAME
            and a1[0].get("availabilityDomain") == ad and a1[0].get("compartmentId") == cfg.compartment_ocid
            and a1[0].get("lifecycleState") == "RUNNING" and size(a1[0]) == expected)


def step(client: OciClient, cfg: Config, instance_id: str, amd_id: str | None, *,
         journal: Journal, guard: Callable, dry_run: bool, precheck: bool,
         already_notified: bool, on_amd_change: Callable[[list[dict]], None] | None = None,
         check_snapshot: dict | None = None) -> tuple[str, str]:
    """Observe an existing update or submit one conditional PUT per check."""
    record = journal.record
    write = mode() == "apply" and not dry_run
    if record and record.instance != digest(instance_id):
        return "resize_review", "扩容记录与原 A1 不匹配，请人工核实"
    if record and record.target != TARGET_KEY and (record.state != "idle" or record.work != "-"):
        return "resize_review", "旧目标扩容记录尚未确认空闲，请先核实原机和工作请求"
    original, etag = get_original(client, cfg, instance_id)
    if check_snapshot is not None and (
            size(check_snapshot) != size(original)
            or any(check_snapshot.get(k) != original.get(k)
                   for k in ("lifecycleState", "availabilityDomain", "compartmentId"))):
        return "resize_review", "原 A1 清单与实例详情不一致，请核实规格、状态、可用域和区间后重新预检"
    state = original.get("lifecycleState")
    if state in {"STARTING", "STOPPING", "MOVING", "UPDATING", "PROVISIONING", "REBOOTING"}:
        return "pending", "原实例正在变更，仅复查"
    if state != "RUNNING":
        return "resize_review", "原 A1 未运行，不自动启停，请核实 OCI 实例状态"
    ad = original.get("availabilityDomain")
    if not isinstance(ad, str) or not ad.strip():
        return "resize_review", "无法确认原 A1 的可用域"
    if record and record.work == "unconfirmed":
        if size(original) == TARGET or time.time() - record.timestamp >= REVIEW_AFTER:
            return "resize_review", "扩容响应记录不完整，请核实工作请求后再收尾"
        return "pending", "扩容响应记录不完整，保留原记录并复查"
    if record and record.work != "-":
        work_id = None
        try:
            work_id = (journal.local_store.lookup_work_id(record.work)
                       if journal.local_store is not None else None)
            work = work_status(client, cfg, instance_id, record.work, work_id)
        except (HuntError, OSError, http.client.HTTPException) as exc:
            if client.retry_after:
                raise
            if (write and amd_id is not None and work_id and isinstance(exc, TemporaryReadError)
                    and 0 <= time.time() - record.timestamp < REVIEW_AFTER):
                return "pending", "扩容工作请求查询暂时中断，保留原记录并稍后复查"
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
        if not snapshot_matches(client, cfg, instance_id, amd_id, TARGET, ad,
                                None if dry_run else on_amd_change):
            return "pending", f"等待实例清单与 {TARGET_SHORT} 运行状态一致"
        if not write:
            return "resize_plan", f"A1 已按 {TARGET_SHORT} 运行，只读检查不执行收尾"
        guard()
        journal.finish(instance_id, amd_ready=amd_id is not None)
        return "resized", f"已复查原 A1 为 {TARGET_LABEL} 且 RUNNING，扩容通知已确认"
    if already_notified:
        return "resize_review", "原实例与此前扩容成功记录不符，禁止再次提交"
    if size(original) != SOURCE:
        return "resize_review", f"原 A1 未处于约定的 1/6 或 {TARGET_SHORT} 规格，禁止更新"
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
    if not etag:
        return "resize_review", "无法确认原 A1 的唯一有效 ETag"
    check_root_a1(client, cfg)
    target = {"ocpus": TARGET[0], "memoryInGBs": TARGET[1]}
    if not write:
        if not precheck:
            return "resize_review", "只读检查需要启用容量预检"
        availability = capacity_report(client, cfg, ad, SHAPE, target)
        print(f"A1 {TARGET_SHORT} 容量预检：{availability}")
        return "resize_plan", f"扩容只读预检 {TARGET_SHORT}：{availability}，未提交更新"

    # Re-read both targets immediately before committing this single change.
    if not snapshot_matches(client, cfg, instance_id, amd_id, SOURCE, ad, on_amd_change):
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
    except (SigningError, ResolutionError) as exc:
        # No write reached a socket. Recheck the original 1/6 instance first.
        journal.save(instance_id, "rejected")
        reason = "直连域名解析失败" if isinstance(exc, ResolutionError) else "本地签名失败"
        return "retry", f"{reason}，未发送扩容请求，下一周期重新复查"
    except (HuntError, OSError, http.client.HTTPException):
        # Keep the original unconfirmed marker, including its timestamp.
        return "pending", "扩容响应丢失，保留记录并核实原实例"
    if code == 429:
        note_throttle(client, headers)
    work_id = header(headers, "opc-work-request-id")
    # The dashboard must not count an unverified work request as a definite miss.
    outcome = describe_error(code, None if work_id else data, shape=SHAPE)
    print(f"A1 直接扩容：{outcome}")
    if work_id:
        # The verified hold must survive even if the private ID cannot be saved.
        try:
            work_digest = digest(work_id)
            if journal.local_store is not None and journal.local_store.lookup_work_id(work_digest) is not None:
                # Reusing the previous operation's ID could turn an old FAILED
                # result into permission to submit the new request a second time.
                return "pending", "新扩容响应重复使用上次工作请求标识，保留未确认记录并人工核实"
            journal.save(instance_id, "pending", work_digest)
            if journal.local_store is not None:
                try:
                    journal.local_store.save_work_id(work_id)
                except (HuntError, OSError):
                    return "pending", "工作请求摘要已保存，本地标识保存失败，保留待核实状态"
        finally:
            if code == 429:
                throttled(client, headers)
        return "pending", "扩容响应附带工作请求，等待核实，不自动重发"
    if 200 <= code < 300:
        journal.save(instance_id, "pending")
        return "pending", f"扩容请求已受理，等待原实例按 {TARGET_SHORT} 运行"
    if is_quota_error(code, data):
        journal.save(instance_id, "quota")
        return "resize_review", "A1 扩容因配额或服务限制暂停，请核实对应提醒"
    if is_capacity_error(code, data, shape=SHAPE) or code in (412, 429):
        # A throttled response must not trigger another immediate OCI call.
        if code == 429:
            try:
                journal.save(instance_id, "rejected")
            finally:
                throttled(client, headers)
        if code == 503 and client.retry_after:
            # Explicit capacity rejection, but the service has requested a pause.
            # Defer even the readback until both tasks may use the API again.
            journal.save(instance_id, "rejected")
            return "retry", "OCI 服务暂不可用（HTTP 503），按 Retry-After 等待后复查原实例"
        # On the VPS commit the rejection before a slow GET or a host restart.
        # The standby workflow avoids a second remote PATCH on a normal miss.
        if journal.durable_rejection:
            journal.save(instance_id, "rejected")
        # If readback fails, the next check must re-read 1/6 before release.
        try:
            after, _ = get_original(client, cfg, instance_id)
        except HuntError:
            if not journal.durable_rejection:
                journal.save(instance_id, "rejected")
            raise
        if (after.get("lifecycleState") == "RUNNING" and size(after) == SOURCE
                and after.get("availabilityDomain") == ad):
            reason = "更新条件变化（HTTP 412）。" if code == 412 else "OCI 返回主机容量不足。"
            journal.save(instance_id, "idle", reason=reason)
            if code == 412:
                return "retry", "更新条件已变化，原 A1 仍按 1/6 运行，下次重新读取 ETag"
            return "no_capacity", "扩容无容量，已复查原 A1 仍按 1/6 运行"
        if not journal.durable_rejection:
            journal.save(instance_id, "rejected")
        return "pending", "本次更新被拒绝，等待核实原实例规格和状态"
    # An ambiguous response without a work ID cannot confirm the absence of
    # work. Only a successful response above may record "-" for that case.
    if code == 409:
        return "pending", "扩容操作冲突，保留记录并复查原实例，不自动重发"
    return "pending", f"扩容结果待核实（{outcome}），不自动重发"
