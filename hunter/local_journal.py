"""Durable, single-writer VPS storage for the hunter's bot issue records."""

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs

from .adaptive import BASE, Pacer
from .github import bot_issue
from .oci import HuntError

ISSUES = "/repos/fanshu-520/oci-a1-hunter/issues"
BOT = "github-actions[bot]"
PACING_MAX_BYTES = 2048
WORK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,511}")


def _work_digest(work_id: str) -> str:
    if type(work_id) is not str or not WORK_ID.fullmatch(work_id):
        raise HuntError("本地工作请求标识无效")
    return hashlib.sha256(work_id.encode("ascii")).hexdigest()


def _validate_pacing(state: object) -> None:
    # Only short metric names and integer counters. In particular, no opaque
    # strings, nested objects or booleans (which are int subclasses in Python).
    if (type(state) is not dict or any(type(k) is not str or not re.fullmatch(r"[a-z_]{1,32}", k)
                                       or type(v) is not int for k, v in state.items())):
        raise HuntError("调速记录只允许整数计数和有效的字段名")


def _pacing_payload(state: dict[str, int]) -> str:
    _validate_pacing(state)
    payload = json.dumps(state, separators=(",", ":"), sort_keys=True)
    if len(payload.encode("ascii")) > PACING_MAX_BYTES:
        raise HuntError("调速记录超长")
    return payload


def _unique_fields(pairs: list[tuple]) -> dict:
    state = dict(pairs)
    if len(state) != len(pairs):
        raise HuntError("调速记录字段重复")
    return state


def _connect(path: Path, readonly: bool) -> sqlite3.Connection:
    # Even a writable service may never replace a lost database with an empty one.
    mode = "ro" if readonly else "rw"
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True)
    db.row_factory = sqlite3.Row
    try:
        if not readonly:
            # Also sync the directory after removing the rollback journal.
            db.execute("PRAGMA synchronous=EXTRA")
    except sqlite3.Error:
        db.close()
        raise
    return db


def _issue(row: sqlite3.Row) -> dict:
    # Use the same on-disk record format for imported history and subsequent
    # local notifications. No bot credentials or network access are involved.
    return dict(row, user={"login": BOT})


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


