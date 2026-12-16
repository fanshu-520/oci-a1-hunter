#!/usr/bin/env python3
"""Hunt Always Free OCI instances in ap-singapore-1: one Ampere A1 plus
one AMD E2.1.Micro (separate Always Free allowances, shared 200 GB storage).

Only a fresh inventory can confirm completion. Treat ambiguous submissions as
pending until reconciliation, and fail closed on incomplete cost checks.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

REGION = "ap-singapore-1"
SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GBS = 12
# Try the full Always Free size first; if the host has no room for it,
# fall back to 1 OCPU / 6 GB in the same attempt (Kenny, 2026-12-16).
# A 1/6 instance can be resized to 2/12 later when capacity allows.
A1_TIERS = [(OCPUS, MEMORY_GBS), (1, 6)]
BOOT_VOLUME_GBS = 50
DISPLAY_NAME = os.environ.get("OCI_DISPLAY_NAME", "kenny-a1-sg").strip() or "kenny-a1-sg"
AMD_SHAPE = "VM.Standard.E2.1.Micro"
AMD_DISPLAY_NAME = (
    os.environ.get("OCI_AMD_DISPLAY_NAME", "kenny-amd-sg").strip() or "kenny-amd-sg"
)
HUNT_AMD = os.environ.get("HUNT_AMD", "true").strip().lower() not in {"0", "false", "no"}
# Kenny paused A1 hunting on 2026-12-16 after grabbing 1 OCPU/6 GB;
# the workflow sets HUNT_A1=false so only AMD is checked/created.
HUNT_A1 = os.environ.get("HUNT_A1", "true").strip().lower() not in {"0", "false", "no"}
OS_NAME = os.environ.get("OCI_OS_NAME", "Canonical Ubuntu").strip() or "Canonical Ubuntu"
OS_VERSION = os.environ.get("OCI_OS_VERSION", "24.04").strip() or "24.04"
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}
CAPACITY_PRECHECK = os.environ.get("OCI_CAPACITY_PRECHECK", "true").strip().lower() not in {
    "0",
    "false",
    "no",
}
# GitHub schedule triggers are often delayed or dropped, so one run can loop
# internally: keep retrying while there is no capacity, up to this many
# minutes (0 = single attempt, the default for manual/dry runs).
LOOP_MINUTES = float(os.environ.get("HUNT_LOOP_MINUTES", "0") or 0)
RETRY_SECONDS = int(os.environ.get("HUNT_RETRY_SECONDS", "120") or 120)
LAST_STATUS = ""

IAAS_HOST = f"iaas.{REGION}.oraclecloud.com"
IDENTITY_HOST = f"identity.{REGION}.oci.oraclecloud.com"


class HuntError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    tenancy_ocid: str
    user_ocid: str
    fingerprint: str
    private_key_pem: str
    compartment_ocid: str
    subnet_ocid: str
    image_ocid: str
    availability_domain: str
    ssh_public_key: str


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


def load_config() -> Config:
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
        private_key_pem=normalize_private_key(required_env("OCI_PRIVATE_KEY_PEM")),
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


def write_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown.rstrip() + "\n")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise HuntError(f"OCI API 返回了重定向（HTTP {code}），已拒绝跟随")


class OciClient:
    def __init__(self, cfg: Config, key_path: Path):
        self.cfg = cfg
        self.key_path = key_path
        self.opener = urllib.request.build_opener(NoRedirect())
        self.retry_after = 0
        self.pending: set[str] = set()
        self.holds: dict[str, int] = {}
        self.known_ids: dict[str, str] = {}

    def _sign(self, signing_string: str) -> str:
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(self.key_path)],
            input=signing_string.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            raise HuntError("openssl 签名失败：私钥可能损坏或与指纹不匹配")
        return base64.b64encode(proc.stdout).decode("ascii")

    def request(
        self,
        method: str,
        host: str,
        path: str,
        query: dict | None = None,
        body: dict | None = None,
        extra_headers: dict | None = None,
    ) -> tuple[int, object, dict]:
        query = {k: str(v) for k, v in (query or {}).items() if v not in (None, "")}
        query_string = urllib.parse.urlencode(query)
        target = path + (f"?{query_string}" if query_string else "")
        url = f"https://{host}{target}"
        date = format_datetime(datetime.now(timezone.utc), usegmt=True)

        body_bytes = b""
        signed_headers = ["date", "(request-target)", "host"]
        signing_lines = [
            f"date: {date}",
            f"(request-target): {method.lower()} {target}",
            f"host: {host}",
        ]
        headers = {
            "date": date,
            "host": host,
            "accept": "application/json",
            "user-agent": "oci-a1-hunter/1.0",
        }
        if method.upper() in {"POST", "PUT", "PATCH"}:
            body_bytes = json.dumps(body or {}, separators=(",", ":")).encode("utf-8")
            content_sha = base64.b64encode(hashlib.sha256(body_bytes).digest()).decode("ascii")
            headers["content-type"] = "application/json"
            headers["content-length"] = str(len(body_bytes))
            headers["x-content-sha256"] = content_sha
            signed_headers += ["content-length", "content-type", "x-content-sha256"]
            signing_lines += [
                f"content-length: {len(body_bytes)}",
                "content-type: application/json",
                f"x-content-sha256: {content_sha}",
            ]

        signature = self._sign("\n".join(signing_lines))
        key_id = f"{self.cfg.tenancy_ocid}/{self.cfg.user_ocid}/{self.cfg.fingerprint}"
        headers["authorization"] = (
            'Signature version="1",'
            f'keyId="{key_id}",'
            'algorithm="rsa-sha256",'
            f'headers="{" ".join(signed_headers)}",'
            f'signature="{signature}"'
        )
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(
            url,
            data=body_bytes if method.upper() in {"POST", "PUT", "PATCH"} else None,
            headers=headers,
            method=method.upper(),
        )
        try:
            try:
                response = self.opener.open(req, timeout=30)
            except urllib.error.HTTPError as exc:
                response = exc
            with response as resp:
                return resp.status, parse_json(resp.read()), dict(resp.headers.items())
        except (OSError, http.client.HTTPException) as exc:
            raise HuntError(f"连接 OCI API 失败：{exc.__class__.__name__}") from exc

    def list_all(
        self, host: str, path: str, query: dict | None = None
    ) -> list[dict]:
        items: list[dict] = []
        page = ""
        for _ in range(20):
            q = dict(query or {})
            q.setdefault("limit", 100)
            if page:
                q["page"] = page
            status, data, headers = self.request("GET", host, path, query=q)
            if status == 429:
                throttled(self, headers)
            if status != 200 or not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
                raise HuntError(f"OCI 列表请求失败：{describe_error(status, data)}")
            items.extend(data)
            page = next((v for k, v in headers.items() if k.lower() == "opc-next-page"), "")
            if not page:
                return items
        raise HuntError("OCI 列表超过分页上限，无法确认结果完整")


def parse_json(raw: bytes) -> object:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {"message": raw.decode("utf-8", errors="replace")[:500]}


PUBLIC_ERROR_CODES = {
    "CannotParseRequest", "IncorrectState", "InternalError", "InvalidParameter",
    "LimitExceeded", "MissingParameter", "NotAuthenticated", "NotAuthorized",
    "NotAuthorizedOrNotFound", "NotFound", "QuotaExceeded", "ServiceUnavailable",
    "TooManyRequests",
}


def describe_error(status: int, data: object) -> str:
    # OCI error messages can echo request fields. Do not publish raw responses.
    code = data.get("code") if isinstance(data, dict) else None
    if isinstance(code, str) and code in PUBLIC_ERROR_CODES:
        return f"HTTP {status} {code}"
    return f"HTTP {status}"


def check_root_a1(client: OciClient, cfg: Config) -> None:
    """A1 instances in the root compartment share this tenancy's allowance."""
    try:
        instances = client.list_all(
            IAAS_HOST, "/20160918/instances", {"compartmentId": cfg.tenancy_ocid}
        )
    except HuntError as exc:
        raise HuntError(f"无法核实根区间的 A1 用量：{exc}") from exc
    for inst in instances:
        if str(inst.get("lifecycleState")).upper() == "TERMINATED":
            continue
        shape = inst.get("shape")
        if not isinstance(shape, str) or not shape.strip():
            raise HuntError("根区间实例规格未知，无法核实 A1 用量")
        if shape == SHAPE:
            raise HuntError("根区间已有 A1，暂停创建 A1 以免超额")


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


