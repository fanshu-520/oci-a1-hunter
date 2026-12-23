"""Signed OCI transport, inventory and capacity checks shared by both stages."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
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
# Historical launch tiers only. In-place resizing never launches another A1.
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


class SigningError(HuntError):
    """Local signing failed before this request could reach the network."""


class TemporaryReadError(HuntError):
    """Interrupted GET or HTTP 503. Never evidence of a failed write."""


class ResolutionError(HuntError):
    """The first direct connection did not produce a socket for this write."""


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


_CREATE_CONNECTION = socket.create_connection


class _InstanceHTTPS(urllib.request.HTTPSHandler):
    """Keep urllib's direct HTTPS transport and observe only its first socket acquisition."""

    def do_open(self, http_class, req, **kwargs):
        first = getattr(req, "_instance_write", False)
        req._instance_write = False
        req._resolution_error = None
        if (not first or req.host != IAAS_HOST or req.has_proxy() or getattr(req, "_tunnel_host", True)
                or http_class is not http.client.HTTPSConnection):
            return super().do_open(http_class, req, **kwargs)

        def connection(host, **options):
            conn = http_class(host, **options)

            def initial_socket(address, timeout, source_address):
                # Consume the hook before the first attempt. Never classify TLS,
                # a reconnect, a response read, or a generic URLError as unsent.
                conn._create_connection = _CREATE_CONNECTION
                if (address != (IAAS_HOST, 443) or source_address is not None
                        or conn.sock is not None or getattr(conn, "_tunnel_host", True)):
                    return _CREATE_CONNECTION(address, timeout, source_address)
                try:
                    return _CREATE_CONNECTION(address, timeout, source_address)
                except socket.gaierror:
                    req._resolution_error = ResolutionError("直连域名解析失败，未发送 OCI 请求")
                    raise req._resolution_error from None

            # Unsupported or replaced transports keep the ordinary ambiguous path.
            if getattr(conn, "_create_connection", None) is _CREATE_CONNECTION:
                conn._create_connection = initial_socket
            return conn

        return super().do_open(connection, req, **kwargs)


