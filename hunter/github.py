"""GitHub REST transport and paginated, bot-only issue lookup."""

import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterator

from .oci import HuntError, NoRedirect, parse_json


def _request(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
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


def bot_issue(issue: dict) -> bool:
    user = issue.get("user")
    return ("pull_request" not in issue and isinstance(user, dict)
            and user.get("login") == "github-actions[bot]")


# The writer is serial. Only a direct GET or a confirmed write can supply
# the before-image of a later PATCH. Never trust a paginated issue listing.
_versions: dict[str, tuple] = {}


def _version(issue: object, number: int) -> tuple | None:
    if (not isinstance(issue, dict) or not bot_issue(issue) or issue.get("number") != number
            or not issue.get("id") or not issue.get("updated_at") or issue.get("state") != "open"
            or not isinstance(issue.get("title"), str) or not isinstance(issue.get("body"), str)):
        return None
    return issue["id"], issue["updated_at"], issue["title"], issue["body"]


def _matches(issue: object, number: int, changes: dict, previous: tuple | None) -> bool:
    if (not isinstance(issue, dict) or not bot_issue(issue) or issue.get("number") != number
            or (previous and issue.get("id") != previous[0])
            or issue.get("state") != changes.get("state", "open")):
        return False
    for key, expected in changes.items():
        actual = issue.get(key)
        if key == "body" and isinstance(actual, str):
            actual = actual.replace("\r\n", "\n")
            expected = expected.replace("\r\n", "\n")
        if actual != expected:
            return False
    return True


def _writer_active(root: str) -> bool:
    sha = os.getenv("GITHUB_SHA")
    if (not sha or os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("DRY_RUN") != "false"
            or os.getenv("GITHUB_REF") != "refs/heads/main"):
        return False
    code, ref = _request("GET", root + "/git/ref/heads/main")
    if (code != 200 or not isinstance(ref, dict) or not isinstance(ref.get("object"), dict)
            or ref["object"].get("sha") != sha):
        return False
    code, flow = _request("GET", root + "/actions/workflows/hunt.yml")
    return code == 200 and isinstance(flow, dict) and flow.get("state") == "active"


def _patch_issue(root: str, path: str, number: int, changes: dict) -> tuple[int, object]:
    """Reconcile only the exact PATCH. Never replay a create, dispatch, or OCI request."""
    previous = _versions.pop(path, None)
    result = _request("PATCH", path, changes)
    for delay in (0, 2, 5, 15):
        code, issue = result
        if code == 200 and _matches(issue, number, changes, previous):
            return result
        if code not in (0, 200, 408) and not 500 <= code < 600:
            return result
        if delay:
            time.sleep(delay)
        status, current = _request("GET", path)
        if status != 200:
            if status in (0, 408) or 500 <= status < 600:
                continue
            return status, {}
        if _matches(current, number, changes, previous):
            return (200, current) if _writer_active(root) else (0, {})
        if not previous or _version(current, number) != previous:
            return 409, {}
        if delay:
            if not _writer_active(root):
                return 0, {}
            result = _request("PATCH", path, changes)
    code, issue = result
    if code == 200 and _matches(issue, number, changes, previous):
        return result
    # The last response may also have been lost.
    if code in (0, 200, 408) or 500 <= code < 600:
        status, current = _request("GET", path)
        if status == 200 and _matches(current, number, changes, previous) and _writer_active(root):
            return 200, current
    return code if code != 200 else 0, {}


def github_api(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    root = "/repos/" + os.getenv("GITHUB_REPOSITORY", "")
    collection = root + "/issues"
    match = re.fullmatch(re.escape(collection) + r"/([1-9][0-9]*)", path)
    number = int(match[1]) if match else None
    if method == "PATCH" and number and body:
        status, issue = _patch_issue(root, path, number, body)
    else:
        status, issue = _request(method, path, body)
    if method == "POST" and path == collection and status == 201 and isinstance(issue, dict):
        number = issue.get("number")
        path = f"{path}/{number}"
    if number:
        version = _version(issue, number) if status in (200, 201) else None
        if version:
            _versions[path] = version
        else:
            _versions.pop(path, None)
    return status, issue


def open_bot_issue(api, path: str, number: int) -> dict:
    """A stale listing alone must never turn a pending request back into an idle one."""
    status, issue = api("GET", f"{path}/{number}")
    if (status != 200 or not isinstance(issue, dict) or issue.get("number") != number
            or issue.get("state") != "open" or not bot_issue(issue)):
        raise HuntError("无法核实机器人记录，暂停本次提交")
    return issue


def bot_history(api, path: str) -> Iterator[dict]:
    """Read bot-authored notifications, including closed ones. Fail on truncation."""
    for page in range(1, 21):
        url = f"{path}?creator=github-actions%5Bbot%5D&state=all&per_page=100&page={page}"
        status, issues = api("GET", url)
        if status != 200 or not isinstance(issues, list) or not all(isinstance(i, dict) for i in issues):
            raise HuntError(f"查询机器人记录失败（HTTP {status}）")
        yield from (issue for issue in issues if bot_issue(issue))
        if len(issues) < 100:
            return
    raise HuntError("GitHub Issue 列表未查完，暂停操作以免重复")


def find_marker(api, path: str, marker: str) -> dict | None:
    return next((i for i in bot_history(api, path) if marker in (i.get("body") or "")), None)