def is_capacity_error(status: int, data: object) -> bool:
    if status not in (400, 409, 500, 503) or not isinstance(data, dict):
        return False
    if data.get("code") in ("OutOfHostCapacity", "OutOfCapacity"):
        return True
    text = str(data.get("message", "")).lower()
    return "out of host capacity" in text or "out of capacity" in text


def active_instances(instances: list[dict]) -> list[dict]:
    return [
        inst
        for inst in instances
        if str(inst.get("lifecycleState", "")).upper() != "TERMINATED"
    ]


def existing_a1(instances: list[dict]) -> list[dict]:
    return [
        inst
        for inst in active_instances(instances)
        if inst.get("shape") == SHAPE or inst.get("displayName") == DISPLAY_NAME
    ]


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


def existing_amd(instances: list[dict]) -> list[dict]:
    return [
        inst
        for inst in active_instances(instances)
        if inst.get("shape") == AMD_SHAPE or inst.get("displayName") == AMD_DISPLAY_NAME
    ]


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


def github_api(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        return 0, {}
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={
            "authorization": f"Bearer {token}",
            "accept": "application/vnd.github+json",
            "content-type": "application/json",
            "user-agent": "oci-a1-hunter/1.0",
            "x-github-api-version": "2022-11-28",
        },
        method=method,
    )
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=30) as resp:
            return resp.status, parse_json(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except Exception:
        return 0, {}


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
    digest = hashlib.sha256(instance_id.encode()).hexdigest()
    marker = f"<!-- oci-a1-hunter:{digest} -->"
    complete = "<!-- oci-a1-hunter:complete -->"
    note = (
        f"目标实例均已运行。请查看运行摘要，确认工作流停用后按 README 清单收尾。\n\n{complete}"
        if final else "仍需确认另一台实例，请保留 API 密钥。"
    )
    payload = {
        "title": f"新加坡 {label} 已就绪：{display_name}",
        "body": f"- 名称：`{display_name}`\n- 规格：`{shape}` {size}\n"
                f"- 状态：`RUNNING`\n\n{note}\n\n{marker}",
    }
    path = f"/repos/{repo}/issues"
    for page in range(1, 21):
        status, issues = github_api("GET", f"{path}?state=all&per_page=100&page={page}")
        if status != 200 or not isinstance(issues, list):
            print(f"::warning::查询 GitHub Issue 失败（HTTP {status}），稍后重试。")
            return False
        for issue in issues:
            if "pull_request" in issue or (issue.get("user") or {}).get("login") != "github-actions[bot]":
                continue
            body = issue.get("body") or ""
            if marker not in body:
                continue
            if not final or complete in body:
                return True
            status, _ = github_api("PATCH", f"{path}/{issue['number']}", payload)
            if status != 200:
                print(f"::warning::更新 GitHub Issue 失败（HTTP {status}），稍后重试。")
                return False
            return True
        if len(issues) < 100:
            status, _ = github_api("POST", path, payload)
            if status != 201:
                print(f"::warning::创建 GitHub Issue 失败（HTTP {status}），稍后重试。")
                return False
            return True
    print("::warning::GitHub Issue 列表未查完，跳过本次通知以免重复。")
    return False


def disable_workflow() -> bool:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" not in repo:
        return False
    status, _ = github_api("PUT", f"/repos/{repo}/actions/workflows/hunt.yml/disable")
    if status not in (200, 204):
        print(f"::warning::自动停用工作流失败（HTTP {status}），稍后重试。")
        return False
    print("已自动停用定时工作流。")
    return True


def main() -> int:
    cfg = load_config()
    print(
        f"区域 {REGION}"
        + (f"，A1 {SHAPE} {OCPUS} OCPU / {MEMORY_GBS} GB" if HUNT_A1 else "，A1 已暂停检测")
        + (f"，AMD {AMD_SHAPE} 1/8 OCPU / 1 GB" if HUNT_AMD else "")
        + f"，启动盘各 {BOOT_VOLUME_GBS} GB"
    )
    print(f"目标 compartment：{mask_ocid(cfg.compartment_ocid)}，dry_run={DRY_RUN}")

    key_fd, key_name = tempfile.mkstemp(prefix="oci-key-", suffix=".pem")
    key_path = Path(key_name)
    try:
        os.fchmod(key_fd, 0o600)
        with os.fdopen(key_fd, "w", encoding="utf-8") as fh:
            fh.write(cfg.private_key_pem)
        client = OciClient(cfg, key_path)
        deadline = time.monotonic() + LOOP_MINUTES * 60
        attempt = 0
        while True:
            attempt += 1
            result = run(client, cfg)
            remaining = deadline - time.monotonic()
            if DRY_RUN or LAST_STATUS not in RETRY_STATES:
                return result
            wait = max(1, RETRY_SECONDS, client.retry_after)
            if remaining < wait:
                # Never shorten a requested cooldown just to squeeze in one more POST.
                if client.retry_after:
                    time.sleep(min(client.retry_after, max(0, remaining) + 300))
                if not persist_holds(client):
                    set_output("status", "hold_failed")
                    raise HuntError("无法保存待核实提醒，停止自派发，请立即检查实例及 Issues 权限")
                return result
            print(f"第 {attempt} 次检查：{LAST_STATUS}，{wait} 秒后复查。", flush=True)
            time.sleep(wait)
    finally:
        try:
            key_path.write_bytes(b"\0" * max(1, key_path.stat().st_size))
        except OSError:
            pass
        key_path.unlink(missing_ok=True)


def capacity_status(
    client: OciClient, cfg: Config, ad: str, shape: str, shape_config: dict | None
) -> str:
    """Only an explicit permission denial may skip the optional precheck."""
    if not CAPACITY_PRECHECK:
        if DRY_RUN:
            raise HuntError("容量预检被禁用")
        return "unknown"
    availability_req: dict = {"instanceShape": shape}
    if shape_config:
        availability_req["instanceShapeConfig"] = shape_config
    status, data, headers = client.request(
        "POST",
        IAAS_HOST,
        "/20160918/computeCapacityReports",
        body={
            "availabilityDomain": ad,
            "compartmentId": cfg.tenancy_ocid,
            "shapeAvailabilities": [availability_req],
        },
    )
    if status == 429:
        throttled(client, headers)
    if status == 403 and not DRY_RUN:
        print("::warning::无权限获取容量报告，将以实际创建响应为准。")
        return "unknown"
    if status != 200 or not isinstance(data, dict):
        raise HuntError(f"容量预检失败：{describe_error(status, data)}")
    items = data.get("shapeAvailabilities")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise HuntError("容量报告缺少有效的规格数据")
    availability = items[0].get("availabilityStatus")
    count = items[0].get("availableCount")
    if availability == "OUT_OF_HOST_CAPACITY":
        return "no_capacity"
    if availability == "HARDWARE_NOT_SUPPORTED":
        raise HuntError("该可用域不支持此规格")
    # Singapore reports AVAILABLE without availableCount. Only an explicit zero
    # rules out an attempt. Instance readiness still requires a fresh RUNNING record.
    if availability != "AVAILABLE" or (count is not None and (type(count) is not int or count < 0)):
        raise HuntError("容量报告状态或数量不明确")
    return "no_capacity" if count == 0 else "available"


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
        print(f"使用指定镜像（{shape}）：{mask_ocid(override_ocid)}")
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
    print(f"自动选用镜像（{shape}）：{mask_ocid(image_id)}")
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
    if status == 429:
        throttled(client, headers)
    if (status in (200, 201) and isinstance(data, dict)
            and isinstance(data.get("id"), str) and data["id"].strip()):
        return "accepted", data
    if status >= 400 and is_capacity_error(status, data):
        return "no_capacity", {}
    if status >= 500 or status == 408 or status < 400:
        return "uncertain", {"status": status}
    raise HuntError(f"创建失败：{describe_error(status, data)}")


RETRY_STATES = {"no_capacity", "rate_limited", "pending", "retry"}
TARGETS = {SHAPE: DISPLAY_NAME, AMD_SHAPE: AMD_DISPLAY_NAME}
LABELS = {SHAPE: "A1", AMD_SHAPE: "AMD"}


def throttled(client: OciClient, headers: dict) -> None:
    value = next((str(v) for k, v in headers.items() if k.lower() == "retry-after"), "")
    try:
        if value.isdecimal():
            seconds = int(value)
        else:
            seconds = int(parsedate_to_datetime(value).timestamp() - time.time()) + 1
    except (ValueError, TypeError, OverflowError):
        seconds = RETRY_SECONDS
    client.retry_after = max(1, seconds, RETRY_SECONDS)
    raise HuntError("OCI 限流（HTTP 429），暂停本次请求")


def hold_marker(shape: str) -> str:
    return f"<!-- oci-a1-hunter:verify-{LABELS[shape]} -->"


def read_holds() -> dict[str, int]:
    """Unresolved bot alerts must block the affected target across fresh runners."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return {}
    path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues"
    status, issues = github_api("GET", f"{path}?creator=github-actions%5Bbot%5D&state=open&per_page=100")
    if status != 200 or not isinstance(issues, list) or len(issues) >= 100:
        raise HuntError("无法确认是否有待核实的创建请求，暂停创建")
    holds = {}
    for issue in issues:
        if "pull_request" in issue or (issue.get("user") or {}).get("login") != "github-actions[bot]":
            continue
        for shape in TARGETS:
            if hold_marker(shape) in (issue.get("body") or ""):
                holds[shape] = issue["number"]
    return holds


def refresh_holds(client: OciClient) -> None:
    holds = read_holds()
    # A missing list item alone is not sufficient evidence of a manual resolution.
    for shape in client.holds.keys() - holds.keys():
        path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues/{client.holds[shape]}"
        status, issue = github_api("GET", path)
        if status == 200 and isinstance(issue, dict) and issue.get("state") == "closed":
            client.pending.discard(shape)
            client.known_ids.pop(shape, None)
        else:
            holds[shape] = client.holds[shape]
    client.holds = holds


def persist_holds(client: OciClient) -> bool:
    """Persist only unresolved requests. Never publish tokens, IDs or API responses."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return True
    for shape in client.pending - client.holds.keys():
        status, issue = github_api("POST", f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues", {
            "title": f"{LABELS[shape]} 创建结果待核实，已暂停重复创建",
            "body": "工作流将继续核实实例状态。确认实例运行后会自动关闭此提醒。"
                    "若控制台已确认请求失败且没有在途实例，请关闭此提醒以恢复尝试。\n\n"
                    + hold_marker(shape),
        })
        if status == 201 and isinstance(issue, dict) and issue.get("number"):
            client.holds[shape] = issue["number"]
        else:
            write_summary("⚠️ 无法保存待核实提醒，请立即检查 OCI 实例和 GitHub Issues 权限。")
    return client.pending <= client.holds.keys()


