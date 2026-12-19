#!/usr/bin/env python3
"""Check AMD first, then independently resize the existing Singapore A1.

Only a fresh inventory can confirm completion. Treat ambiguous submissions as
pending until reconciliation, and fail closed on incomplete cost checks.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import random
import re
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from hunter import resize
from hunter.hourly import HourlyProfile
from hunter.summary import Summary
from hunter.github import bot_history, bot_issue, find_marker, github_api as remote_api, open_bot_issue
from hunter.oci import (
    A1_TIERS, AMD_DISPLAY_NAME, AMD_SHAPE, BOOT_VOLUME_GBS, DISPLAY_NAME, IAAS_HOST,
    IDENTITY_HOST, LABELS, MEMORY_GBS, OCPUS, REGION, RETRY_SECONDS, SHAPE, TARGETS,
    Config, HuntError, LaunchRecord, OciClient, capacity_report, check_root_a1, classify,
    describe_error, existing_a1, existing_amd, inventory, is_capacity_error, is_quota_error, throttled,
)

HUNT_AMD = os.environ.get("HUNT_AMD", "true").strip().lower() in {"1", "true", "yes"}
HUNT_A1 = os.environ.get("HUNT_A1", "false").strip().lower() in {"1", "true", "yes"}
OS_NAME = os.environ.get("OCI_OS_NAME", "Canonical Ubuntu").strip() or "Canonical Ubuntu"
OS_VERSION = os.environ.get("OCI_OS_VERSION", "24.04").strip() or "24.04"
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() not in {"0", "false", "no"}
CAPACITY_PRECHECK = os.environ.get("OCI_CAPACITY_PRECHECK", "true").strip().lower() not in {
    "0",
    "false",
    "no",
}
# GitHub schedule triggers are often delayed or dropped, so one run can loop
# internally: keep retrying while there is no capacity, up to this many
# minutes (0 = single attempt, the default for manual/dry runs).
LOOP_MINUTES = float(os.environ.get("HUNT_LOOP_MINUTES", "0") or 0)
TARGET_GAP_SECONDS = 5
AMD_READY = "<!-- oci-a1-hunter:ready-AMD -->"
AMD_QUOTA = "<!-- oci-a1-hunter:quota-AMD -->"
AMD_MISS = "<!-- oci-a1-hunter:no-capacity-AMD -->"
RETRY_UNTIL = re.compile(r"<!-- oci-a1-hunter:retry-until:([0-9]{1,12}) -->")
NOTICE_MARKERS = re.compile(r"<!-- oci-a1-hunter:(?:resized-4x24:)?[a-f0-9]{64} -->")
LAST_STATUS = ""
LAST_LINES: list[str] = []
# Installed only by the separate systemd entry point, never by an environment
# variable on a GitHub runner. Both transports use the same record semantics.
LOCAL = None


def github_api(method, path, body=None):
    if LOCAL is not None:
        return LOCAL.journal.api(method, path, body)
    return remote_api(method, path, body)


class RetiredWriter(Exception):
    """A confirmed stale version or disabled workflow cannot resume writing."""


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise HuntError(f"缺少 GitHub Secret：{name}")
    return value


def normalize_private_key(raw: str) -> str:
    # GitHub Secrets normally keep real newlines. Also accept the common
    # one-line form where newlines were replaced with literal \n.
    key = raw.strip()
    if "\\n" in key and "\n" not in key:
        key = key.replace("\\n", "\n")
    if "BEGIN" not in key or "PRIVATE KEY" not in key or "END" not in key:
        raise HuntError("OCI_PRIVATE_KEY_PEM 不是完整的 PEM 私钥（应包含 BEGIN/END PRIVATE KEY）")
    if "ENCRYPTED" in key:
        raise HuntError("OCI 私钥不能带密码保护，请为专用用户重新生成一把无密码的 API 密钥")
    return key + "\n"


def load_config(*, system_key: bool = False) -> Config:
    tenancy = required_env("OCI_TENANCY_OCID")
    user = required_env("OCI_USER_OCID")
    fingerprint = required_env("OCI_FINGERPRINT").lower()
    ssh_key = required_env("OCI_SSH_PUBLIC_KEY")
    compartment = required_env("OCI_COMPARTMENT_OCID")

    if not tenancy.startswith("ocid1.tenancy."):
        raise HuntError("OCI_TENANCY_OCID 格式不对，应以 ocid1.tenancy. 开头")
    if not re.fullmatch(r"ocid1\.compartment\.oc1\.\.[a-z0-9]+", compartment):
        raise HuntError("OCI_COMPARTMENT_OCID 必须指定专用 compartment，不能使用租户根区间")
    if not user.startswith("ocid1.user."):
        raise HuntError("OCI_USER_OCID 格式不对，应以 ocid1.user. 开头")
    if not re.fullmatch(r"([0-9a-f]{2}:){15}[0-9a-f]{2}", fingerprint):
        raise HuntError("OCI_FINGERPRINT 格式不对，应为 xx:xx:... 共 16 组十六进制")
    if "\n" in ssh_key or not re.match(
        r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521)\s+\S+",
        ssh_key,
    ):
        raise HuntError("OCI_SSH_PUBLIC_KEY 应为一行 SSH 公钥（ssh-ed25519 / ssh-rsa / ecdsa-...）")

    return Config(
        tenancy_ocid=tenancy,
        user_ocid=user,
        fingerprint=fingerprint,
        private_key_pem="" if system_key else normalize_private_key(required_env("OCI_PRIVATE_KEY_PEM")),
        compartment_ocid=compartment,
        subnet_ocid=os.environ.get("OCI_SUBNET_OCID", "").strip(),
        image_ocid=os.environ.get("OCI_IMAGE_OCID", "").strip(),
        availability_domain=os.environ.get("OCI_AVAILABILITY_DOMAIN", "").strip(),
        ssh_public_key=ssh_key,
    )


def mask_ocid(value: str) -> str:
    if len(value) <= 24:
        return value[:8] + "…"
    return value[:18] + "…" + value[-4:]


def set_output(name: str, value: str) -> None:
    global LAST_STATUS
    if name == "status":
        LAST_STATUS = value
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")
            if name == "status":
                retry = not DRY_RUN and value in RETRY_STATES
                fh.write(f"continue_hunt={str(retry).lower()}\n")


def write_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown.rstrip() + "\n")


def check_storage(client: OciClient, cfg: Config, ad: str, missing: int) -> None:
    """Check both volume types, including detached and terminating volumes."""
    raw = os.environ.get("HUNT_RESERVED_STORAGE_GBS") or "0"
    if not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) > 200:
        raise HuntError("HUNT_RESERVED_STORAGE_GBS 应为 0 到 200 的整数")
    reserved = int(raw)
    used = 0
    query = {"compartmentId": cfg.compartment_ocid, "availabilityDomain": ad}
    for resource, label in (("bootVolumes", "启动卷"), ("volumes", "块卷")):
        try:
            volumes = client.list_all(IAAS_HOST, f"/20160918/{resource}", query)
        except HuntError as exc:
            raise HuntError(f"无法核实{label}用量：{exc}") from exc
        for volume in volumes:
            if str(volume.get("lifecycleState")).upper() == "TERMINATED":
                continue
            size = volume.get("sizeInGBs")
            if type(size) is not int or size <= 0:
                raise HuntError(f"{label}容量缺失或无效，无法核实存储用量")
            used += size
    planned = missing * BOOT_VOLUME_GBS
    print(f"目标区间卷合计 {used} GB，区间外预留 {reserved} GB，计划新增 {planned} GB。")
    if used + reserved + planned > 200:
        raise HuntError("启动卷、块卷、区间外预留与计划新增量之和超过 200 GB，暂停创建")


def choose_subnet(subnets: list[dict]) -> dict:
    public = [
        s
        for s in subnets
        if str(s.get("lifecycleState", "AVAILABLE")).upper() == "AVAILABLE"
        and not s.get("prohibitPublicIpOnVnic", False)
        and not s.get("prohibitInternetIngress", False)
    ]
    if not public:
        raise HuntError(
            "目标 compartment 里没有可用的公网子网。请先用 VCN 向导建一个带公网子网的 VCN，"
            "或把已有公网子网的 OCID 填到 GitHub Secret OCI_SUBNET_OCID"
        )
    if len(public) == 1:
        return public[0]
    named_public = [s for s in public if "public" in str(s.get("displayName", "")).lower()]
    if len(named_public) == 1:
        return named_public[0]
    raise HuntError(
        "找到多个公网子网，无法自动判断用哪个。"
        "请把选定的子网 OCID 填到 GitHub Secret OCI_SUBNET_OCID"
    )


def choose_image(images: list[dict], arch: str = "arm") -> dict:
    available = [
        img
        for img in images
        if str(img.get("lifecycleState", "AVAILABLE")).upper() == "AVAILABLE"
    ]
    if arch == "x86":
        matching = [
            img
            for img in available
            if img.get("displayName") and not re.search(
                r"aarch64|arm64", str(img["displayName"]), re.I
            )
        ]
    else:
        matching = [
            img for img in available if re.search(r"aarch64|arm64", str(img.get("displayName", "")), re.I)
        ]
    if not matching:
        raise HuntError(
            f"找不到 {OS_NAME} {OS_VERSION} 的 {arch} 镜像。"
            "请检查目标系统版本与指定镜像架构"
        )
    # The API was asked to sort by time created descending; keep that order.
    return matching[0]


def ready_marker(instance_id: str) -> str:
    return f"<!-- oci-a1-hunter:{hashlib.sha256(instance_id.encode()).hexdigest()} -->"


def find_notice(path: str, instance_id: str) -> dict | None:
    return find_marker(github_api, path, ready_marker(instance_id))


def notify_ready(shape: str, display_name: str, instance: dict, final: bool) -> bool:
    """Create one notice per running instance and update it when all are ready."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    instance_id = instance.get("id")
    if "/" not in repo or not instance_id or instance.get("lifecycleState") != "RUNNING":
        return False
    if shape == SHAPE:
        cfg = instance.get("shapeConfig") or {}
        tier = (cfg.get("ocpus"), cfg.get("memoryInGBs"))
        if tier not in A1_TIERS:
            return False
        label, size = "A1", f"{tier[0]:g} OCPU / {tier[1]:g} GB"
    elif shape == AMD_SHAPE:
        label, size = "AMD", "1/8 OCPU / 1 GB"
    else:
        return False

    # Never put the OCID in a public issue. A lost POST response is reconciled
    # by checking bot-authored issues, including closed ones, before each write.
    marker = ready_marker(instance_id)
    if shape == AMD_SHAPE:
        marker += "\n" + AMD_READY
    complete = "<!-- oci-a1-hunter:complete -->"
    if final:
        note = f"两台实例均已运行。请查看运行摘要，确认工作流停用后按 README 清单收尾。\n\n{complete}"
    elif not HUNT_A1 and shape == AMD_SHAPE and resize.mode() != "off":
        note = "AMD 已就绪。请查看运行摘要和 A1 扩容通知，工作流停用前请保留 API 密钥。"
    elif not HUNT_A1 and shape == AMD_SHAPE:
        note = "AMD 已就绪。A1 已暂停检测，尚未满足自动停用条件，请核实实例与待核实提醒，暂时保留 API 密钥。"
    else:
        note = "仍需确认另一台实例，请保留 API 密钥。"
    payload = {
        "title": f"新加坡 {label} 已就绪：{display_name}",
        "body": f"- 名称：`{display_name}`\n- 规格：`{shape}` {size}\n"
                f"- 状态：`RUNNING`\n\n{note}\n\n{marker}",
    }
    path = f"/repos/{repo}/issues"
    try:
        issue = find_notice(path, instance_id)
    except HuntError as exc:
        print(f"::warning::{exc}，稍后重试。")
        return False
    if issue is not None:
        if not final or complete in issue["body"]:
            return True
        status, _ = github_api("PATCH", f"{path}/{issue['number']}", payload)
        if status == 200:
            return True
    else:
        status, _ = github_api("POST", path, payload)
        if status == 201:
            return True
    print(f"::warning::写入 GitHub 就绪通知失败（HTTP {status}），稍后重试。")
    return False