class LocalJournal:
    @classmethod
    def seed(cls, path: Path, issues: list[dict]) -> None:
        """Publish the complete snapshot once, never replacing a prior handoff."""
        rows = []
        for item in issues:
            if (not isinstance(item, dict) or not bot_issue(item)
                    or type(item.get("number")) is not int or not 0 < item["number"] < 2**63
                    or item.get("state") not in ("open", "closed")
                    or not _text(item.get("title")) or not _text(item.get("body"))):
                raise HuntError("导入的机器人记录不完整或来源不可信")
            rows.append((item["number"], item["title"], item["body"], item["state"]))
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            staged = Path(tmp.name)
        try:
            with closing(_connect(staged, False)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE issues (
                    number INTEGER PRIMARY KEY CHECK(number > 0),
                    title TEXT NOT NULL, body TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('open', 'closed')))""")
                db.execute("""CREATE TABLE hunt (
                    completed INTEGER NOT NULL CHECK(completed IN (0, 1)),
                    retry_until REAL NOT NULL DEFAULT 0,
                    throttles INTEGER NOT NULL DEFAULT 0)""")
                db.executemany("INSERT INTO issues VALUES (?, ?, ?, ?)", rows)
                db.execute("INSERT INTO hunt(completed) VALUES (0)")
            # Both operations publish atomically and refuse existing destinations.
            if os.name == "nt":
                staged.rename(path)
            else:
                os.link(staged, path)
                fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except sqlite3.Error as exc:
            raise HuntError("无法导入抢机记录，请核实重复编号和存储状态") from exc
        finally:
            staged.unlink(missing_ok=True)

    def __init__(self, path: Path, *, readonly: bool = False):
        self.readonly = readonly
        try:
            self.db = _connect(path, readonly)
            if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise HuntError("抢机记录完整性检查失败")
            self._completed()
            # Migrate only the original single-column table under the writer lock.
            self.legacy = [r["name"] for r in self.db.execute("PRAGMA table_info(hunt)")] == ["completed"]
            if self.legacy and not readonly:
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    self.db.execute("ALTER TABLE hunt ADD COLUMN retry_until REAL NOT NULL DEFAULT 0")
                    self.db.execute("ALTER TABLE hunt ADD COLUMN throttles INTEGER NOT NULL DEFAULT 0")
                self.legacy = False
            self.cooldown()
        except (sqlite3.Error, HuntError) as exc:
            if hasattr(self, "db"):
                self.close()
            raise HuntError("无法打开或核实抢机记录，禁止重新初始化") from exc

    def close(self) -> None:
        self.db.close()

    def _has_work_table(self) -> bool:
        """Accept the one schema created by save_work_id, or no table before the first save."""
        objects = self.db.execute(
            "SELECT type, sql FROM main.sqlite_master WHERE name='work_request' COLLATE NOCASE "
            "OR tbl_name='work_request' COLLATE NOCASE LIMIT 2"
        ).fetchall()
        if not objects:
            return False
        # An empty SELECT cannot prove that the id upsert will work. Check the
        # complete definition, including CHECK constraints, and reject extra
        # triggers or indexes on this private table without a trial write.
        kind, sql = objects[0]
        if len(objects) != 1 or kind != "table" or not isinstance(sql, str):
            raise HuntError("本地工作请求记录表无效")
        definition = re.sub(r" *([(),=]) *", r"\1", " ".join(sql.lower().split()))
        if definition != "create table work_request(id integer primary key check(id=1),work_id text not null)":
            raise HuntError("本地工作请求记录表结构无效")
        return True

    def lookup_work_id(self, digest: str) -> str | None:
        """Return the private identifier only for its exact public journal digest."""
        if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        try:
            if not self._has_work_table():
                return None
            rows = self.db.execute(
                "SELECT id, CASE WHEN typeof(work_id)='text' AND length(CAST(work_id AS BLOB)) <= 512 "
                "THEN work_id END FROM main.work_request LIMIT 2"
            ).fetchall()
            if not rows:
                return None
            if len(rows) != 1 or rows[0][0] != 1:
                raise HuntError("本地工作请求记录不唯一或无效")
            work_id = rows[0][1]
            return work_id if _work_digest(work_id) == digest else None
        except sqlite3.Error:
            raise HuntError("无法读取本地工作请求记录") from None

    def save_work_id(self, work_id: str) -> None:
        """Store just the latest work ID in the private DB, never in the bot issues."""
        if self.readonly:
            raise HuntError("只读检查不能更新本地工作请求记录")
        digest = _work_digest(work_id)
        try:
            if self.db.in_transaction:
                raise HuntError("不能在其他事务中更新本地工作请求记录")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.completed:
                    raise HuntError("已完成，不能更新本地工作请求记录")
                self.db.execute("CREATE TABLE IF NOT EXISTS main.work_request ("
                                "id INTEGER PRIMARY KEY CHECK(id=1), work_id TEXT NOT NULL)")
                before = self.db.total_changes
                self.db.execute("INSERT INTO main.work_request(id,work_id) VALUES (1,?) "
                                "ON CONFLICT(id) DO UPDATE SET work_id=excluded.work_id", (work_id,))
                if self.db.total_changes != before + 1 or self.lookup_work_id(digest) != work_id:
                    raise HuntError("本地工作请求记录写入复核失败")
        except sqlite3.Error:
            raise HuntError("无法保存本地工作请求记录") from None

    def _has_pacing(self) -> bool:
        row = self.db.execute("SELECT type FROM sqlite_master WHERE name='pacing' COLLATE NOCASE").fetchone()
        if row and row[0] != "table":
            raise HuntError("调速记录表无效")
        return row is not None

    def _pacing_row(self) -> dict[str, int] | None:
        if not self._has_pacing():
            return None
        # Bound the payload and decode in Python so corrupt text is distinguishable
        # from an SQLite I/O failure when retiring a stale tier.
        rows = self.db.execute(
            "SELECT id, CASE WHEN typeof(state)='text' AND length(CAST(state AS BLOB)) <= ? "
            "THEN CAST(state AS BLOB) END FROM pacing LIMIT 2",
            (PACING_MAX_BYTES,),
        ).fetchall()
        if len(rows) != 1 or rows[0][0] != 1 or not isinstance(rows[0][1], bytes):
            raise HuntError("调速记录损坏或超长")
        state = json.loads(rows[0][1], object_pairs_hook=_unique_fields)
        _validate_pacing(state)
        return state

    def load_pacing(self) -> dict[str, int] | None:
        """Read optional tuning data without migrating old or read-only databases."""
        try:
            return self._pacing_row()
        except (sqlite3.Error, ValueError, RecursionError) as exc:
            raise HuntError("无法读取调速记录") from exc

    def _write_pacing_row(self, payload: str) -> None:
        """Write within the caller's transaction, including the first table creation."""
        if not self._has_pacing():
            self.db.execute("CREATE TABLE IF NOT EXISTS pacing ("
                            "id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL)")
        before = self.db.total_changes
        self.db.execute("INSERT INTO pacing(id,state) VALUES (1,?) "
                        "ON CONFLICT(id) DO UPDATE SET state=excluded.state", (payload,))
        if self.db.total_changes != before + 1:
            raise HuntError("调速记录写入复核失败")

    def save_pacing(self, state: dict[str, int]) -> None:
        """Commit one verified snapshot separately from holds, completion and cooldown."""
        if self.readonly:
            raise HuntError("只读检查不能更新调速记录")
        try:
            payload = _pacing_payload(state)
            if self.db.in_transaction:
                raise HuntError("不能在其他事务中更新调速记录")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.completed:
                    raise HuntError("已完成，不能更新调速记录")
                self._write_pacing_row(payload)
                if self.load_pacing() != state:
                    raise HuntError("调速记录写入复核失败")
        except (sqlite3.Error, ValueError) as exc:
            raise HuntError("无法保存调速记录") from exc

    def cooldown(self) -> tuple[float, int]:
        """Return the shared UTC deadline and consecutive 429 count, even after a restart."""
        if self.legacy:
            return 0.0, 0
        try:
            rows = self.db.execute("SELECT retry_until, throttles FROM hunt").fetchall()
        except sqlite3.Error as exc:
            raise HuntError("无法读取 OCI 退避记录，暂停请求") from exc
        if len(rows) == 1:
            until, count = rows[0]
            if (isinstance(until, (int, float)) and math.isfinite(until) and until >= 0
                    and isinstance(count, int) and count >= 0 and bool(until) == bool(count)):
                return until, count
        raise HuntError("OCI 退避记录损坏，暂停请求")

    def _retire_stale_pacing(self, until: float, count: int) -> None:
        """Keep an old fast tier from resurfacing after the deadline is cleared."""
        if not count:
            return
        deadline = int(until)
        try:
            state = self._pacing_row()
        except (HuntError, ValueError, RecursionError):
            # An unreadable optional record cannot authorize acceleration.
            return
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR:
                return  # A malformed optional table, e.g. a missing column.
            raise
        if state is not None and "delay" not in state:
            return
        try:
            pace = Pacer.restore(state, deadline)
        except ValueError:
            # A record dated after the limit could otherwise become valid later.
            pace = Pacer()
        if pace.strikes >= min(count, 3) and pace.last_until == deadline:
            return
        # Even if the very first pacing write failed, persist the freeze in
        # this transaction before discarding the last evidence of the 429.
        pace.limited(deadline, 0, consecutive=count)
        pace.delay = max(BASE, pace.delay)
        self._write_pacing_row(_pacing_payload(pace.state()))
        if self._pacing_row() != pace.state():
            raise HuntError("无法核实调速档重置，保留原退避记录")

    def set_cooldown(self, until: float, count: int) -> None:
        if self.readonly:
            raise HuntError("只读检查不能更新退避记录")
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.completed:
                    raise HuntError("已完成，不能更新退避记录")
                if not until and not count:
                    self._retire_stale_pacing(*self.cooldown())
                self.db.execute("UPDATE hunt SET retry_until=?, throttles=?", (until, count))
                if self.cooldown() != (until, count):
                    raise HuntError("OCI 退避记录复核失败")
        except (sqlite3.Error, ValueError, RecursionError) as exc:
            raise HuntError("无法保存 OCI 退避记录，暂停请求") from exc

    def _completed(self) -> bool:
        rows = self.db.execute("SELECT completed FROM hunt").fetchall()
        if len(rows) != 1 or rows[0][0] not in (0, 1):
            raise HuntError("无法核实抢机完成状态")
        return bool(rows[0][0])

    @property
    def completed(self) -> bool:
        try:
            return self._completed()
        except sqlite3.Error as exc:
            raise HuntError("无法读取抢机完成状态") from exc

    def complete(self) -> bool:
        if self.readonly:
            raise HuntError("只读检查不能标记完成")
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if not self.completed:
                    self.db.execute("UPDATE hunt SET completed=1")
            return self.completed
        except sqlite3.Error as exc:
            raise HuntError("无法保存抢机完成状态") from exc

    def _history(self, query: str) -> tuple[int, object]:
        try:
            args = parse_qs(query, strict_parsing=True, keep_blank_values=True)
            if (args.keys() - {"creator", "state", "per_page", "page"}
                    or any(len(v) != 1 for v in args.values())
                    or args.get("creator", [BOT]) != [BOT] or args.get("state", ["all"]) != ["all"]):
                return 400, {}
            limit = int(args.get("per_page", ["100"])[0])
            page = int(args.get("page", ["1"])[0])
            if not 1 <= limit <= 100 or not 1 <= page <= 2000:
                return 400, {}
        except ValueError:
            return 400, {}
        rows = self.db.execute("SELECT * FROM issues ORDER BY number DESC LIMIT ? OFFSET ?",
                               (limit, (page - 1) * limit))
        return 200, [_issue(row) for row in rows]

    def _get(self, number: int) -> tuple[int, dict]:
        row = self.db.execute("SELECT * FROM issues WHERE number=?", (number,)).fetchone()
        return (200, _issue(row)) if row else (404, {})

    def api(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        """Handle only the issue operations used by hunt.py and resize.Journal."""
        try:
            route, _, query = path.partition("?")
            if method == "GET" and route == ISSUES:
                return self._history(query)
            match = re.fullmatch(re.escape(ISSUES) + r"/([1-9][0-9]{0,18})", path)
            number = int(match[1]) if match else None
            if number and number < 2**63:
                if method == "GET":
                    return self._get(number)
                if method != "PATCH":
                    return 405, {}
            elif method != "POST" or path != ISSUES:
                return 404, {}
            if self.readonly:
                return 403, {}
            if (not isinstance(body, dict) or not body or body.keys() - {"title", "body", "state"}
                    or any(not _text(body[key]) for key in ("title", "body") if key in body)
                    or ("state" in body and body != {"state": "closed"})
                    or (not number and body.keys() != {"title", "body"})):
                return 422, {}
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.completed:
                    return 403, {}
                if number:
                    code, current = self._get(number)
                    if code != 200:
                        return code, {}
                    if current["state"] != "open":
                        return 409, {}
                    saved = current | body
                    self.db.execute("UPDATE issues SET title=:title, body=:body, state=:state "
                                    "WHERE number=:number", saved)
                else:
                    number = self.db.execute("INSERT INTO issues(title, body, state) "
                                             "VALUES (:title, :body, 'open')", body).lastrowid
                    saved = dict(body, number=number, state="open", user={"login": BOT})
            # Never authorize OCI on an uncommitted or unverified pending record.
            code, item = self._get(number)
            if code != 200 or item != saved:
                raise HuntError("抢机记录写入后复核失败")
            return (201 if method == "POST" else 200), item
        except sqlite3.Error as exc:
            raise HuntError("抢机记录读写失败，暂停本次操作") from exc