def inventory(client: OciClient, cfg: Config) -> list[dict]:
    items = client.list_all(IAAS_HOST, "/20160918/instances", {"compartmentId": cfg.compartment_ocid})
    if any(not i.get("shape") or not i.get("displayName") or not isinstance(i.get("id"), str)
           for i in active_instances(items)):
        raise HuntError("目标区间实例列表不完整，暂停创建")
    return items


def classify(matches: list[dict], shape: str) -> str:
    if not matches:
        return "missing"
    inst = matches[0]
    if (len(matches) != 1 or inst.get("shape") != shape
            or inst.get("displayName") != TARGETS[shape]
            or not isinstance(inst.get("id"), str) or not inst["id"].strip()):
        return "conflict"
    state = inst.get("lifecycleState")
    if state in ("PROVISIONING", "STARTING", "MOVING", "TERMINATING"):
        return "pending"
    if state != "RUNNING":
        return "conflict"
    if shape == SHAPE:
        size = inst.get("shapeConfig")
        if not isinstance(size, dict) or (size.get("ocpus"), size.get("memoryInGBs")) not in A1_TIERS:
            return "conflict"
    return "ready"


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
        cap = capacity_status(client, cfg, ad, shape, size)
        print(f"{LABELS[shape]} {size or ''} 容量预检：{cap}")
        if DRY_RUN or cap == "no_capacity":
            continue
        # The initial snapshot may be stale after prechecks or a failed full-size launch.
        existing = existing_a1 if arm else existing_amd
        if existing(inventory(client, cfg)):
            client.pending.add(shape)
            return "pending"
        outcome, data = launch_instance(client, cfg, ad, subnet, image, shape, TARGETS[shape], size)
        if outcome == "no_capacity":
            continue
        client.pending.add(shape)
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
    set_output("status", status)
    write_summary(f"## 本次检查 · {status}\n\n" + "\n".join(f"- {line}" for line in lines))
    print(f"本次检查：{status}。{'；'.join(lines)}", flush=True)
    return 2 if status == "dry_run_incomplete" else 0