def disable_workflow() -> bool:
    if LOCAL is not None:
        require_live_writer()
        return LOCAL.journal.complete()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" not in repo:
        return False
    status, _ = github_api("PUT", f"/repos/{repo}/actions/workflows/hunt.yml/disable")
    if status not in (200, 204):
        print(f"::warning::自动停用工作流失败（HTTP {status}），稍后重试。")
        return False
    print("已自动停用定时工作流。")
    return True


def retry_delay(retry_after: int, consecutive: int, *, fast: bool = False) -> int:
    """Jitter the normal interval. Only the local exponential factor is capped."""
    base = max(1, RETRY_SECONDS)
    if fast and not retry_after and not consecutive:
        base = max(60, base // 2)
    jitter = random.randint(0, base // 2)
    backoff = min(600, base * 2 ** min(3, max(0, consecutive - 1)))
    return max(base + jitter, backoff, retry_after)


@dataclass(frozen=True)
class ResizeFollowup:
    """Single-use proof of two definitive misses in this runner."""
    amd_issue: int
    a1_record: resize.Record

    def verify(self, client: OciClient, amd_state: str) -> None:
        if (DRY_RUN or HUNT_A1 or resize.mode() != "apply" or amd_state != "missing"
                or client.holds or client.pending or client.resize_problem
                or self.a1_record.state != "idle" or client.resize_record != self.a1_record
                or client.idle_issues.get(AMD_SHAPE) != self.amd_issue):
            raise HuntError("目标或记录已变化，跳过 A1 补试")
        path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues"
        body = open_bot_issue(github_api, path, self.amd_issue).get("body") or ""
        if (AMD_MISS not in body or idle_marker(AMD_SHAPE) not in body
                or hold_marker(AMD_SHAPE) in body or AMD_QUOTA in body):
            raise HuntError("AMD 无容量记录已变化，取消 A1 补试")


@dataclass
class Cadence:
    throttles: int = 0
    amd_misses: int = 0
    followup: ResizeFollowup | None = None

    def local_wait(self, client: OciClient, status: str, remaining: float) -> int:
        """Resume a prior pause verbatim. Only a fresh 429 can increase its duration."""
        if client.retry_until:
            return client.retry_after
        if client.retry_after:
            wait = self.next_wait(client, status, remaining)
            LOCAL.journal.set_cooldown(time.time() + wait, self.throttles)
            return wait
        if self.throttles and not LOCAL.journal.completed:
            LOCAL.journal.set_cooldown(0, 0)
        return self.next_wait(client, status, remaining) if status in RETRY_STATES else 0

    def next_wait(self, client: OciClient, status: str, remaining: float) -> int:
        self.followup = None
        self.throttles = self.throttles + 1 if client.retry_after else 0
        if (self.throttles or status != "no_capacity" or HUNT_A1 or DRY_RUN
                or client.holds or client.pending or client.resize_problem):
            self.amd_misses = 0
            return retry_delay(client.retry_after, self.throttles)

        # The aggregate status can conceal a resize error. Accelerate only
        # when the individual results confirm capacity was the blocker.
        if client.resize_result == "no_capacity" and client.amd_result in (
                "ready", "quota_paused", "waiting"):
            return retry_delay(0, 0, fast=True)
        if client.amd_result != "no_capacity" or client.resize_result not in (
                "no_capacity", "resized", "resize_plan", ""):
            self.amd_misses = 0
            return retry_delay(0, 0)

        self.amd_misses += 1
        if self.amd_misses >= 2:
            if RETRY_SECONDS == 120 and getattr(client, "hourly", None) is not None:
                low, high = client.hourly.window()
                return low + random.randint(0, high - low)
            return retry_delay(0, 0, fast=True)

        # Split the first normal AMD wait only if both writes were rejected.
        # Do not hand off halfway through the wait to a fresh, AMD-first job.
        number = client.idle_issues.get(AMD_SHAPE)
        record = client.resize_record
        if (client.resize_result == "no_capacity" and number and record and record.state == "idle"
                and remaining >= RETRY_SECONDS * 1.5 + TARGET_GAP_SECONDS):
            self.followup = ResizeFollowup(number, record)
            return retry_delay(0, 0, fast=True)
        return retry_delay(0, 0)


def defer_next_runner(seconds: int) -> None:
    """Carry an unusually long Retry-After across both scheduled and dispatched jobs."""
    require_live_writer()
    deadline = math.ceil(time.time() + seconds)
    marker = f"<!-- oci-a1-hunter:retry-until:{deadline} -->"
    path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues"
    code, issue = github_api("POST", path, {
        "title": "OCI 限流，等待后自动恢复",
        "body": f"两个目标均已暂停，请保留此记录。等待期结束后脚本会自动关闭。\n\n{marker}",
    })
    if (code != 201 or not isinstance(issue, dict) or not bot_issue(issue)
            or issue.get("state") != "open" or marker not in (issue.get("body") or "")):
        raise HuntError("无法保存 OCI 限流截止时间，停止自动续派")


def main() -> int:
    cfg = load_config()
    fd, name = tempfile.mkstemp(prefix="oci-key-", suffix=".pem")
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(cfg.private_key_pem)
        return run_round(cfg, path)
    finally:
        try:
            path.write_bytes(b"\0" * max(1, path.stat().st_size))
        except OSError:
            pass
        path.unlink(missing_ok=True)


def run_round(cfg: Config, key_path: Path) -> int:
    print(
        f"区域 {REGION}"
        + (f"，A1 {SHAPE} {OCPUS} OCPU / {MEMORY_GBS} GB" if HUNT_A1 else f"，A1 新建已暂停，扩容模式 {resize.mode()}")
        + (f"，AMD {AMD_SHAPE} 1/8 OCPU / 1 GB" if HUNT_AMD else "")
        + f"，启动盘各 {BOOT_VOLUME_GBS} GB"
    )
    if LOCAL is not None:
        print(f"运行位置 VPS，dry_run={DRY_RUN}")
    else:
        print(f"目标 compartment：{mask_ocid(cfg.compartment_ocid)}，dry_run={DRY_RUN}")

    summary = (Summary(legacy=HUNT_A1) if LOCAL is None else
               Summary(legacy=HUNT_A1, state_dir=LOCAL.database.parent, readonly=DRY_RUN))
    try:
        client = OciClient(cfg, key_path)
        client.summary = summary
        if not DRY_RUN and not HUNT_A1 and HUNT_AMD:
            client.hourly = HourlyProfile(os.getenv("GITHUB_REPOSITORY", ""))
        deadline = time.monotonic() + LOOP_MINUTES * 60
        attempt = 0
        cadence = Cadence()
        if LOCAL is not None:
            _, cadence.throttles = LOCAL.journal.cooldown()
        while True:
            attempt += 1
            result = run(client, cfg, followup=cadence.followup)
            # Commit the VPS deadline before optional diagnostics or a boundary sleep.
            if LOCAL is not None and not DRY_RUN:
                wait = cadence.local_wait(client, LAST_STATUS, deadline - time.monotonic())
            summary.cycle(LAST_STATUS, LAST_LINES)
            if LOCAL is not None and not DRY_RUN:
                LOCAL.observe_resize(client.resize_record)
            remaining = deadline - time.monotonic()
            if DRY_RUN or LAST_STATUS not in RETRY_STATES:
                return result
            if LOCAL is None:
                wait = cadence.next_wait(client, LAST_STATUS, remaining)
            # An interrupted runner must not discard a long server deadline.
            if LOCAL is None and client.retry_after > RETRY_SECONDS and not client.retry_until:
                try:
                    defer_next_runner(wait)
                except RetiredWriter as exc:
                    return finish("retired", [str(exc)])
            if remaining < wait:
                if not persist_holds(client):
                    set_output("status", "hold_failed")
                    raise HuntError("无法保存待核实提醒，停止自派发，请立即检查实例及 Issues 权限")
                # Keep the writer lock while waiting, even at the workflow boundary.
                # Leave headroom under the 65-minute runner timeout.
                if LOOP_MINUTES > 0:
                    budget = max(0, remaining) + 600
                    time.sleep(min(wait, budget))
                return result
            target = "复查 AMD 状态并补试 A1" if cadence.followup else "优先检查 AMD"
            if getattr(client, "hourly", None) and cadence.amd_misses >= 2:
                print(client.hourly.describe())
            print(f"第 {attempt} 次检查：{LAST_STATUS}，{wait} 秒后{target}。", flush=True)
            time.sleep(wait)
    finally:
        write_summary(summary.render())


def capacity_status(
    client: OciClient, cfg: Config, ad: str, shape: str, shape_config: dict | None
) -> str:
    """Only an explicit permission denial may skip the optional precheck."""
    if not CAPACITY_PRECHECK:
        if DRY_RUN:
            raise HuntError("容量预检被禁用")
        return "unknown"
    return capacity_report(client, cfg, ad, shape, shape_config, allow_forbidden=not DRY_RUN)


def discover_image(
    client: OciClient, cfg: Config, shape: str, arch: str, override_ocid: str
) -> tuple[str, str]:
    if override_ocid:
        path = "/20160918/images/" + urllib.parse.quote(override_ocid, safe="")
        status, data, headers = client.request("GET", IAAS_HOST, path)
        if status == 429:
            throttled(client, headers)
        if status != 200 or not isinstance(data, dict) or data.get("id") != override_ocid:
            raise HuntError(f"无法读取指定镜像：{describe_error(status, data)}")
        if (data.get("operatingSystem") != OS_NAME or data.get("operatingSystemVersion") != OS_VERSION
                or data.get("lifecycleState") != "AVAILABLE"):
            raise HuntError("指定镜像的系统、版本或可用状态不符合目标")
        choose_image([data], arch)
        print(f"使用指定镜像（{shape}）")
        return override_ocid, "指定镜像"
    images = client.list_all(
        IAAS_HOST,
        "/20160918/images",
        {
            "compartmentId": cfg.compartment_ocid,
            "operatingSystem": OS_NAME,
            "operatingSystemVersion": OS_VERSION,
            "shape": shape,
            "sortBy": "TIMECREATED",
            "sortOrder": "DESC",
            "lifecycleState": "AVAILABLE",
        },
    )
    image = choose_image(images, arch)
    if not image.get("id"):
        raise HuntError("镜像缺少标识")
    image_id = str(image["id"])
    image_name = str(image.get("displayName") or "自动选用镜像")
    print(f"自动选用镜像（{shape}）")
    return image_id, image_name


def launch_instance(
    client: OciClient,
    cfg: Config,
    ad: str,
    subnet_id: str,
    image_id: str,
    shape: str,
    display_name: str,
    shape_config: dict | None,
) -> tuple[str, dict]:
    """Submit once. Never downgrade after an ambiguous response."""
    if DRY_RUN or not {SHAPE: HUNT_A1, AMD_SHAPE: HUNT_AMD}.get(shape):
        raise HuntError("当前模式禁止创建该规格")
    launch_body: dict = {
        "availabilityDomain": ad,
        "compartmentId": cfg.compartment_ocid,
        "displayName": display_name,
        "shape": shape,
        "sourceDetails": {
            "sourceType": "image",
            "imageId": image_id,
            "bootVolumeSizeInGBs": BOOT_VOLUME_GBS,
            "bootVolumeVpusPerGB": 10,
        },
        "createVnicDetails": {
            "subnetId": subnet_id,
            "assignPublicIp": True,
            "assignPrivateDnsRecord": True,
            "displayName": f"{display_name}-vnic",
        },
        "metadata": {"ssh_authorized_keys": cfg.ssh_public_key},
        "freeformTags": {
            "managed-by": "github-actions-oci-a1-hunter",
            "purpose": "always-free",
        },
    }
    if shape_config:
        launch_body["shapeConfig"] = shape_config
    # A retry of exactly this intent uses the same token even after a runner restart.
    canonical = json.dumps(launch_body, sort_keys=True, separators=(",", ":")).encode()
    token = hashlib.sha256(canonical).hexdigest()
    try:
        status, data, headers = client.request(
            "POST", IAAS_HOST, "/20160918/instances", body=launch_body,
            extra_headers={"opc-retry-token": token},
        )
    except (HuntError, OSError, http.client.HTTPException):
        return "uncertain", {}
    print(f"{LABELS[shape]} 创建响应：{describe_error(status, data)}")
    if status == 429:
        return "throttled", headers
    if (status in (200, 201) and isinstance(data, dict)
            and isinstance(data.get("id"), str) and data["id"].strip()):
        return "accepted", data
    if shape == AMD_SHAPE and not HUNT_A1 and is_quota_error(status, data):
        return "quota_paused", {}
    if is_capacity_error(status, data):
        return "no_capacity", {}
    if status >= 500 or status in (408, 409) or status < 400:
        return "uncertain", {"status": status}
    return "rejected", {"error": describe_error(status, data)}


RETRY_STATES = {"no_capacity", "rate_limited", "pending", "retry"}


def require_live_writer() -> None:
    """Queued runs or a superseded deployment must not launch or disable."""
    if LOCAL is not None:
        if DRY_RUN or os.getenv("GITHUB_ACTIONS") or HUNT_A1 or not HUNT_AMD:
            raise HuntError("当前模式禁止 VPS 写入")
        LOCAL.check_writer()
        return
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise HuntError("仅允许 GitHub Actions 正式轮执行此操作")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    sha = os.environ.get("GITHUB_SHA")
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise RetiredWriter("非 main 正式轮，已退出")
    if not sha:
        raise HuntError("无法核实本轮提交")
    status, ref = github_api("GET", f"/repos/{repo}/git/ref/heads/main")
    if (status != 200 or not isinstance(ref, dict) or not isinstance(ref.get("object"), dict)
            or not isinstance(ref["object"].get("sha"), str) or not ref["object"]["sha"]):
        raise HuntError("无法确认本轮使用最新 main，已暂停写入")
    if ref["object"]["sha"] != sha:
        raise RetiredWriter("main 已更新，旧轮退出并释放并发组")
    status, workflow = github_api("GET", f"/repos/{repo}/actions/workflows/hunt.yml")
    if (status == 200 and isinstance(workflow, dict)
            and workflow.get("state") in ("disabled_manually", "disabled_inactivity", "disabled_fork", "deleted")):
        raise RetiredWriter("工作流已停用，结束本轮")
    if status != 200 or not isinstance(workflow, dict) or workflow.get("state") != "active":
        raise HuntError("无法确认工作流仍处于启用状态，已暂停写入")


def hold_marker(shape: str) -> str:
    # Recognize pending issues created by previous versions.
    return f"<!-- oci-a1-hunter:verify-{LABELS[shape]} -->"


def idle_marker(shape: str) -> str:
    return f"<!-- oci-a1-hunter:idle-{LABELS[shape]} -->"


def read_holds(client: OciClient, notices: set[str]) -> dict[str, LaunchRecord]:
    """One snapshot for both targets. Closed notices count, closed holds do not."""
    if LOCAL is None and not os.environ.get("GITHUB_ACTIONS"):
        return {}
    path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues"
    issues = []
    for issue in bot_history(github_api, path):
        body = issue.get("body") or ""
        markers = NOTICE_MARKERS.findall(body)
        notices.update(markers)
        # Older AMD notices only carry the instance digest and the public shape.
        if AMD_READY in body or f"- 规格：`{AMD_SHAPE}`" in body:
            notices.add(AMD_READY)
            client.amd_notices.update(markers or ["invalid"])
        if issue.get("state") != "closed":
            pause = RETRY_UNTIL.search(body)
            if pause:
                until = int(pause[1])
                if until > time.time():
                    client.retry_until = max(client.retry_until, until)
                elif not DRY_RUN:
                    require_live_writer()
                    github_api("PATCH", f"{path}/{issue['number']}", {"state": "closed"})
            if AMD_QUOTA in body:
                notices.add(AMD_QUOTA)
            issues.append(issue)
    # A damaged resize record blocks A1 writes and shutdown, not the AMD hunt.
    try:
        current = resize.read_record(issues)
        previous = client.resize_record
        if current and not DRY_RUN and resize.mode() == "apply":
            item = open_bot_issue(github_api, path, current.number)
            if resize.read_record([item]) != current:
                raise HuntError("扩容记录与列表不同，等待同步后复查")
            if (previous and previous.state == "pending" and current.state == "idle"
                    and current.timestamp <= previous.timestamp):
                raise HuntError("不能用旧记录覆盖未核实的扩容请求")
        if previous and not current:
            status, item = github_api("GET", f"{path}/{previous.number}")
            if status != 200 or not isinstance(item, dict) or item.get("state") != "closed":
                raise HuntError("无法确认原 A1 扩容记录已关闭")
        client.resize_record = current
    except HuntError as exc:
        client.resize_problem = str(exc)
    records = {}
    for issue in issues:
        body = issue.get("body") or ""
        if (getattr(client, "hourly", None)
                and (hold_marker(AMD_SHAPE) in body or idle_marker(AMD_SHAPE) in body)):
            client.hourly.load(body)
        for shape in TARGETS:
            if hold_marker(shape) in body:
                if shape in records and records[shape].active:
                    raise HuntError(f"{LABELS[shape]} 有多条待核实提醒，请人工核对")
                match = re.search(r"<!-- oci-a1-hunter:id-([a-f0-9]{64}) -->", body)
                records[shape] = LaunchRecord(issue["number"], match[1] if match else "")
            elif idle_marker(shape) in body:
                records.setdefault(shape, LaunchRecord(issue["number"], active=False))
    return records


def refresh_holds(client: OciClient) -> set[str]:
    notices = set()
    records = read_holds(client, notices)
    client.idle_issues = {s: r.number for s, r in records.items() if not r.active}
    holds = {s: r for s, r in records.items() if r.active}
    # A missing list item alone is not sufficient evidence of a manual resolution.
    for shape in client.holds.keys() - holds.keys():
        previous = client.holds[shape]
        path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues/{previous.number}"
        status, issue = github_api("GET", path)
        if status != 200 or not isinstance(issue, dict):
            holds[shape] = previous
            continue
        # A release may have succeeded even if its PATCH response was lost.
        idle = (client.idle_issues.get(shape) == previous.number and bot_issue(issue)
                and idle_marker(shape) in (issue.get("body") or ""))
        if issue.get("state") == "closed" or idle:
            client.pending.discard(shape)
            client.known_ids.pop(shape, None)
        else:
            holds[shape] = previous
    client.holds = holds
    return notices


def write_record(client: OciClient, shape: str, *, active: bool, outcome: str = "") -> bool:
    """Reuse one bot issue per shape. Never publish request tokens or OCIDs."""
    if LOCAL is None and not os.environ.get("GITHUB_ACTIONS"):
        return True
    record = client.holds.get(shape)
    number = record.number if record else client.idle_issues.get(shape)
    digest = ""
    if active:
        title = f"{LABELS[shape]} 创建记录"
        body = ("创建请求处理中，核实到 RUNNING 后才会发就绪通知并关闭本记录。"
                "如需手动关闭，请先确认 OCI 中没有在途请求或对应实例。\n\n"
                + hold_marker(shape))
        if shape in client.known_ids:
            digest = hashlib.sha256(client.known_ids[shape].encode()).hexdigest()
            body += f"\n<!-- oci-a1-hunter:id-{digest} -->"
    elif outcome == "quota_paused":
        title = "AMD 创建因配额或服务限制暂停"
        body = ("请检查 OCI 配额与服务限制，核实没有在途创建。解决后关闭本提醒即可恢复。\n\n"
                + idle_marker(shape) + "\n" + AMD_QUOTA)
    else:
        title = f"{LABELS[shape]} 创建记录"
        reason = {"no_capacity": "OCI 返回主机容量不足。", "throttled": "OCI 限流（HTTP 429）。"}
        body = reason.get(outcome, "") + "上次请求未创建实例，后续尝试会更新本记录。\n\n" + idle_marker(shape)
        if shape == AMD_SHAPE and outcome == "no_capacity":
            body += "\n" + AMD_MISS

    path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues"
    if shape == AMD_SHAPE and getattr(client, "hourly", None):
        if outcome in ("no_capacity", "throttled"):
            client.hourly.record(outcome == "throttled")
        body += client.hourly.marker()
    payload = {"title": title, "body": body}
    if number:
        if active and not record:
            current = open_bot_issue(github_api, path, number)
            saved = current.get("body") or ""
            if idle_marker(shape) not in saved or hold_marker(shape) in saved or AMD_QUOTA in saved:
                raise HuntError("创建记录已变化，暂停本次提交")
        # Updating a journal must never rename or reopen it on a routine miss.
        changes = payload if outcome == "quota_paused" else {"body": body}
        status, issue = github_api("PATCH", f"{path}/{number}", changes)
        expected = 200
    else:
        status, issue = github_api("POST", path, payload)
        expected = 201
    # A successful PATCH can still leave a record closed and invisible to the next run.
    if (status != expected or not isinstance(issue, dict) or not bot_issue(issue)
            or issue.get("state") != "open" or (issue.get("body") or "").splitlines() != body.splitlines()
            or not issue.get("number") or (number and issue["number"] != number)):
        return False
    number = issue["number"]
    if active:
        client.holds[shape] = LaunchRecord(number, digest)
        client.idle_issues.pop(shape, None)
    else:
        client.holds.pop(shape, None)
        client.idle_issues[shape] = number
    return True


def persist_holds(client: OciClient) -> bool:
    saved = True
    for shape in client.pending:
        record = client.holds.get(shape)
        if record and (record.digest or shape not in client.known_ids):
            continue
        if not write_record(client, shape, active=True):
            write_summary(f"⚠️ 无法更新 {LABELS[shape]} 待核实提醒，请检查 OCI 实例和 Issues 权限。")
            saved = False
    return saved


def reconcile(client: OciClient, matches: list[dict], shape: str) -> str:
    """A partial list response cannot undo a previously observed or accepted instance."""
    known = client.known_ids.get(shape)
    if known and not matches:
        path = "/20160918/instances/" + urllib.parse.quote(known, safe="")
        status, data, headers = client.request("GET", IAAS_HOST, path)
        if status == 429:
            throttled(client, headers)
        if status != 200 or not isinstance(data, dict) or data.get("id") != known:
            client.pending.add(shape)
            if status == 404:
                return "pending"
            raise HuntError(f"无法核实原实例：{describe_error(status, data)}")
        matches.append(data)
    state = classify(matches, shape)
    if state in ("ready", "pending"):
        if known and matches[0]["id"] != known:
            return "conflict"
        record = client.holds.get(shape)
        if record and record.digest and hashlib.sha256(matches[0]["id"].encode()).hexdigest() != record.digest:
            return "conflict"
        client.known_ids[shape] = matches[0]["id"]
        if state == "ready":
            client.pending.discard(shape)
        else:
            client.pending.add(shape)
    if state == "missing" and (shape in client.pending or shape in client.holds):
        return "pending"
    return state


def discover_network(client: OciClient, cfg: Config) -> tuple[str, str]:
    ad = cfg.availability_domain
    if not ad:
        ads = client.list_all(IDENTITY_HOST, "/20160918/availabilityDomains",
                              {"compartmentId": cfg.tenancy_ocid})
        if not ads or not ads[0].get("name"):
            raise HuntError("无法确认新加坡可用域")
        ad = ads[0]["name"]
    subnet_id = cfg.subnet_ocid
    if not subnet_id:
        subnets = client.list_all(IAAS_HOST, "/20160918/subnets", {"compartmentId": cfg.compartment_ocid})
        subnet_id = choose_subnet(subnets).get("id")
        if not subnet_id:
            raise HuntError("公网子网缺少标识")
    return ad, subnet_id


def attempt_target(client: OciClient, cfg: Config, shape: str, ad: str, subnet: str) -> str:
    arm = shape == SHAPE
    if arm:
        check_root_a1(client, cfg)
    override = cfg.image_ocid if arm else os.environ.get("OCI_AMD_IMAGE_OCID", "").strip()
    image, _ = discover_image(client, cfg, shape, "arm" if arm else "x86", override)
    tiers = [{"ocpus": n, "memoryInGBs": mem} for n, mem in A1_TIERS] if arm else [None]
    for size in tiers:
        # Keep report-based diagnostics and the historical two-tier launch path.
        if DRY_RUN or HUNT_A1 or arm:
            cap = capacity_status(client, cfg, ad, shape, size)
            print(f"{LABELS[shape]} {size or ''} 容量预检：{cap}")
            if DRY_RUN or cap == "no_capacity":
                continue
        require_live_writer()
        # The initial snapshot may be stale after prechecks or a failed full-size launch.
        existing = existing_a1 if arm else existing_amd
        if existing(inventory(client, cfg)):
            client.pending.add(shape)
            return "pending"
        # Survive termination between sending a request and receiving its response.
        if not write_record(client, shape, active=True):
            raise HuntError("无法保存待核实提醒，本次未提交创建请求")
        client.pending.add(shape)
        outcome, data = launch_instance(client, cfg, ad, subnet, image, shape, TARGETS[shape], size)
        if outcome in {"no_capacity", "rejected", "throttled", "quota_paused"}:
            try:
                if write_record(client, shape, active=False, outcome=outcome):
                    client.pending.discard(shape)
                else:
                    write_summary(f"{LABELS[shape]} 请求已被拒绝，无法解除待核实提醒，请核对。")
            except HuntError:
                if LOCAL is not None and outcome == "throttled":
                    # Keep the pending record and the server's pause, even on a failed release.
                    print("::warning::无法解除创建记录，保留待核实状态并执行限流退避。")
                    throttled(client, data)
                raise
            if outcome == "throttled":
                throttled(client, data)
            if outcome == "rejected":
                raise HuntError(f"创建失败：{data['error']}")
            if shape in client.pending:
                return "pending"
            if outcome == "quota_paused":
                return outcome
            continue
        if outcome == "accepted":
            client.known_ids[shape] = data["id"]
        else:
            code = f"HTTP {data['status']}" if "status" in data else "连接异常"
            message = f"{LABELS[shape]} 创建响应不明确（{code}），暂停下单并等待核实。"
            print(f"::warning::{message}")
            write_summary(message)
        persist_holds(client)
        return "pending"
    return "checked" if DRY_RUN else "no_capacity"


def finish(status: str, lines: list[str]) -> int:
    global LAST_LINES
    LAST_LINES = lines
    set_output("status", status)
    write_summary(f"## 本次检查 · {status}\n\n" + "\n".join(f"- {line}" for line in lines))
    print(f"本次检查：{status}。{'；'.join(lines)}", flush=True)
    return 2 if status == "dry_run_incomplete" else 0


def run_resize(client: OciClient, cfg: Config, instances: list[dict], amd_id: str | None,
               notices: set[str], lines: list[str]) -> int:
    """None means AMD was checked but is still absent. Never stop its retry chain."""
    a1 = existing_a1(instances)
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    path = f"/repos/{repo}/issues"
    journal = resize.Journal(github_api, path, client.resize_record)
    try:
        if client.resize_problem:
            status, note = "resize_review", client.resize_problem
        elif client.holds or client.pending:
            status, note = "resize_review", "仍有创建请求待核实"
        elif (len(a1) != 1 or a1[0].get("shape") != SHAPE or a1[0].get("displayName") != DISPLAY_NAME
              or not a1[0]["id"].strip() or a1[0]["id"] == amd_id or "/" not in repo
              or ready_marker(a1[0]["id"]) not in notices):
            status, note = "resize_review", "无法确认唯一的原 A1 及其就绪通知"
        else:
            original = a1[0]
            # A completed upgrade is not an instruction to resize again after a manual rollback.
            done = resize.success_marker(original["id"]) in notices
            if done and resize.size(original) != resize.TARGET:
                status, note = "resize_review", "曾确认扩容完成，当前规格已变化，禁止再次提交"
            elif (done and amd_id is None and not journal.record
                  and original.get("lifecycleState") == "RUNNING"):
                status, note = "resized", "原 A1 已确认 4/24，继续等待 AMD"
            else:
                time.sleep(TARGET_GAP_SECONDS)
                status, note = resize.step(
                    client, cfg, original["id"], amd_id, journal=journal, guard=require_live_writer,
                    dry_run=DRY_RUN, precheck=CAPACITY_PRECHECK, already_notified=done,
                )
        client.resize_result = status
        lines.append(f"A1 扩容：{status}，{note}")
        if DRY_RUN:
            result = "dry_run_ok" if status in ("resize_plan", "resized") else "dry_run_incomplete"
            return finish(result, lines + ["未创建或修改实例"])
        if amd_id is None and AMD_QUOTA in notices:
            overall = status if status in RETRY_STATES else "quota_paused"
            return finish(overall, lines + ["AMD 配额暂停，仍会复查原 A1"])
        if amd_id is None:
            # Only the combined result controls the loop and the next workflow dispatch.
            overall = status if status in RETRY_STATES else "no_capacity"
            return finish(overall, lines + ["AMD 尚未就绪，继续优先检查 AMD"])
        if status == "resized":
            require_live_writer()
            if not disable_workflow():
                return finish("retry", lines + ["停用未确认，将重试"])
            lines.append("AMD 与原 A1 均已就绪，已停用工作流")
        return finish(status, lines)
    except HuntError as exc:
        status = "rate_limited" if client.retry_after else "retry"
        return finish("dry_run_incomplete" if DRY_RUN else status, lines + [f"A1 扩容：{exc}"])
    finally:
        client.resize_record = journal.record


def run(client: OciClient, cfg: Config, *, followup: ResizeFollowup | None = None) -> int:
    client.amd_notices = set()
    try:
        return _run(client, cfg, followup=followup)
    except RetiredWriter as exc:
        return finish("retired", [str(exc)])


def _run(client: OciClient, cfg: Config, *, followup: ResizeFollowup | None) -> int:
    if not HUNT_A1 and not HUNT_AMD:
        raise HuntError("HUNT_A1 与 HUNT_AMD 不能同时关闭")
    mode = resize.mode()
    resizing = mode != "off"
    if resizing and (HUNT_A1 or not HUNT_AMD):
        raise HuntError("扩容模式必须关闭 A1 新建并启用 AMD")
    client.retry_after = 0
    client.retry_until = 0
    client.resize_problem = ""
    client.amd_result = ""
    client.resize_result = ""
    lines = [] if HUNT_A1 else [f"A1 新建已暂停，扩容模式 {mode}"]
    try:
        notices = refresh_holds(client)
        if LOCAL is not None:
            until, _ = LOCAL.journal.cooldown()
            if until > time.time():
                client.retry_until = max(client.retry_until, until)
        if client.retry_until:
            client.retry_after = max(1, math.ceil(client.retry_until - time.time()))
            return finish("dry_run_incomplete" if DRY_RUN else "rate_limited",
                          ["上轮收到 OCI 限流，等待 Retry-After 到期"])
        instances = inventory(client, cfg)
    except HuntError as exc:
        status = "rate_limited" if client.retry_after else "retry"
        return finish("dry_run_incomplete" if DRY_RUN else status, [str(exc)])

    unresolved_resize = client.resize_problem or (client.resize_record and client.resize_record.state != "idle")
    if not resizing and unresolved_resize and (HUNT_A1 or existing_amd(instances)):
        return finish("dry_run_incomplete" if DRY_RUN else "resize_review",
                      lines + ["请先核实未决 A1 扩容记录，禁止提前停用"])
    found = {}
    if HUNT_A1:
        found[SHAPE] = existing_a1(instances)
    if HUNT_AMD:
        found[AMD_SHAPE] = existing_amd(instances)
    states = {}
    for shape, items in found.items():
        try:
            states[shape] = reconcile(client, items, shape)
        except HuntError as exc:
            if client.retry_after:
                return finish("dry_run_incomplete" if DRY_RUN else "rate_limited", [str(exc)])
            lines.append(f"{LABELS[shape]}：{exc}")
            states[shape] = "pending"
    # A new runner has no in-memory IDs. A previously notified AMD disappearing
    # must not be mistaken for a tenancy which never obtained one.
    if HUNT_AMD and AMD_READY in notices:
        amd = found[AMD_SHAPE]
        if (len(amd) != 1 or not isinstance(amd[0].get("id"), str)
                or client.amd_notices != {ready_marker(amd[0]["id"])}):
            return finish("dry_run_incomplete" if DRY_RUN else "resize_review",
                          lines + ["AMD 历史通知与清单不一致，请人工核对，禁止补建或收尾"])
    if not DRY_RUN and states.get(AMD_SHAPE) == "missing" and AMD_QUOTA in notices:
        states[AMD_SHAPE] = "quota_paused"
    if HUNT_A1 and HUNT_AMD and found[SHAPE] and found[AMD_SHAPE]:
        if {i.get("id") for i in found[SHAPE]} & {i.get("id") for i in found[AMD_SHAPE]}:
            states = dict.fromkeys(found, "conflict")
    complete = states.get(AMD_SHAPE) == "ready" and states.get(SHAPE) == "ready"
    notices_ok = True
    if not HUNT_A1 and not resizing and states.get(AMD_SHAPE) == "ready":
        # One passive check at completion. Never issue A1-specific API calls.
        a1 = existing_a1(instances)
        complete = (SHAPE not in client.holds and classify(a1, SHAPE) == "ready"
                    and a1[0]["id"] != found[AMD_SHAPE][0]["id"])
        if complete and (LOCAL is not None or os.environ.get("GITHUB_ACTIONS")):
            complete = ready_marker(a1[0]["id"]) in notices
        if not complete:
            lines.append("AMD 已就绪，尚无法确认两台均已就绪，请核实 A1 及原就绪通知")
    if not DRY_RUN:
        if "ready" in states.values():
            try:
                require_live_writer()
            except HuntError as exc:
                return finish("retry", lines + [str(exc)])
        if not persist_holds(client):
            notices_ok = False
        for shape, state in states.items():
            if state != "ready":
                continue
            if not notify_ready(shape, TARGETS[shape], found[shape][0], complete):
                lines.append(f"{LABELS[shape]} 通知未确认，稍后补发")
                notices_ok = False
            elif shape in client.holds or shape in client.idle_issues:
                record = client.holds.get(shape)
                number = record.number if record else client.idle_issues[shape]
                path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues/{number}"
                status, issue = github_api("PATCH", path, {"state": "closed"})
                if status != 200 or not isinstance(issue, dict) or issue.get("state") != "closed":
                    lines.append(f"{LABELS[shape]} 创建记录未能关闭")
                    notices_ok = False
                else:
                    client.holds.pop(shape, None)
                    client.idle_issues.pop(shape, None)

    # Reconcile any new AMD before checking the one-shot followup. Never let
    # an extra A1 check fall through to the AMD launch path.
    if followup:
        try:
            followup.verify(client, states.get(AMD_SHAPE, ""))
        except HuntError as exc:
            return finish("dry_run_incomplete" if DRY_RUN else "retry", lines + [str(exc)])
        states[AMD_SHAPE] = "waiting"

    missing = [shape for shape, state in states.items() if state == "missing"]
    errors = not notices_ok
    if missing:
        try:
            ad, subnet = discover_network(client, cfg)
            # Reserve space for requests which have not appeared in either inventory yet.
            unseen = sum(state == "pending" and not found[shape] for shape, state in states.items())
            # Preserve the storage allowance for unresolved requests from a paused target.
            unseen += len(client.holds.keys() - states.keys())
            check_storage(client, cfg, ad, len(missing) + unseen)
        except HuntError as exc:
            lines.append(str(exc))
            errors = True
        else:
            for shape in missing:
                try:
                    states[shape] = attempt_target(client, cfg, shape, ad, subnet)
                except HuntError as exc:
                    errors = True
                    lines.append(f"{LABELS[shape]}：{exc}")
                    if client.retry_after:
                        break

    client.amd_result = states.get(AMD_SHAPE, "")
    for shape, state in states.items():
        if state == "conflict":
            errors = True
            lines.append(f"{LABELS[shape]} 实例冲突、停机或信息不全，请人工核实，禁止重复创建")
        else:
            lines.append(f"{LABELS[shape]}：{state}")
    if mode == "invalid":
        lines.append("A1_RESIZE_MODE 必须为 off、plan 或 apply，已阻止扩容")
        if DRY_RUN:
            return finish("dry_run_incomplete", lines)
        if states.get(AMD_SHAPE) == "ready" and notices_ok:
            return finish("resize_review", lines)
    if mode in ("plan", "apply") and not errors and not client.retry_after:
        amd_state = states[AMD_SHAPE]
        if amd_state == "ready":
            return run_resize(client, cfg, instances, found[AMD_SHAPE][0]["id"], notices, lines)
        if amd_state == "quota_paused":
            notices.add(AMD_QUOTA)
        if amd_state in ("no_capacity", "quota_paused", "waiting") or (DRY_RUN and amd_state == "checked"):
            return run_resize(client, cfg, instances, None, notices, lines)
    if DRY_RUN:
        for shape in client.holds:
            lines.append(f"{LABELS[shape]} 仍有待核实提醒")
        incomplete = errors or "pending" in states.values() or bool(client.holds)
        return finish("dry_run_incomplete" if incomplete else "dry_run_ok", lines + ["未创建或修改实例"])
    if complete and notices_ok:
        if disable_workflow():
            return finish("already_exists", lines + ["目标均为 RUNNING，已停用工作流"])
        lines.append("停用未确认，将重试")
        errors = True
    if not HUNT_A1 and states.get(AMD_SHAPE) == "ready" and not complete and notices_ok:
        return finish("amd_ready", lines + ["保留每小时定时复查，停止本轮自派发"])
    if HUNT_A1 and not HUNT_AMD and states[SHAPE] == "ready" and notices_ok:
        return finish("a1_ready", lines + ["AMD 已禁用，保留工作流"])
    if client.retry_after:
        return finish("rate_limited", lines)
    if errors:
        return finish("retry", lines)
    if "quota_paused" in states.values():
        return finish("quota_paused", lines)
    return finish("pending" if "pending" in states.values() else "no_capacity", lines)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HuntError as exc:
        print(f"::error::{exc}")
        write_summary(f"## 运行失败\n\n{exc}\n")
        raise SystemExit(2)