class OciClient:
    def __init__(self, cfg: Config, key_path: Path):
        self.cfg = cfg
        self.key_path = key_path
        self.opener = urllib.request.build_opener(NoRedirect(), _InstanceHTTPS())
        self.retry_after = 0
        self.on_throttle = None
        self.pending: set[str] = set()
        self.holds: dict[str, LaunchRecord] = {}
        self.idle_issues: dict[str, int] = {}
        self.known_ids: dict[str, str] = {}
        self.resize_record = None

    def _sign(self, signing_string: str) -> str:
        # Signing finishes before the transport is invoked.
        try:
            proc = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", str(self.key_path)],
                input=signing_string.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise SigningError("本机 OpenSSL 签名未能完成，未发送 OCI 请求") from None
        if proc.returncode != 0 or not proc.stdout:
            raise SigningError("本机 OpenSSL 签名失败，未发送 OCI 请求")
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
        req._instance_write = host == IAAS_HOST and (
            (method == "POST" and path == "/20160918/instances")
            or (method == "PUT" and path.startswith("/20160918/instances/")))
        summary = getattr(self, "summary", None)
        status = data = None
        response_headers = {}
        if summary is not None:
            summary.start_request()
        try:
            try:
                response = self.opener.open(req, timeout=30)
            except urllib.error.HTTPError as exc:
                response = exc
            with response as resp:
                status = resp.status
                # HTTPMessage preserves duplicate fields that dict() would collapse.
                fields = [(k, v.strip(" \t") if k.lower() in ("opc-work-request-id", "opc-next-page") else v)
                          for k, v in resp.headers.items()]
                work = [v for k, v in fields if k.lower() == "opc-work-request-id"]
                if sum(k.lower() == "etag" for k, _ in fields) > 1:
                    fields = [(name, value) for name, value in fields if name.lower() != "etag"]
                response_headers = dict(fields)
                if status == 429:
                    pauses = [v for k, v in fields if k.lower() == "retry-after"]
                    if len(pauses) > 1:
                        response_headers = {k: v for k, v in response_headers.items() if k.lower() != "retry-after"}
                        response_headers["Retry-After"] = str(max(_retry_seconds(v) for v in pauses))
                    # A slow or truncated response body must not postpone the VPS deadline.
                    note_throttle(self, response_headers)
                elif status == 503:
                    # A plain 503 is not a throttle. Honor an explicit service pause
                    # before reading the body, even when it later confirms a miss.
                    wait = max((_retry_seconds(v, invalid=0) for k, v in fields
                                if k.lower() == "retry-after"), default=0)
                    if wait > 0:
                        note_throttle(self, {"Retry-After": str(wait)})
                # A malformed header can hide all later fields, including a work ID.
                if getattr(resp.headers, "defects", ()):
                    if status == 429:
                        throttled(self, response_headers)
                    raise HuntError("OCI 响应头不完整，需核实原请求")
                if work and (len(work) != 1 or not work[0] or "," in work[0] or " " in work[0]
                             or not work[0].isascii() or not work[0].isprintable()):
                    if status == 429:
                        throttled(self, response_headers)
                    raise HuntError("OCI 工作请求标识不明确，需核实原请求")
                if method == "GET" and status == 200:
                    pages = [v for k, v in fields if k.lower() == "opc-next-page"]
                    if len(pages) > 1 or (pages and not pages[0].strip()):
                        raise HuntError("OCI 分页标识不明确，无法确认结果完整")
                # A trailing space on Transfer-Encoding can leave raw chunk frames in http.client.
                stream = resp.fp if isinstance(resp, urllib.error.HTTPError) else resp
                if getattr(stream, "chunked", None) is False and any(
                        token.strip().lower() == "chunked" for k, v in fields
                        if k.lower() == "transfer-encoding" for token in v.split(",")):
                    raise http.client.HTTPException("undecoded chunked response")
                raw = resp.read()
                # http.client may accept EOF before the blank line terminating
                # headers. A missing work ID cannot then be taken at face value.
                if (method in ("POST", "PUT") and path.startswith("/20160918/instances")
                        and not work and not raw and isinstance(stream, http.client.HTTPResponse)
                        and not stream.chunked):
                    lengths = [v.strip(" \t") for k, v in fields if k.lower() == "content-length"]
                    if len(lengths) != 1 or not re.fullmatch(r"0+", lengths[0]):
                        raise http.client.HTTPException("unframed empty instance response")
                data = parse_json(raw, reject_duplicates=True)
                # An error carrying instance or work details cannot establish rejection.
                # A verified work header still takes the normal reconciliation path.
                if (method in ("POST", "PUT") and path.startswith("/20160918/instances")
                        and not 200 <= status < 300 and not work and isinstance(data, dict)
                        and any(isinstance(data.get(key), str) and data[key].strip() for key in (
                            "id", "instanceId", "lifecycleState", "workRequestId", "opcWorkRequestId",
                            "opc-work-request-id"))):
                    data = None  # Preserve HTTP and throttle counts without recording a capacity miss.
                    raise HuntError("OCI 错误响应含实例或工作请求信息，保留原请求待核实")
                return status, data, response_headers
        except (ResolutionError, SigningError) as exc:
            if exc is not getattr(req, "_resolution_error", None):
                raise HuntError("OCI 请求发送情况不明，需核实原请求") from None
            summary = None  # This request never reached the socket, so it earns no attempt.
            raise
        except (OSError, http.client.HTTPException, ValueError, OverflowError, RecursionError) as exc:
            # A complete work header is enough to reconcile a PUT by ID, never to replay it.
            if (status is not None and method == "PUT" and path.startswith("/20160918/instances/")
                    and any(k.lower() == "opc-work-request-id" for k in response_headers)):
                data = None
                return status, data, response_headers
            # A 429 header still requires backoff. A truncated body must not
            # return a normal rejection that would release a pending write.
            if status == 429:
                throttled(self, response_headers)
            if status == 503:
                data = None
                error = TemporaryReadError if method == "GET" else HuntError
                raise error("OCI 响应不完整（HTTP 503），需核实原请求") from exc
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            transient = (method == "GET" and status in (None, 200) and isinstance(cause, (
                TimeoutError, ConnectionResetError, ConnectionAbortedError, http.client.IncompleteRead)))
            status = data = None
            error = TemporaryReadError if transient else HuntError
            raise error(f"连接 OCI API 失败：{exc.__class__.__name__}") from exc
        finally:
            if summary is not None:
                # A work request takes precedence over a synchronous error.
                if status is not None and not 200 <= status < 300 and any(
                        k.lower() == "opc-work-request-id" and v for k, v in response_headers.items()):
                    data = None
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
                error = TemporaryReadError if status == 503 else HuntError
                raise error(f"OCI 列表请求失败：{describe_error(status, data)}")
            items.extend(data)
            page = next((v for k, v in headers.items() if k.lower() == "opc-next-page"), "")
            if not page:
                return items
        raise HuntError("OCI 列表超过分页上限，无法确认结果完整")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    item = dict(pairs)
    if len(item) != len(pairs):
        # A second code or message must never turn an uncertain write into a rejection.
        raise ValueError("duplicate OCI JSON field")
    return item


def parse_json(raw: bytes, *, reject_duplicates: bool = False) -> object:
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object if reject_duplicates else None)
    except (UnicodeDecodeError, json.JSONDecodeError):
        # An intermediary's plain-text response cannot prove a rejected write.
        return {}


PUBLIC_ERROR_CODES = {
    "CannotParseRequest", "IncorrectState", "InternalError", "InvalidParameter",
    "LimitExceeded", "MissingParameter", "NotAuthenticated", "NotAuthorized",
    "NotAuthorizedOrNotFound", "NotFound", "QuotaExceeded", "ServiceUnavailable",
    "TooManyRequests", "OutOfHostCapacity", "OutOfCapacity",
}