def run(client: OciClient, cfg: Config) -> int:
    client.retry_after = 0
    lines: list[str] = []
    try:
        instances = inventory(client, cfg)
        refresh_holds(client)
    except HuntError as exc:
        status = "rate_limited" if client.retry_after else "retry"
        return finish("dry_run_incomplete" if DRY_RUN else status, [str(exc)])

    if not HUNT_A1 and not HUNT_AMD:
        raise HuntError("HUNT_A1 与 HUNT_AMD 不能同时关闭")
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
    if HUNT_A1 and HUNT_AMD and found[SHAPE] and found[AMD_SHAPE]:
        if {i.get("id") for i in found[SHAPE]} & {i.get("id") for i in found[AMD_SHAPE]}:
            states = dict.fromkeys(found, "conflict")
    complete = HUNT_AMD and all(s == "ready" for s in states.values())
    notices_ok = True
    if not DRY_RUN:
        if not persist_holds(client):
            notices_ok = False
        for shape, state in states.items():
            if state != "ready":
                continue
            if not notify_ready(shape, TARGETS[shape], found[shape][0], complete):
                lines.append(f"{LABELS[shape]} 通知未确认，稍后补发")
                notices_ok = False
            elif shape in client.holds:
                path = f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues/{client.holds[shape]}"
                if github_api("PATCH", path, {"state": "closed"})[0] != 200:
                    lines.append(f"{LABELS[shape]} 待核实提醒未能关闭")
                    notices_ok = False
                else:
                    del client.holds[shape]

    missing = [shape for shape, state in states.items() if state == "missing"]
    errors = not notices_ok
    if missing:
        try:
            ad, subnet = discover_network(client, cfg)
            # Reserve space for requests which have not appeared in either inventory yet.
            unseen = sum(state == "pending" and not found[shape] for shape, state in states.items())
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

    for shape, state in states.items():
        if state == "conflict":
            errors = True
            lines.append(f"{LABELS[shape]} 实例冲突、停机或信息不全，请人工核实，禁止重复创建")
        else:
            lines.append(f"{LABELS[shape]}：{state}")
    if DRY_RUN:
        incomplete = errors or "pending" in states.values()
        return finish("dry_run_incomplete" if incomplete else "dry_run_ok", lines + ["未创建实例"])
    if complete and notices_ok:
        if disable_workflow():
            return finish("already_exists", lines + ["目标均为 RUNNING，已停用工作流"])
        lines.append("停用未确认，将重试")
        errors = True
    if HUNT_A1 and not HUNT_AMD and states[SHAPE] == "ready" and notices_ok:
        return finish("a1_ready", lines + ["AMD 已禁用，保留工作流"])
    if client.retry_after:
        return finish("rate_limited", lines)
    if errors:
        return finish("retry", lines)
    return finish("pending" if "pending" in states.values() else "no_capacity", lines)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HuntError as exc:
        print(f"::error::{exc}")
        write_summary(f"## 运行失败\n\n{exc}\n")
        raise SystemExit(2)
