"""Durable, single-writer VPS storage for the hunter's bot issue records."""

import math
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs

from .github import bot_issue
from .oci import HuntError

ISSUES = "/repos/fanshu-520/oci-a1-hunter/issues"
BOT = "github-actions[bot]"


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

    def set_cooldown(self, until: float, count: int) -> None:
        if self.readonly:
            raise HuntError("只读检查不能更新退避记录")
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.completed:
                    raise HuntError("已完成，不能更新退避记录")
                self.db.execute("UPDATE hunt SET retry_until=?, throttles=?", (until, count))
                if self.cooldown() != (until, count):
                    raise HuntError("OCI 退避记录复核失败")
        except sqlite3.Error as exc:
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
