"""Hand off the writer lock without waiting for the next job to start."""

import os
import re
import subprocess
import time
from datetime import datetime, timezone

from .github import github_api
from .oci import HuntError


def active(repo: str, sha: str) -> bool:
    """Distinguish explicit retirement from transient GitHub read failures."""
    for delay in (0, 5, 15):
        if delay:
            time.sleep(delay)
        status, ref = github_api("GET", f"/repos/{repo}/git/ref/heads/main")
        obj = ref.get("object") if status == 200 and isinstance(ref, dict) else None
        if not isinstance(obj, dict) or not obj.get("sha"):
            continue
        if obj["sha"] != sha:
            return False
        status, data = github_api("GET", f"/repos/{repo}/actions/workflows/hunt.yml")
        state = data.get("state") if status == 200 and isinstance(data, dict) else None
        if state == "active":
            return True
        if state in ("disabled_manually", "disabled_inactivity", "disabled_fork", "deleted"):
            return False
    raise HuntError("无法核实 main 版本或工作流状态，未续派。")


def recover(repo: str, sha: str, current: int, since: str) -> int | None:
    """Poll only for creation. This job still owns the concurrency group."""
    url = f"/repos/{repo}/actions/workflows/hunt.yml/runs?branch=main&event=workflow_dispatch&per_page=100"
    confirmed = False
    for delay in (0, 5, 15):
        if delay:
            time.sleep(delay)
        code, data = github_api("GET", url)
        runs = data.get("workflow_runs") if code == 200 and isinstance(data, dict) else None
        confirmed = isinstance(runs, list) and all(isinstance(r, dict) for r in runs)
        if not confirmed:
            continue
        # The workflow title encodes the boolean input even on API versions
        # which omit workflow_dispatch inputs from the list response.
        matches = [r for r in runs if isinstance(r, dict)
                   and type(r.get("id")) is int and r["id"] > current
                   and isinstance(r.get("created_at"), str) and r["created_at"] >= since
                   and r.get("head_branch") == "main" and r.get("head_sha") == sha
                   and r.get("event") == "workflow_dispatch" and r.get("display_title") == "正式抢机 · main"
                   and (not r.get("inputs") or isinstance(r["inputs"], dict)
                        and r["inputs"].get("dry_run") in (False, "false"))
                   and isinstance(r.get("actor"), dict) and r["actor"].get("login") == "github-actions[bot]"]
        if len(matches) > 1:
            raise HuntError("发现多个可能的续派记录，请核对 Actions。")
        if matches:
            run = matches[0]
            if run.get("status") not in ("queued", "pending", "waiting", "requested", "in_progress"):
                raise HuntError("下轮已结束或状态异常，请核对 Actions。")
            return run["id"]
    if not confirmed:
        raise HuntError("无法读取续派记录，不重复派发，请核对 Actions。")
    return None


def dispatch(repo: str, sha: str, current: int) -> int | None:
    command = ["gh", "workflow", "run", "hunt.yml", "--ref", "main", "-f", "dry_run=false", "--repo", repo]
    prefix = f"https://github.com/{repo}/actions/runs/"
    for delay in (0, 60):
        if delay:
            time.sleep(delay)
        if not active(repo, sha):
            return None
        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        except subprocess.TimeoutExpired:
            retryable = False
        except OSError:
            # The CLI could not be launched, so it could not send the request.
            retryable = True
        else:
            match = re.search(re.escape(prefix) + r"([0-9]+)\b", result.stdout)
            if result.returncode == 0 and match and int(match[1]) > current:
                return int(match[1])
            retryable = result.returncode != 0 and bool(re.search(r"\bHTTP 429\b", result.stderr))
        run_id = recover(repo, sha, current, since)
        if run_id:
            return run_id
        # Empty listings alone are never proof that a dispatch failed.
        if not retryable:
            break
    raise HuntError("无法确认下一轮已创建，请核对 Actions；保留每小时定时复查。")


def main() -> int:
    repo = os.getenv("GITHUB_REPOSITORY", "")
    sha = os.getenv("GITHUB_SHA", "")
    current = os.getenv("GITHUB_RUN_ID", "")
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_EVENT_NAME") not in ("schedule", "workflow_dispatch")
            or os.getenv("DRY_RUN") != "false" or not current.isdecimal() or not sha or "/" not in repo):
        print("::error::仅允许 main 的正式轮续派。")
        return 1
    try:
        run_id = dispatch(repo, sha, int(current))
    except HuntError as exc:
        message = str(exc)
        print(f"::error::{message}")
        result = 1
    else:
        result = 0
        if run_id:
            url = f"https://github.com/{repo}/actions/runs/{run_id}"
            message = f"下一轮已创建 [{run_id}]({url})，待核实实际执行。"
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"next_run_id={run_id}\n")
        else:
            message = "main 已更新或工作流已停用，旧轮退出，不再续派。"
        print(message)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        summary.write(f"## 续派结果\n\n{message}\n")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
