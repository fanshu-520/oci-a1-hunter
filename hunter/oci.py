"""Signed OCI transport, inventory and capacity checks shared by both stages."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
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
# Only the historical launch path uses these sizes. Never launch the resize target.
A1_TIERS = [(OCPUS, MEMORY_GBS), (1, 6)]
BOOT_VOLUME_GBS = 50
DISPLAY_NAME = os.environ.get("OCI_DISPLAY_NAME", "kenny-a1-sg").strip() or "kenny-a1-sg"
AMD_SHAPE = "VM.Standard.E2.1.Micro"
AMD_DISPLAY_NAME = (
    os.environ.get("OCI_AMD_DISPLAY_NAME", "kenny-amd-sg").strip() or "kenny-amd-sg"
)
RETRY_SECONDS = int(os.environ.get("HUNT_RETRY_SECONDS", "120") or 120)
IAAS_HOST = f"iaas.{REGION}.oraclecloud.com"
IDENTITY_HOST = f"identity.{REGION}.oci.oraclecloud.com"


class HuntError(RuntimeError):
    pass


@dataclass(frozen=True)
class LaunchRecord:
    number: int
    digest: str = ""
    active: bool = True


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
        self.holds: dict[str, LaunchRecord] = {}
        self.idle_issues: dict[str, int] = {}
        self.known_ids: dict[str, str] = {}
        self.resize_record = None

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
        summary = getattr(self, "summary", None)
        status = data = None
        if summary is not None:
            summary.start_request()
        try:
            try:
                response = self.opener.open(req, timeout=30)
            except urllib.error.HTTPError as exc:
                response = exc
            with response as resp:
                data = parse_json(resp.read())
                status = resp.status
                return status, data, dict(resp.headers.items())
        except (OSError, http.client.HTTPException) as exc:
            raise HuntError(f"连接 OCI API 失败：{exc.__class__.__name__}") from exc
        finally:
            # A lost response is an attempt, never a confirmed submission.
            if summary is not None:
                summary.observe(method, path, status, data, shape=(body or {}).get("shape", ""))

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
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        # An intermediary's plain-text response cannot prove a rejected write.
        return {}


PUBLIC_ERROR_CODES = {
    "CannotParseRequest", "IncorrectState", "InternalError", "InvalidParameter",
    "LimitExceeded", "MissingParameter", "NotAuthenticated", "NotAuthorized",
    "NotAuthorizedOrNotFound", "NotFound", "QuotaExceeded", "ServiceUnavailable",
    "TooManyRequests", "OutOfHostCapacity", "OutOfCapacity",
}


def describe_error(status: int, data: object) -> str:
    # OCI error messages can echo request fields. Do not publish raw responses.
    code = data.get("code") if isinstance(data, dict) else None
    label = f"HTTP {status}"
    if isinstance(code, str) and code in PUBLIC_ERROR_CODES:
        label += f" {code}"
    if is_capacity_error(status, data):
        label += " | CAPACITY_EXHAUSTED"
    return label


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


def is_quota_error(status: int | None, data: object) -> bool:
    """None denotes an asynchronous work-request error without HTTP status."""
    return (status in (None, 400, 403, 409, 412) and isinstance(data, dict)
            and data.get("code") in ("LimitExceeded", "QuotaExceeded"))


_CAPACITY_MESSAGE = re.compile(
    r"out of (?:host )?capacity"
    r"(?: for shape (?:VM\.Standard\.A1\.Flex|VM\.Standard\.E2\.1\.Micro)"
    r"(?: in availability domain [a-z0-9:_-]+)?)?\.?",
    re.IGNORECASE | re.ASCII,
)


def is_capacity_error(status: int | None, data: object) -> bool:
    """Only explicit OCI capacity errors may release a pending request."""
    if status not in (None, 400, 409, 500, 503) or not isinstance(data, dict):
        return False
    code = data.get("code")
    if code in ("OutOfHostCapacity", "OutOfCapacity"):
        return True
    # Quota, authorization and unknown codes take precedence over the message.
    if "code" in data and code not in ("InternalError", "InternalServerError", "ServiceUnavailable"):
        return False
    message = data.get("message")
    return isinstance(message, str) and _CAPACITY_MESSAGE.fullmatch(message.strip()) is not None


def capacity_report(
    client: OciClient, cfg: Config, ad: str, shape: str, shape_config: dict | None,
    *, allow_forbidden: bool = False,
) -> str:
    """Resizing always needs a positive report in the original instance's domain."""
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
    if status == 403 and allow_forbidden:
        print("::warning::无权限获取容量报告，将以实际创建响应为准。")
        return "unknown"
    if status != 200 or not isinstance(data, dict):
        raise HuntError(f"容量预检失败：{describe_error(status, data)}")
    items = data.get("shapeAvailabilities")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise HuntError("容量报告缺少有效的规格数据")
    if items[0].get("instanceShape", shape) != shape:
        raise HuntError("容量报告与请求规格不匹配")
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
            raise HuntError("根区间已有 A1，暂停 A1 操作以免超额")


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


def existing_amd(instances: list[dict]) -> list[dict]:
    return [
        inst
        for inst in active_instances(instances)
        if inst.get("shape") == AMD_SHAPE or inst.get("displayName") == AMD_DISPLAY_NAME
    ]


TARGETS = {SHAPE: DISPLAY_NAME, AMD_SHAPE: AMD_DISPLAY_NAME}
LABELS = {SHAPE: "A1", AMD_SHAPE: "AMD"}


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
