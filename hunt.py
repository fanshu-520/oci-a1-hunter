#!/usr/bin/env python3
"""Hunt Always Free OCI instances in ap-singapore-1: one Ampere A1 plus
one AMD E2.1.Micro (separate Always Free allowances, shared 200 GB storage).

Design goals:
- No third-party Python packages. Signing is done with the system `openssl`.
- Never print secrets or Authorization headers.
- Check for an existing A1 instance before every launch attempt.
- Use OCI's capacity report first, and only call LaunchInstance when the
  report says capacity is available (with a launch fallback if the report
  endpoint is not authorized for the dedicated user).
- Fixed shape: VM.Standard.A1.Flex, 2 OCPU / 12 GB, 50 GB boot volume.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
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
    compartment = os.environ.get("OCI_COMPARTMENT_OCID", "").strip() or tenancy

    if not tenancy.startswith("ocid1.tenancy."):
        raise HuntError("OCI_TENANCY_OCID 格式不对，应以 ocid1.tenancy. 开头")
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
            with self.opener.open(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, parse_json(raw), dict(resp.headers.items())
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, parse_json(raw), dict(exc.headers.items())
        except (urllib.error.URLError, TimeoutError) as exc:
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
            if status != 200 or not isinstance(data, list):
                raise HuntError(f"OCI 列表请求失败：{describe_error(status, data)}")
            items.extend(data)
            page = headers.get("opc-next-page") or headers.get("Opc-Next-Page") or ""
            if not page:
                break
        return items


def parse_json(raw: bytes) -> object:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {"message": raw.decode("utf-8", errors="replace")[:500]}


def describe_error(status: int, data: object) -> str:
    if isinstance(data, dict):
        code = str(data.get("code") or "").strip()
        message = str(data.get("message") or "").strip()
        text = f"HTTP {status}" + (f" {code}" if code else "") + (f"：{message}" if message else "")
        return text[:600]
    return f"HTTP {status}"


def is_capacity_error(status: int, data: object) -> bool:
    text = ""
    if isinstance(data, dict):
        text = f"{data.get('code', '')} {data.get('message', '')}".lower()
    return "out of host capacity" in text or "out of capacity" in text


def active_instances(instances: list[dict]) -> list[dict]:
    return [
        inst
        for inst in instances
        if str(inst.get("lifecycleState", "")).upper() not in {"TERMINATED", "TERMINATING"}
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
    names = ", ".join(str(s.get("displayName", "?")) for s in public[:10])
    raise HuntError(
        f"找到多个公网子网（{names}），无法自动判断用哪个。"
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
            if "aarch64" not in str(img.get("displayName", "")).lower()
        ]
    else:
        matching = [
            img for img in available if "aarch64" in str(img.get("displayName", "")).lower()
        ]
    candidates = matching or available
    if not candidates:
        raise HuntError(
            f"找不到 {OS_NAME} {OS_VERSION} 的 {arch} 镜像。"
            "请检查 OCI_OS_NAME / OCI_OS_VERSION，或把镜像 OCID 填到 OCI_IMAGE_OCID"
        )
    # The API was asked to sort by time created descending; keep that order.
    return candidates[0]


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
        return exc.code, parse_json(exc.read())
    except Exception:
        return 0, {}


def notify_issue(title: str, body: str) -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo or "/" not in repo:
        return
    status, _ = github_api("POST", f"/repos/{repo}/issues", {"title": title, "body": body})
    if status in (200, 201):
        print("已创建 GitHub Issue 通知你。")
    else:
        print(f"::warning::创建 GitHub Issue 通知失败（HTTP {status}），请直接看本次运行日志。")


def disable_workflow() -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo or "/" not in repo:
        return
    # Stop the schedule so it does not keep consuming Actions minutes.
    status, _ = github_api("PUT", f"/repos/{repo}/actions/workflows/hunt.yml/disable")
    if status in (200, 204):
        print("已自动停用定时工作流。")
    else:
        print(f"::warning::自动停用工作流失败（HTTP {status}），请到 Actions 页面手动停用 hunt 工作流。")


def notify_and_disable(title: str, body: str) -> None:
    notify_issue(title, body)
    disable_workflow()


def fetch_public_ip(client: OciClient, cfg: Config, instance_id: str) -> str:
    for attempt in range(6):
        try:
            attachments = client.list_all(
                IAAS_HOST,
                "/20160918/vnicAttachments",
                {"compartmentId": cfg.compartment_ocid, "instanceId": instance_id},
            )
            for att in attachments:
                vnic_id = att.get("vnicId")
                if not vnic_id:
                    continue
                status, data, _ = client.request(
                    "GET", IAAS_HOST, f"/20160918/vnics/{urllib.parse.quote(str(vnic_id), safe='')}"
                )
                if status == 200 and isinstance(data, dict) and data.get("publicIp"):
                    return str(data["publicIp"])
        except HuntError:
            pass
        if attempt < 5:
            time.sleep(10)
    return ""


def main() -> int:
    cfg = load_config()
    print(
        f"区域 {REGION}，A1 {SHAPE} {OCPUS} OCPU / {MEMORY_GBS} GB"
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
            if (
                DRY_RUN
                or LAST_STATUS not in {"no_capacity", "rate_limited"}
                or remaining <= 0
            ):
                return result
            wait = min(RETRY_SECONDS, max(1, int(remaining)))
            print(
                f"第 {attempt} 次尝试暂无容量，{wait} 秒后重试"
                f"（本轮还剩约 {int(remaining // 60)} 分钟）。",
                flush=True,
            )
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
    """Return 'available', 'no_capacity' or 'unknown' (precheck unavailable)."""
    if not CAPACITY_PRECHECK:
        return "unknown"
    availability_req: dict = {"instanceShape": shape}
    if shape_config:
        availability_req["instanceShapeConfig"] = shape_config
    status, data, _ = client.request(
        "POST",
        IAAS_HOST,
        "/20160918/computeCapacityReports",
        body={
            "availabilityDomain": ad,
            "compartmentId": cfg.tenancy_ocid,
            "shapeAvailabilities": [availability_req],
        },
    )
    if status == 200 and isinstance(data, dict):
        availabilities = data.get("shapeAvailabilities") or []
        first = availabilities[0] if availabilities else {}
        availability = str(first.get("availabilityStatus") or "").upper()
        count = first.get("availableCount")
        print(f"{shape} 容量报告：{availability or '未知'}（availableCount={count}）")
        if availability == "OUT_OF_HOST_CAPACITY":
            return "no_capacity"
        if availability == "HARDWARE_NOT_SUPPORTED":
            raise HuntError(f"容量报告显示该可用域不支持 {shape} 规格，请确认主区域和规格")
        if availability == "AVAILABLE" and isinstance(count, (int, float)) and count < 1:
            return "no_capacity"
        return "available"
    if status == 401:
        raise HuntError(
            f"容量报告鉴权失败：{describe_error(status, data)}。"
            "请检查专用用户的 OCID、指纹和私钥是否匹配"
        )
    print(
        f"::warning::{shape} 容量预检失败（{describe_error(status, data)}），"
        "将直接尝试创建；如持续出现，请检查 compute-capacity-reports 权限。"
    )
    return "unknown"


def discover_image(
    client: OciClient, cfg: Config, shape: str, arch: str, override_ocid: str
) -> tuple[str, str]:
    if override_ocid:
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
    image_id = str(image["id"])
    image_name = str(image.get("displayName") or "自动选用镜像")
    print(f"自动选用镜像（{shape}）：{image_name}（{mask_ocid(image_id)}）")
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
    """Return (outcome, data): launched / no_capacity / rate_limited / error."""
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
    status, data, _ = client.request(
        "POST",
        IAAS_HOST,
        "/20160918/instances",
        body=launch_body,
        extra_headers={"opc-retry-token": str(uuid.uuid4())},
    )
    if status in (200, 201) and isinstance(data, dict):
        return "launched", data
    if is_capacity_error(status, data):
        print(f"{shape} 创建时容量已被抢完（Out of host capacity）。")
        return "no_capacity", {}
    if status == 429:
        print(f"::warning::甲骨文 API 限流（{describe_error(status, data)}），本次跳过。")
        return "rate_limited", {}
    print(f"::warning::{shape} 创建失败：{describe_error(status, data)}")
    return "error", {"status": status, "data": data}


CLEANUP_STEPS = (
    "接下来请立即：\n"
    "1. 删除 GitHub Secrets 里的 `OCI_API_KEY`；\n"
    "2. 到甲骨文控制台删除专用用户的 API 密钥；\n"
    "3. 检查 Always Free 用量和账单，确认没有超额；\n"
    "4. 把 SSH 安全列表的来源限制为你自己的 IP。"
)
SSH_HINT = "到甲骨文控制台查看公网 IP 后，用 `ssh ubuntu@<公网IP>` 登录"


def run(client: OciClient, cfg: Config) -> int:
    # 1) Never create duplicates: A1 and AMD are hunted independently and
    #    the workflow only stops once both exist (or AMD hunting is off).
    instances = client.list_all(
        IAAS_HOST, "/20160918/instances", {"compartmentId": cfg.compartment_ocid}
    )
    a1_found = existing_a1(instances)
    amd_found = existing_amd(instances) if HUNT_AMD else []
    a1_done = bool(a1_found)
    amd_done = bool(amd_found) or not HUNT_AMD
    if a1_found:
        print(f"已存在 A1 实例 {a1_found[0].get('displayName')}，不再创建 A1。")
    if amd_found:
        print(f"已存在 AMD 实例 {amd_found[0].get('displayName')}，不再创建 AMD。")
    if a1_done and amd_done:
        set_output("status", "already_exists")
        write_summary("## 目标实例已齐\n\nA1 与 AMD 免费机都已存在，本次没有创建新实例。\n")
        if not DRY_RUN:
            notify_and_disable(
                "甲骨文新加坡免费机已齐（A1 + AMD）",
                "脚本检测到目标 compartment 里 A1 和 AMD 免费机都已存在，"
                "已自动停用定时工作流，避免重复创建。\n\n" + CLEANUP_STEPS,
            )
        return 0

    # Best-effort guard: an A1 instance elsewhere in the tenancy would share
    # the same Always Free allowance.
    if not a1_done and cfg.compartment_ocid != cfg.tenancy_ocid:
        try:
            root_instances = client.list_all(
                IAAS_HOST, "/20160918/instances", {"compartmentId": cfg.tenancy_ocid}
            )
            root_a1 = [
                inst
                for inst in active_instances(root_instances)
                if inst.get("shape") == SHAPE
            ]
            if root_a1:
                raise HuntError(
                    "根 compartment 里已有 A1 实例，继续创建可能超出 Always Free 额度，已停止。"
                    "请先确认那台机器的用途；如需继续，请把 OCI_COMPARTMENT_OCID 改为它所在的 compartment 后再评估"
                )
        except HuntError as exc:
            if "根 compartment" in str(exc):
                raise
            print("::warning::无法检查根 compartment 是否已有 A1 实例（权限不足时会出现），请自行确认账号里没有其他 A1 机器。")

    # 2) Availability domain (Singapore has one, but discover its exact name).
    ad = cfg.availability_domain
    if not ad:
        ads = client.list_all(
            IDENTITY_HOST,
            "/20160918/availabilityDomains",
            {"compartmentId": cfg.tenancy_ocid},
        )
        if not ads:
            raise HuntError("查不到可用域，请确认账号主区域确实是新加坡 ap-singapore-1")
        ad = str(ads[0].get("name") or "")
        if not ad:
            raise HuntError("可用域返回数据异常")
    print(f"可用域：{ad}")

    # 3) Subnet and image discovery for whichever shapes are still missing.
    subnet_id = cfg.subnet_ocid
    if not subnet_id:
        subnets = client.list_all(
            IAAS_HOST, "/20160918/subnets", {"compartmentId": cfg.compartment_ocid}
        )
        subnet = choose_subnet(subnets)
        subnet_id = str(subnet["id"])
        print(f"自动选用公网子网：{subnet.get('displayName')}（{mask_ocid(subnet_id)}）")
    else:
        print(f"使用指定子网：{mask_ocid(subnet_id)}")

    a1_image_id = a1_image_name = amd_image_id = amd_image_name = ""
    if not a1_done:
        a1_image_id, a1_image_name = discover_image(
            client, cfg, SHAPE, "arm", cfg.image_ocid
        )
    if not amd_done:
        amd_image_id, amd_image_name = discover_image(
            client,
            cfg,
            AMD_SHAPE,
            "x86",
            os.environ.get("OCI_AMD_IMAGE_OCID", "").strip(),
        )

    # 4) Boot-volume guard for the 200 GB Always Free block-storage allowance.
    missing = (0 if a1_done else 1) + (0 if amd_done else 1)
    try:
        volumes = client.list_all(
            IAAS_HOST,
            "/20160918/bootVolumes",
            {"compartmentId": cfg.compartment_ocid, "availabilityDomain": ad},
        )
        total_gbs = sum(
            float(v.get("sizeInGBs") or 0)
            for v in volumes
            if str(v.get("lifecycleState", "")).upper() not in {"TERMINATED", "TERMINATING"}
        )
        print(f"目标 compartment 现有启动盘合计约 {total_gbs:.0f} GB")
        if total_gbs + BOOT_VOLUME_GBS * missing > 200:
            raise HuntError(
                f"现有启动盘已约 {total_gbs:.0f} GB，再加 {BOOT_VOLUME_GBS * missing} GB 会超过 "
                "Always Free 的 200 GB 块存储额度，已停止。请先清理无用的启动盘"
            )
    except HuntError as exc:
        if "200 GB" in str(exc):
            raise
        print("::warning::无法检查现有启动盘总量，请自行确认账号块存储总量不超过 200 GB。")

    if DRY_RUN:
        # Exercise the capacity reports too, without creating anything.
        if not a1_done:
            for ocpus, memory in A1_TIERS:
                capacity_status(
                    client, cfg, ad, SHAPE, {"ocpus": ocpus, "memoryInGBs": memory}
                )
        if not amd_done:
            capacity_status(client, cfg, ad, AMD_SHAPE, None)
        set_output("status", "dry_run_ok")
        write_summary(
            "## Dry run 通过\n\n"
            f"- 可用域：`{ad}`\n"
            f"- A1：{'已有' if a1_done else f'`{SHAPE}` {OCPUS} OCPU / {MEMORY_GBS} GB，镜像 `{a1_image_name}`'}\n"
            f"- AMD：{'已有/未启用' if amd_done else f'`{AMD_SHAPE}` 1/8 OCPU / 1 GB，镜像 `{amd_image_name}`'}\n"
            "- 本次没有创建实例。\n"
        )
        print("Dry run 通过：鉴权、可用域、子网、镜像和容量检查均可执行，未创建实例。")
        return 0

    # 5) Hunt each missing shape. A1 first, then AMD. A failure on one
    #    shape must not stop hunting the other.
    rate_limited = False
    errors: list[str] = []

    if not a1_done:
        a1_errors: list[str] = []
        for ocpus, memory in A1_TIERS:
            cap = capacity_status(
                client, cfg, ad, SHAPE, {"ocpus": ocpus, "memoryInGBs": memory}
            )
            if cap == "no_capacity":
                print(f"A1 {ocpus} OCPU/{memory} GB 暂无容量。")
                continue
            outcome, data = launch_instance(
                client, cfg, ad, subnet_id, a1_image_id, SHAPE, DISPLAY_NAME,
                {"ocpus": ocpus, "memoryInGBs": memory},
            )
            if outcome == "launched":
                a1_done = True
                state = str(data.get("lifecycleState") or "PROVISIONING")
                print(f"A1 创建成功：{DISPLAY_NAME} {ocpus} OCPU/{memory} GB（{state}）")
                if data.get("id"):
                    fetch_public_ip(client, cfg, str(data["id"]))
                size_note = (
                    f"- 规格：`{SHAPE}` {ocpus} OCPU / {memory} GB\n"
                    + (
                        "- 这是降级规格（先抢到再说），后续可在容量允许时扩容到 2 OCPU/12 GB"
                        "（扩容需停机，且重启同样需要容量）。\n"
                        if (ocpus, memory) != (OCPUS, MEMORY_GBS)
                        else ""
                    )
                )
                if amd_done:
                    notify_and_disable(
                        f"✅ 甲骨文新加坡 A1 已创建：{DISPLAY_NAME}",
                        "新加坡免费 A1 机器已经抢到，AMD 也已齐，定时工作流已自动停用。\n\n"
                        f"- 名称：`{DISPLAY_NAME}`\n{size_note}- 状态：`{state}`\n- 可用域：`{ad}`\n"
                        f"- SSH：{SSH_HINT}（Ubuntu 镜像默认用户为 ubuntu）\n\n" + CLEANUP_STEPS,
                    )
                else:
                    notify_issue(
                        f"✅ 甲骨文新加坡 A1 已创建：{DISPLAY_NAME}（AMD 继续抢）",
                        "新加坡免费 A1 机器已经抢到。AMD 免费机还没抢到，工作流会继续运行，"
                        "密钥先不要删。\n\n"
                        f"- 名称：`{DISPLAY_NAME}`\n{size_note}- 状态：`{state}`\n- 可用域：`{ad}`\n"
                        f"- SSH：{SSH_HINT}（Ubuntu 镜像默认用户为 ubuntu）",
                    )
                break
            if outcome == "rate_limited":
                rate_limited = True
                break
            if outcome == "error":
                a1_errors.append(
                    f"A1 {ocpus} OCPU/{memory} GB："
                    f"{describe_error(int(data.get('status') or 0), data.get('data'))}"
                )
                continue
            # no_capacity at launch time: fall through to the smaller tier.
        if not a1_done and a1_errors:
            errors.extend(a1_errors)

    if not amd_done and not rate_limited:
        cap = capacity_status(client, cfg, ad, AMD_SHAPE, None)
        if cap == "no_capacity":
            print("AMD 暂无容量，本次不尝试创建 AMD。")
        else:
            outcome, data = launch_instance(
                client, cfg, ad, subnet_id, amd_image_id, AMD_SHAPE,
                AMD_DISPLAY_NAME, None,
            )
            if outcome == "launched":
                amd_done = True
                state = str(data.get("lifecycleState") or "PROVISIONING")
                print(f"AMD 创建成功：{AMD_DISPLAY_NAME}（{state}）")
                if data.get("id"):
                    fetch_public_ip(client, cfg, str(data["id"]))
                if a1_done:
                    notify_and_disable(
                        f"✅ 甲骨文新加坡 AMD 已创建：{AMD_DISPLAY_NAME}",
                        "AMD 免费机已经抢到，A1 也已齐，定时工作流已自动停用。\n\n"
                        f"- 名称：`{AMD_DISPLAY_NAME}`\n- 状态：`{state}`\n- 可用域：`{ad}`\n"
                        f"- SSH：{SSH_HINT}（Ubuntu 镜像默认用户为 ubuntu）\n\n" + CLEANUP_STEPS,
                    )
                else:
                    notify_issue(
                        f"✅ 甲骨文新加坡 AMD 已创建：{AMD_DISPLAY_NAME}（A1 继续抢）",
                        "AMD 免费机（VM.Standard.E2.1.Micro，1GB 内存）已经抢到，先有一台保底。"
                        "A1 还没抢到，工作流会继续运行，密钥先不要删。\n\n"
                        f"- 名称：`{AMD_DISPLAY_NAME}`\n- 状态：`{state}`\n- 可用域：`{ad}`\n"
                        f"- SSH：{SSH_HINT}（Ubuntu 镜像默认用户为 ubuntu）",
                    )
            elif outcome == "rate_limited":
                rate_limited = True
            elif outcome == "error":
                errors.append(f"AMD：{describe_error(int(data.get('status') or 0), data.get('data'))}")

    if a1_done and amd_done:
        set_output("status", "launched")
        write_summary("## 免费机已齐\n\nA1 与 AMD 都已创建，定时工作流已停用。\n")
        return 0
    if errors and not rate_limited:
        # Keep the chain alive (status stays retryable) but make the error
        # visible in the run summary for the daily report / hourly check.
        print(f"::warning::本次创建出现非容量错误：{'；'.join(errors)}")
        write_summary(
            "## 创建出现非容量错误\n\n"
            + "\n".join(f"- {e}" for e in errors)
            + "\n\n工作流会继续重试；如持续出现需排查权限或限额。\n"
        )
    set_output("status", "rate_limited" if rate_limited else "no_capacity")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HuntError as exc:
        print(f"::error::{exc}")
        write_summary(f"## 运行失败\n\n{exc}\n")
        raise SystemExit(2)