def describe_error(status: int, data: object, *, shape: str = "") -> str:
    # OCI error messages can echo request fields. Do not publish raw responses.
    code = data.get("code") if isinstance(data, dict) else None
    label = f"HTTP {status}"
    if isinstance(code, str) and code in PUBLIC_ERROR_CODES:
        label += f" {code}"
    if is_capacity_error(status, data, shape=shape):
        label += " | CAPACITY_EXHAUSTED"
    return label


def _retry_seconds(value: str, *, invalid: int | None = None) -> int:
    value = value.strip()
    try:
        if re.fullmatch(r"[0-9]+(?:[ \t]*,[ \t]*[0-9]+)*", value):
            # Compare decimal strings before int() so long zero padding stays valid.
            parts = (part.strip().lstrip("0") or "0" for part in value.split(","))
            seconds = max(parts, key=lambda s: (len(s), s))
            if len(seconds) < 12:
                return int(seconds)
            # An unrepresentable deadline must not crash the writer or re-enable it
            # after the normal short fallback. Reserve the final UTC day for backoff.
            limit = int(datetime(9999, 12, 31, tzinfo=timezone.utc).timestamp() - time.time())
            return min(int(seconds), limit) if len(seconds) == 12 else limit
        expiry = parsedate_to_datetime(value)
        if expiry.tzinfo is None:  # HTTP's legacy asctime form means GMT.
            expiry = expiry.replace(tzinfo=timezone.utc)
        return int(expiry.timestamp() - time.time()) + 1
    except (ValueError, TypeError, OverflowError, OSError):
        return RETRY_SECONDS if invalid is None else invalid


def note_throttle(client: OciClient, headers: dict) -> None:
    """Persist the pause before any release, work-record update or readback."""
    pauses = [_retry_seconds(str(v)) for k, v in headers.items() if k.lower() == "retry-after"]
    client.retry_after = max(1, RETRY_SECONDS, *pauses)
    callback = getattr(client, "on_throttle", None)
    if callback is not None:
        callback(client.retry_after)


def throttled(client: OciClient, headers: dict) -> None:
    note_throttle(client, headers)
    raise HuntError("OCI 限流（HTTP 429），暂停本次请求")


def is_quota_error(status: int | None, data: object) -> bool:
    """None denotes an asynchronous work-request error without HTTP status."""
    return (status in (None, 400, 403, 409, 412) and isinstance(data, dict)
            and data.get("code") in ("LimitExceeded", "QuotaExceeded"))


_CAPACITY_MESSAGE = re.compile(
    r"out of (?:host )?capacity"
    r"(?: for shape (?P<shape>VM\.Standard\.A1\.Flex|VM\.Standard\.E2\.1\.Micro)"
    r"(?: in availability domain [a-z0-9:_-]+)?)?\.?",
    re.IGNORECASE | re.ASCII,
)


def is_capacity_error(status: int | None, data: object, *, shape: str = "") -> bool:
    """Only explicit OCI capacity errors may release a pending request."""
    if status not in (None, 400, 409, 500, 503) or not isinstance(data, dict):
        return False
    code = data.get("code")
    message = data.get("message")
    match = _CAPACITY_MESSAGE.fullmatch(message.strip()) if isinstance(message, str) else None
    if shape and match and match["shape"] and match["shape"].lower() != shape.lower():
        return False
    if code in ("OutOfHostCapacity", "OutOfCapacity"):
        return True
    # Quota, authorization and unknown codes take precedence over the message.
    if "code" in data and code not in ("InternalError", "InternalServerError", "ServiceUnavailable"):
        return False
    return match is not None


def capacity_report(
    client: OciClient, cfg: Config, ad: str, shape: str, shape_config: dict | None,
    *, allow_forbidden: bool = False,
) -> str:
    """Read-only plans and historical launches use the capacity report."""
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


def check_amd_identity(client: OciClient, cfg: Config, item: dict, *, expected_id: str | None = None) -> None:
    """Check a matched AMD before an incomplete list or exact GET loses the evidence."""
    identity = item.get("id")
    if (isinstance(identity, str) and identity.strip() and item.get("shape") and item.get("displayName")
            and (expected_id is None or identity == expected_id)
            and item.get("compartmentId", cfg.compartment_ocid) == cfg.compartment_ocid):
        return
    remember = getattr(client, "on_amd_identity_error", None)
    if remember is not None:
        remember(client)
    raise HuntError("AMD 实例身份不完整或区间不符，暂停提交并核实")


def inventory(client: OciClient, cfg: Config) -> list[dict]:
    items = client.list_all(IAAS_HOST, "/20160918/instances", {"compartmentId": cfg.compartment_ocid})
    for item in existing_amd(items):
        check_amd_identity(client, cfg, item)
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
