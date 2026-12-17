"""GitHub REST transport and paginated, bot-only issue lookup."""

import json
import os
import urllib.error
import urllib.request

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


def find_marker(api, path: str, marker: str) -> dict | None:
    """Also check closed notifications, without reopening or modifying them."""
    for page in range(1, 21):
        status, issues = api("GET", f"{path}?state=all&per_page=100&page={page}")
        if status != 200 or not isinstance(issues, list):
            raise HuntError(f"查询 GitHub 就绪通知失败（HTTP {status}）")
        for issue in issues:
            if bot_issue(issue) and marker in (issue.get("body") or ""):
                return issue
        if len(issues) < 100:
            return None
    raise HuntError("GitHub Issue 列表未查完，跳过本次通知以免重复")
