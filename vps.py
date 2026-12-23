"""Run the existing hunter on its own Oracle A1 host, without an Actions token."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import urllib.request
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import hunt
from hunter import adaptive
from hunter.github import bot_history, bot_issue
from hunter.local_journal import ISSUES, LocalJournal
from hunter.oci import HuntError, NoRedirect

REPO = "fanshu-520/oci-a1-hunter"
ROOT = "/repos/" + REPO
WORKFLOW = ROOT + "/actions/workflows/hunt.yml"
BASE_SHA = "f2bea599fead110d5fe4da529542b6be8d9826c1"
WORKFLOW_ID = 452265918
APPROVAL = Path("/etc/oci-a1-hunter.approved")
LAUNCH_TITLES = ("AMD 创建记录", "AMD 创建因配额或服务限制暂停")
RESIZE_TITLES = ("A1 原地扩容记录", "A1 扩容因配额或服务限制暂停")


def require_approval():
    """An administrator must explicitly authorize the pinned migration."""
    try:
        info = APPROVAL.lstat()
        if (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and APPROVAL.read_text(encoding="ascii").strip() == BASE_SHA):
            return
    except OSError:
        pass
    raise HuntError("未授权正式接管，仅允许只读检查")


def read_json(url, headers):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=15) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        raise HuntError(f"无法读取迁移信息（{getattr(exc, 'code', type(exc).__name__)}）") from exc


def public_api(method, path):
    if method != "GET" or not path.startswith(ROOT + "/"):
        raise HuntError("迁移只允许读取指定仓库")
    return 200, read_json("https://api.github.com" + path, {"Accept": "application/vnd.github+json",
                                                          "User-Agent": "oci-a1-hunter-migration"})


def check_source(*, takeover):
    flow = public_api("GET", WORKFLOW)[1]
    sha = public_api("GET", ROOT + "/git/ref/heads/main")[1]["object"]["sha"]
    if flow.get("id") != WORKFLOW_ID or sha != BASE_SHA:
        raise HuntError("工作流或 main 版本已变更，重新审核后再接管")
    if takeover:
        if flow.get("state") != "disabled_manually":
            raise HuntError("GitHub 工作流未手动停用，禁止接管")
        runs = public_api("GET", WORKFLOW + "/runs?per_page=100")[1]["workflow_runs"]
        if not runs or any(item.get("status") != "completed" for item in runs):
            raise HuntError("仍有工作流运行或排队，禁止接管")
    print("GitHub 抢机工作流状态", flow["state"])


def _check_resize_record(open_issues, current, host_digest):
    if current and host_digest and current.instance != host_digest:
        raise HuntError("原 A1 与扩容记录不匹配")
    # An open journal whose marker disappeared must not look like a fresh start.
    # After manual resolution a later record may take over the same role.
    for issue in open_issues:
        if issue["number"] == 5 or issue.get("title") in RESIZE_TITLES:
            if not current or current.number != issue["number"]:
                raise HuntError("A1 扩容记录状态不明")


def validate_snapshot(issues, host_id, *, takeover, recovering=False):
    indexed = {item["number"]: item for item in issues}
    if len(indexed) != len(issues) or not {2, 4, 5} <= indexed.keys():
        raise HuntError("历史记录不完整或编号重复")
    if (not all(bot_issue(i) for i in issues)
            or hunt.ready_marker(host_id) not in indexed[2]["body"]):
        raise HuntError("原 A1 的就绪通知与当前宿主不匹配")
    open_items = [i for i in issues if i["state"] == "open"]
    Runtime.check_launch_record(open_items)
    try:
        record = hunt.resize.read_record(open_items)
        _check_resize_record(open_items, record, hunt.resize.digest(host_id))
    except HuntError as exc:
        if takeover or not recovering:
            raise
        # The live loop checks the same records on every pass. Keep the AMD
        # path running while the A1 path and completion remain blocked.
        print(f"<3>{exc}，暂停扩容，继续独立核实 AMD。", flush=True)
        return None
    if takeover:
        if (any(hunt.hold_marker(s) in i["body"] for i in open_items for s in hunt.TARGETS)
                or (record and record.state not in ("idle", "quota"))):
            raise HuntError("存在未决请求，先核对 OCI 记录")
    return record


def snapshot(host_id, *, takeover):
    check_source(takeover=takeover)
    issues = list(bot_history(public_api, ISSUES))
    if takeover:
        # A list may lag the final PATCH. Read every record by number after drain.
        for index, item in enumerate(issues):
            current = public_api("GET", f"{ISSUES}/{item['number']}")[1]
            if current["number"] != item["number"] or not bot_issue(current):
                raise HuntError("无法复核机器人记录")
            issues[index] = current
        check_source(takeover=True)
    validate_snapshot(issues, host_id, takeover=takeover)
    print(f"已核对 {len(issues)} 条机器人记录及原 A1 身份")
    return issues


def identity(key, user):
    data = read_json("http://169.254.169.254/opc/v2/instance/", {"Authorization": "Bearer Oracle"})
    if (data["canonicalRegionName"] != hunt.REGION or data["shape"] != hunt.SHAPE
            or data["displayName"] != hunt.DISPLAY_NAME or not data["id"].startswith("ocid1.instance.")):
        raise HuntError("仅允许在原新加坡 A1 上运行")
    public = subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"],
                            check=True, capture_output=True, timeout=10).stdout
    fingerprint = hashlib.md5(public, usedforsecurity=False).digest().hex(":")
    os.environ.update(
        OCI_TENANCY_OCID=data["tenantId"], OCI_COMPARTMENT_OCID=data["compartmentId"],
        OCI_USER_OCID=user, OCI_FINGERPRINT=fingerprint,
        OCI_SSH_PUBLIC_KEY=data["metadata"]["ssh_authorized_keys"].strip(),
    )
    cfg = hunt.load_config(system_key=True)
    ad = data.get("availabilityDomain")
    if (not cfg.availability_domain and isinstance(ad, str)
            and re.fullmatch(r"[A-Za-z0-9]+:AP-SINGAPORE-1-AD-1", ad)):
        cfg = replace(cfg, availability_domain=ad)
    return data["id"], cfg


@contextmanager
def exclusive(state):
    import fcntl

    with (state / "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise HuntError("另一抢机进程已持有锁") from exc
        yield lock


@dataclass
class Runtime:
    journal: LocalJournal
    lock: object
    database: Path
    host_digest: str = ""

    def __post_init__(self):
        self.original = self.database.stat()
        self.last_alert = None
        self.session = object()
        self.previous_round = None
        self.probe = (hunt.ShortProbe() if os.getenv("HUNT_PROBE_15") == "true"
                      and not hunt.PROBE_BLOCKED and not self.journal.readonly else None)

    def pacing_owner(self):
        """Identity of this uninterrupted local writer. Never put it in the journal."""
        return (os.getpid(), Runtime, hunt.PreviousRound, adaptive.Pacer, self.session,
                self.journal, self.journal.db, self.database, self.lock, self.host_digest)

    def probe_idle(self, proof):
        """Read the original bot records locally once more before a shorter wait."""
        try:
            rows = list(bot_history(self.journal.api, ISSUES))
            opened = [i for i in rows if i["state"] == "open"]
            self.check_launch_record(opened, {i["number"] for i in rows})
            arm = hunt.resize.read_record(opened)
            self.check_resize_record(opened, arm)
            return (proof.amd == 4 and proof.arm.number == 5 and arm == proof.arm
                    and any(i["number"] == 4 and hunt.idle_marker(hunt.AMD_SHAPE) in i["body"]
                            and hunt.AMD_MISS in i["body"] for i in opened)
                    and not any(hunt.hold_marker(s) in i["body"] for s in hunt.TARGETS for i in opened))
        except (HuntError, OSError, KeyError, TypeError, ValueError):
            return False

    @staticmethod
    def check_launch_record(open_issues, numbers=None):
        """Reject missing or ambiguous markers before either target can write."""
        if numbers is not None and not {2, 4, 5} <= numbers:
            raise HuntError("VPS 历史记录缺失，禁止当作新安装")
        seen = False
        for issue in open_issues:
            body = issue.get("body") or ""
            if not isinstance(body, str):
                raise HuntError("本机记录正文无效，暂停提交")
            idle = body.count(hunt.idle_marker(hunt.AMD_SHAPE))
            held = body.count(hunt.hold_marker(hunt.AMD_SHAPE))
            quota, miss = hunt.AMD_QUOTA in body, hunt.AMD_MISS in body
            conflict = body.count(hunt.AMD_CONFLICT)
            known = issue["number"] == 4 or issue.get("title") in LAUNCH_TITLES
            if not (known or idle or held or quota or miss or conflict):
                continue
            # Reusing this row for AMD must never erase an A1 hold.
            if issue["number"] == 5 or issue.get("title") in RESIZE_TITLES or hunt.resize.MARKER_PREFIX in body:
                raise HuntError("AMD 创建与扩容记录重叠，暂停提交")
            ids = body.count(hunt.ID_PREFIX)
            if (seen or idle + held != 1 or (held and miss) or (quota and miss)
                    or (conflict and (conflict != 1 or not held))
                    or (held and quota and not (ids or conflict))
                    or (ids and (not held or ids > 1 or not hunt.HELD_ID.search(body)))):
                raise HuntError("AMD 创建记录状态不明，暂停提交")
            seen = True

    def check_resize_record(self, open_issues, current):
        _check_resize_record(open_issues, current, self.host_digest)

    def observe_resize(self, record, *, startup=False):
        """Log recovery separately from overall AMD status, including after host reboot."""
        if not record or record.state != "pending":
            if self.last_alert:
                print("<5>A1 扩容已退出待核实状态，请查看最新分项结果。", flush=True)
            self.last_alert = None
            return
        age = max(0, int(time.time()) - record.timestamp)
        unconfirmed = record.work == "unconfirmed"
        overdue = age >= hunt.resize.REVIEW_AFTER
        if not (startup or unconfirmed or overdue):
            return
        event = (record.timestamp, unconfirmed, overdue)
        if event == self.last_alert:
            return
        self.last_alert = event
        reason = "服务恢复"
        if startup:
            try:
                uptime = float(Path("/proc/uptime").read_text().split()[0])
                if age > uptime:
                    reason = "宿主重启后恢复"
            except (OSError, IndexError, ValueError):
                pass
        else:
            reason = "扩容待核实"
        message = ("响应不完整，须核对 OCI 工作请求和实际规格" if unconfirmed
                   else "保留原记录，复查原实例及工作请求")
        priority = 3 if unconfirmed or overdue else 4
        print(f"<{priority}>A1 {reason}，已等待 {age} 秒。{message}，禁止重复提交。", flush=True)

    def check_writer(self):
        require_approval()
        if (self.journal.readonly or self.journal.completed or self.lock.closed
                or not os.path.samestat(self.original, self.database.stat())
                or not os.path.samestat(os.fstat(self.lock.fileno()), self.database.with_name("writer.lock").stat())):
            raise HuntError("无法确认 VPS 独占写入或本地记录，暂停提交")


def serve(db, key, cfg, host_id, lock, *, check):
    with closing(LocalJournal(db, readonly=check)) as journal:
        record = validate_snapshot(list(bot_history(journal.api, ISSUES)), host_id,
                                   takeover=False, recovering=not check)
        hunt.LOCAL = Runtime(journal, lock, db, hunt.resize.digest(host_id))
        try:
            if check:
                result = hunt.run_round(cfg, key)
                return 0 if result == 0 and hunt.LAST_STATUS == "dry_run_ok" else 2
            hunt.LOCAL.observe_resize(record, startup=True)
            while not journal.completed:
                hunt.require_live_writer()
                trial = hunt.LOCAL.probe
                if trial:
                    print(f"VPS 短等待资格检查，合格 {trial.pairs} 次，累计 {int(trial.seconds)} 秒，"
                          f"换轮 {trial.handoffs} 次。", flush=True)
                hunt.run_round(cfg, key)
                if trial and not hunt.LOCAL.probe:
                    print("VPS 短等待试验已退出，保留常规调速和共享退避。", flush=True)
                if hunt.LAST_STATUS == "retired":
                    return 2
                if not journal.completed and hunt.LAST_STATUS not in hunt.RETRY_STATES:
                    print("目标尚未完成，一小时后重新核实")
                    time.sleep(3600)
            print("本机已记录两项目标完成，停止抢机")
            return 0
        finally:
            hunt.LOCAL = None


def main(mode):
    if mode != "check":
        require_approval()
    if (os.getenv("GITHUB_ACTIONS") or os.getenv("GITHUB_TOKEN") or hunt.HUNT_A1 or not hunt.HUNT_AMD
            or os.getenv("OCI_AMD_DISPLAY_NAME") or os.getenv("OCI_DISPLAY_NAME")
            or hunt.resize.mode() == "invalid" or hunt.LOOP_MINUTES != 50 or hunt.RETRY_SECONDS != 120):
        raise HuntError("VPS 运行参数不符合部署约束")
    os.environ["GITHUB_REPOSITORY"] = REPO
    hunt.DRY_RUN = mode != "run"
    state = Path(os.environ["STATE_DIRECTORY"])
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    key = credentials / "oci.pem"
    user = (credentials / "user.ocid").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"ocid1\.user\.oc1\.\.[a-z0-9]+", user):
        raise HuntError("专用用户 ID 无效")
    with exclusive(state) as lock:
        db = state / "journal.db"
        host_id, cfg = identity(key, user)
        if mode == "import":
            # A manual one-time handoff. Never run this implicitly at boot.
            LocalJournal.seed(db, snapshot(host_id, takeover=True))
            print("已完成一次性导入，尚未向 OCI 提交请求")
            return 0
        if mode == "check" and not db.exists():
            with tempfile.TemporaryDirectory(dir=state) as stage:
                scratch = Path(stage) / "preview.db"
                LocalJournal.seed(scratch, snapshot(host_id, takeover=False))
                return serve(scratch, key, cfg, host_id, lock, check=True)
        return serve(db, key, cfg, host_id, lock, check=mode == "check")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", nargs="?", choices=["check", "import", "run"], default="check")
    mode = parser.parse_args().mode
    try:
        raise SystemExit(main(mode))
    except Exception as exc:
        # Avoid emitting raw API payloads, OCIDs, or credential contents.
        print("抢机服务暂停", str(exc) if isinstance(exc, HuntError) else type(exc).__name__)
        raise SystemExit(1 if mode == "run" else 2)
