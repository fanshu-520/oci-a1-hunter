"""GitHub REST transport and paginated, bot-only issue lookup."""

import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterator

from .oci import HuntError, NoRedirect, parse_json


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


def bot_issue(issue: dict) -> bool:
    return "pull_request" not in issue and (issue.get("user") or {}).get("login") == "github-actions[bot]"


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
