"""VPS handoff, persistence and fail-closed checks, with no external calls."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hunter import resize
from hunter.adaptive import BASE, HOUR, Pacer
from hunter.github import bot_history, find_marker, open_bot_issue
from hunter.local_journal import ISSUES, LocalJournal
from hunter.oci import HuntError


def issue(number, **kwargs):
    return dict({"number": number, "user": {"login": "github-actions[bot]"},
                 "title": "AMD 创建记录", "body": "idle", "state": "open"}, **kwargs)


class LocalJournalTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "迁移 #1%.db"

    def journal(self, *, readonly=False):
        store = LocalJournal(self.path, readonly=readonly)
        self.addCleanup(store.close)
        return store

    def test_import_pages_closed_notices_and_no_overwrite(self):
        items = [issue(n) for n in range(4, 105)]
        notice = issue(2, state="closed", title="A1", body="original")
        LocalJournal.seed(self.path, [notice, *items])
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            LocalJournal.seed(self.path, [issue(2)])
        api = self.journal(readonly=True).api
        self.assertEqual(list(bot_history(api, ISSUES)), [*reversed(items), notice])
        self.assertEqual(find_marker(api, ISSUES, "original"), notice)
        self.assertEqual(api("GET", ISSUES + "/3"), (404, {}))
        self.assertEqual(api("GET", ISSUES + "?creator=untrusted")[0], 400)
        self.assertEqual(api("GET", ISSUES + "?page=0")[0], 400)

    def test_no_empty_fallback_or_partial_import(self):
        for readonly in (False, True):
            with self.assertRaises(HuntError):
                self.journal(readonly=readonly)
            self.assertFalse(self.path.exists())
        for invalid in (issue(1), issue(True), issue(2, user={"login": "visitor"}),
                        issue(2, pull_request={}), issue(2, body=None), issue(2, state="unknown")):
            with self.subTest(invalid=invalid), self.assertRaises(HuntError):
                LocalJournal.seed(self.path, [issue(1), invalid])
            self.assertFalse(self.path.exists())
        self.path.write_bytes(b"not a database")
        with self.assertRaises(HuntError):
            self.journal()

    def test_pending_records_survive_a_restart_and_finish_only_once(self):
        LocalJournal.seed(self.path, [issue(4)])
        db = self.journal()
        pending = "<!-- oci-a1-hunter:verify-AMD -->"
        self.assertEqual(db.api("PATCH", ISSUES + "/4", {"body": pending}), (200, issue(4, body=pending)))
        journal = resize.Journal(db.api, ISSUES, None)
        journal.save("original", "pending", "unconfirmed")
        self.assertEqual(journal.record.number, 5)
        db.close()

        db = self.journal()
        self.assertEqual(open_bot_issue(db.api, ISSUES, 4)["body"], pending)
        record = resize.read_record(list(bot_history(db.api, ISSUES)))
        self.assertEqual(record, journal.record)
        journal = resize.Journal(db.api, ISSUES, record)
        journal.save("original", "pending", resize.digest("work"))
        self.assertEqual(journal.record.number, 5)
        journal.finish("original", amd_ready=True)
        journal.finish("original", amd_ready=True)
        self.assertEqual(db.api("GET", ISSUES + "/5")[1]["state"], "closed")
        self.assertEqual(len(list(bot_history(db.api, ISSUES))), 3)
        self.assertTrue(find_marker(db.api, ISSUES, resize.success_marker("original")))

    def test_read_only_and_persistent_completion_deny_writes(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        self.assertFalse(writer.completed)
        for store in (self.journal(readonly=True), self.journal()):
            if store.readonly:
                with self.assertRaises(HuntError):
                    store.complete()
            else:
                self.assertTrue(writer.complete())
                self.assertTrue(self.journal(readonly=True).completed)
            self.assertEqual(store.api("POST", ISSUES, {"title": "ok", "body": "ready"})[0], 403)
            self.assertEqual(store.api("PATCH", ISSUES + "/4", {"state": "closed"})[0], 403)
            self.assertEqual(list(bot_history(store.api, ISSUES)), [issue(4)])

    def test_reject_closed_edits_forged_fields_and_unrelated_routes(self):
        LocalJournal.seed(self.path, [issue(2, state="closed"), issue(4)])
        api = self.journal().api
        self.assertEqual(api("PATCH", ISSUES + "/2", {"body": "modified"})[0], 409)
        for patch in ({"state": "open"}, {"number": 7}, {"user": {}}, {"body": ""}, {}):
            self.assertEqual(api("PATCH", ISSUES + "/4", patch)[0], 422)
        self.assertEqual(api("POST", ISSUES, {"body": "missing title"})[0], 422)
        self.assertEqual(api("PATCH", ISSUES + "/8", {"body": "new"})[0], 404)
        self.assertEqual(api("PUT", "/actions/workflows/hunt.yml/disable")[0], 404)
        self.assertEqual(api("PATCH", "/repos/other/project/issues/4", {"state": "closed"})[0], 404)
        self.assertEqual(api("GET", ISSUES + "/4"), (200, issue(4)))

    def test_failed_transaction_never_reports_a_saved_hold(self):
        LocalJournal.seed(self.path, [issue(4)])
        store = self.journal()
        store.db.execute("PRAGMA query_only=ON")
        with self.assertRaises(HuntError):
            store.api("PATCH", ISSUES + "/4", {"body": "pending"})
        self.assertEqual(self.journal(readonly=True).api("GET", ISSUES + "/4"), (200, issue(4)))

    def test_private_work_id_is_lazy_single_and_bound_to_its_digest(self):
        first, last = "work-1", "ocid1.genericworkrequest.oc1.ap-singapore-1.A_b-2"
        pending = issue(5, body="pending " + resize.digest(last))
        LocalJournal.seed(self.path, [pending])
        before = self.path.read_bytes()
        reader = self.journal(readonly=True)
        self.assertIsNone(reader.lookup_work_id(resize.digest(first)))
        with self.assertRaises(HuntError):
            reader.save_work_id(first)
        self.assertEqual(self.path.read_bytes(), before)
        writer = self.journal()
        writer.set_cooldown(1010.5, 2)
        writer.save_pacing({"gap": 60})
        for value in (first, "x" * 512, last, last):
            writer.save_work_id(value)
            self.assertEqual(reader.lookup_work_id(resize.digest(value)), value)
        writer.close()
        reopened = self.journal(readonly=True)
        self.assertEqual(reopened.lookup_work_id(resize.digest(last)), last)
        for other in (resize.digest(first), resize.digest(last).upper(), "", None, last):
            self.assertIsNone(reopened.lookup_work_id(other))
        self.assertEqual(reopened.db.execute("SELECT COUNT(*) FROM work_request").fetchone()[0], 1)
        self.assertEqual(list(bot_history(reopened.api, ISSUES)), [pending])
        self.assertEqual(reopened.cooldown(), (1010.5, 2))
        self.assertEqual(reopened.load_pacing(), {"gap": 60})
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_private_work_id_rejects_unsafe_input_or_corrupt_rows_without_disclosure(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        writer.save_work_id("work-1")
        for bad in (None, True, 3, b"work", "", ".", "..", "work/1", r"work\1", "work?1",
                    "work#1", "work%2F1", "work\x00", "work\n", "work 1", "工单", "x" * 513):
            with self.assertRaises(HuntError) as failure:
                writer.save_work_id(bad)
            if isinstance(bad, str) and bad:
                self.assertNotIn(bad, str(failure.exception))
        self.assertEqual(writer.lookup_work_id(resize.digest("work-1")), "work-1")
        for bad in ("work/private", "x" * 513, b"work-1"):
            with writer.db:
                writer.db.execute("UPDATE work_request SET work_id=?", (bad,))
            with self.assertRaises(HuntError) as failure:
                writer.lookup_work_id(resize.digest("work-1"))
            self.assertNotIn("work/private", str(failure.exception))
        with writer.db:
            writer.db.execute("DELETE FROM work_request")
        self.assertIsNone(writer.lookup_work_id(resize.digest("work-1")))

    def test_readonly_work_probe_rejects_unusable_schema_before_any_write(self):
        valid = "CREATE TABLE work_request (id INTEGER PRIMARY KEY CHECK(id=1), work_id TEXT NOT NULL)"
        for index, sql in enumerate((
                valid.replace(" PRIMARY KEY", ""),
                valid.replace("id INTEGER", "id TEXT"),
                valid.replace("id=1", "id=2"),
                valid.replace("work_id TEXT", "wrong TEXT"),
                valid.replace(" NOT NULL", ""),
                valid[:-1] + ", private_field TEXT NOT NULL)",
                valid + "; CREATE INDEX extra ON work_request(work_id)",
                valid + "; CREATE TRIGGER extra BEFORE INSERT ON work_request BEGIN SELECT RAISE(IGNORE); END",
                "CREATE VIEW work_request AS SELECT 1 AS id, 'private_field' AS work_id",
                "CREATE INDEX work_request ON issues(number)")):
            with self.subTest(case=index):
                self.path = self.path.with_name(f"schema-{index}.db")
                LocalJournal.seed(self.path, [issue(4)])
                with closing(sqlite3.connect(self.path)) as db:
                    db.executescript(sql)
                before = self.path.read_bytes()
                with closing(LocalJournal(self.path, readonly=True)) as reader:
                    with self.assertRaises(HuntError) as failure:
                        reader.lookup_work_id("0" * 64)
                    self.assertNotIn("private_field", str(failure.exception))
                self.assertEqual(before, self.path.read_bytes())

    def test_readonly_work_probe_accepts_empty_valid_table_with_sql_spacing(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        writer.db.execute("CREATE TABLE WORK_REQUEST( id integer PRIMARY KEY CHECK ( id = 1 ), "
                          "work_id TEXT NOT NULL )")
        before = self.path.read_bytes()
        reader = self.journal(readonly=True)
        self.assertIsNone(reader.lookup_work_id("0" * 64))
        self.assertEqual(before, self.path.read_bytes())
        writer.save_work_id("work-1")
        self.assertEqual(reader.lookup_work_id(resize.digest("work-1")), "work-1")

    def test_private_work_id_failed_save_rolls_back_without_altering_issues(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        with patch.object(writer, "lookup_work_id", return_value=None), self.assertRaises(HuntError):
            writer.save_work_id("work-1")
        self.assertIsNone(writer.db.execute("SELECT 1 FROM sqlite_master WHERE name='work_request'").fetchone())
        writer.save_work_id("work-1")
        writer.db.execute("CREATE TRIGGER leak AFTER UPDATE ON work_request BEGIN "
                          "UPDATE issues SET body=NEW.work_id; END")
        with self.assertRaises(HuntError):
            writer.save_work_id("work-2")
        with self.assertRaises(HuntError):
            writer.lookup_work_id(resize.digest("work-1"))
        writer.db.execute("DROP TRIGGER leak")
        self.assertEqual(writer.lookup_work_id(resize.digest("work-1")), "work-1")
        self.assertEqual(list(bot_history(writer.api, ISSUES)), [issue(4)])
        writer.complete()
        with self.assertRaises(HuntError):
            writer.save_work_id("work-3")
        writer.close()
        with self.assertRaises(HuntError):
            writer.lookup_work_id(resize.digest("work-1"))
        with self.assertRaises(HuntError):
            writer.save_work_id("work-3")

    def test_pacing_is_lazy_on_fresh_and_legacy_databases(self):
        for legacy in (False, True):
            self.path = self.path.with_name(f"pacing-{legacy}.db")
            if legacy:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("CREATE TABLE hunt (completed INTEGER NOT NULL)")
                    db.execute("INSERT INTO hunt VALUES (0)")
            else:
                LocalJournal.seed(self.path, [issue(4)])
            before = self.path.read_bytes()
            preview = self.journal(readonly=True)
            self.assertIsNone(preview.load_pacing())
            with self.assertRaises(HuntError):
                preview.save_pacing({"gap": 45})
            self.assertEqual(self.path.read_bytes(), before)
            writer = self.journal()
            self.assertIsNone(writer.load_pacing())
            self.assertIsNone(writer.db.execute("SELECT 1 FROM sqlite_master WHERE name='pacing'").fetchone())
            writer.set_cooldown(2000.5, 3)
            for state in ({"gap": 45, "misses": 9}, {"gap": 40}, {"gap": 40}):
                self.assertIsNone(writer.save_pacing(state))
                self.assertEqual(preview.load_pacing(), state)
            writer.close()
            recovered = self.journal()
            self.assertEqual(recovered.load_pacing(), {"gap": 40})
            self.assertEqual(recovered.cooldown(), (2000.5, 3))
            self.assertEqual(recovered.db.execute("SELECT COUNT(*) FROM pacing").fetchone()[0], 1)
            recovered.set_cooldown(0, 0)
            self.assertEqual(recovered.load_pacing(), {"gap": 40})

    def test_pacing_strict_fields_and_exact_size_limit(self):
        LocalJournal.seed(self.path, [issue(4)])
        store = self.journal()
        boundary = {"x": 10 ** 2041}  # 2042 decimal digits and six JSON characters.
        store.save_pacing(boundary)
        self.assertEqual(store.load_pacing(), boundary)
        for bad in (None, [], {1: 2}, {"": 0}, {"x" * 33: 1}, {"A": 1}, {"a1": 1},
                    {"value": True}, {"value": 1.0}, {"value": "private"}, {"value": None},
                    {"value": {}}, {"value": [1]}, {"x": 10 ** 2042}):
            with self.assertRaises(HuntError):
                store.save_pacing(bad)
            self.assertEqual(store.load_pacing(), boundary)
        store.save_pacing({"_": -1, "a" * 32: 0})
        self.assertEqual(store.load_pacing(), {"_": -1, "a" * 32: 0})

    def test_failed_429_save_cannot_revive_old_speed_after_clearing_deadline(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        fast = Pacer(kind=1, delay=20, updated=1000)
        writer.save_pacing(fast.state())
        writer.set_cooldown(1400.75, 1)
        fast.limited(1100, 300)
        with patch.object(writer, "load_pacing", side_effect=HuntError("readback failure")):
            with self.assertRaises(HuntError):
                writer.save_pacing(fast.state())
            self.assertEqual(writer.cooldown(), (1400.75, 1))
            writer.set_cooldown(0, 0)
        reader = self.journal(readonly=True)
        self.assertEqual(reader.cooldown(), (0, 0))
        recovered = Pacer.restore(reader.load_pacing(), 1401)
        self.assertEqual((recovered.strikes, recovered.last_until, recovered.freeze),
                         (1, 1400, 1400 + 2 * HOUR))
        self.assertEqual([recovered.success("dual", 1500) for _ in range(8)], [BASE] * 8)
        self.assertEqual(reader.api("GET", ISSUES + "/4"), (200, issue(4)))
        self.assertFalse(reader.completed)

    def test_first_pacing_table_and_full_freeze_survive_deadline_clear(self):
        for count, hours in ((1, 2), (2, 6), (3, 12), (7, 12)):
            self.path = self.path.with_name(f"unrecorded-{count}.db")
            LocalJournal.seed(self.path, [issue(4)])
            writer = self.journal()
            writer.set_cooldown(0, 0)
            writer.set_cooldown(2000.75, count)
            self.assertIsNone(writer.load_pacing())
            writer.set_cooldown(0, 0)
            reader = self.journal(readonly=True)
            self.assertEqual(reader.cooldown(), (0, 0))
            recovered = Pacer.restore(reader.load_pacing(), 2001)
            self.assertEqual((recovered.delay, recovered.strikes, recovered.last_until, recovered.freeze),
                             (BASE, min(3, count), 2000, 2000 + hours * HOUR))
            self.assertEqual([recovered.success("dual", 2001) for _ in range(8)], [BASE] * 8)

    def test_failed_first_freeze_rolls_back_table_and_keeps_exact_deadline(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        writer.set_cooldown(2000.75, 3)
        for denied in ((sqlite3.SQLITE_CREATE_TABLE, "pacing"), (sqlite3.SQLITE_INSERT, "pacing"),
                       (sqlite3.SQLITE_UPDATE, "hunt")):
            def authorize(action, table, *args):
                return sqlite3.SQLITE_DENY if (action, table) == denied else sqlite3.SQLITE_OK

            writer.db.set_authorizer(authorize)
            with self.assertRaises(HuntError):
                writer.set_cooldown(0, 0)
            writer.db.set_authorizer(None)
            reader = self.journal(readonly=True)
            self.assertIsNone(reader.load_pacing())
            self.assertEqual(reader.cooldown(), (2000.75, 3))
        with patch.object(writer, "_pacing_row", return_value=None), self.assertRaises(HuntError):
            writer.set_cooldown(0, 0)
        self.assertIsNone(writer.load_pacing())
        self.assertEqual(writer.cooldown(), (2000.75, 3))
        writer.set_cooldown(0, 0)
        self.assertEqual(writer.load_pacing()["freeze"], 2000 + 12 * HOUR)
        self.assertEqual(writer.cooldown(), (0, 0))
        self.assertEqual(writer.api("GET", ISSUES + "/4"), (200, issue(4)))

    def test_clear_preserves_acknowledged_limit_and_retires_only_stale_tiers(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        prior = Pacer(kind=1, delay=20, updated=1000)
        prior.limited(1100, 300)
        writer.save_pacing(prior.state())
        writer.set_cooldown(1400.25, 1)
        writer.set_cooldown(0, 0)
        writer.set_cooldown(0, 0)
        self.assertEqual(writer.load_pacing(), prior.state())
        for count, hours in ((1, 6), (3, 12)):
            # The older freeze still covers a newer, unrecorded limit.
            writer.save_pacing(prior.state())
            writer.set_cooldown(2000.75, count)
            writer.set_cooldown(0, 0)
            recovered = Pacer.restore(writer.load_pacing(), 2001)
            self.assertEqual((recovered.delay, recovered.last_until, recovered.freeze),
                             (BASE, 2000, 2000 + hours * HOUR))
        # A matching timestamp alone cannot acknowledge missing strikes.
        writer.save_pacing(prior.state())
        writer.set_cooldown(1400.25, 3)
        writer.set_cooldown(0, 0)
        self.assertEqual(writer.load_pacing()["freeze"], 1400 + 12 * HOUR)

    def test_clearing_deadline_and_resetting_stale_tier_commit_together(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        fast = Pacer(kind=1, delay=20, updated=1000).state()
        writer.save_pacing(fast)
        writer.set_cooldown(2000.5, 1)
        with patch.object(writer, "_pacing_row", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(HuntError):
                writer.set_cooldown(0, 0)
        self.assertEqual(writer.cooldown(), (2000.5, 1))
        for table in ("pacing", "hunt"):
            def deny_update(action, name, *args):
                if action == sqlite3.SQLITE_UPDATE and name == table:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            writer.db.set_authorizer(deny_update)
            with self.assertRaises(HuntError):
                writer.set_cooldown(0, 0)
            writer.db.set_authorizer(None)
            reader = self.journal(readonly=True)
            self.assertEqual(reader.cooldown(), (2000.5, 1))
            self.assertEqual(reader.load_pacing(), fast)
        writer.set_cooldown(0, 0)
        self.assertEqual(writer.cooldown(), (0, 0))
        self.assertEqual(writer.load_pacing()["delay"], BASE)

    def test_clearing_deadline_does_not_require_a_readable_pacing_record(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        writer.db.execute("CREATE TABLE pacing (id INTEGER PRIMARY KEY, state TEXT)")
        for payload in ("{", "[]", b"{}", "x" * 2049):
            with writer.db:
                writer.db.execute("INSERT OR REPLACE INTO pacing VALUES (1, ?)", (payload,))
            writer.set_cooldown(2000, 1)
            writer.set_cooldown(0, 0)
            self.assertEqual(writer.cooldown(), (0, 0))
            with self.assertRaises(HuntError):
                writer.load_pacing()
        future = Pacer(kind=1, delay=20, updated=3000).state()
        legacy = {key: value for key, value in future.items() if key != "last_until"}
        for state in (future, legacy):
            writer.save_pacing(state)
            writer.set_cooldown(2000, 1)
            writer.set_cooldown(0, 0)
            recovered = Pacer.restore(writer.load_pacing(), 3001)
            self.assertEqual((recovered.delay, recovered.freeze), (BASE, 2000 + 2 * HOUR))
        for corruption in ("UPDATE pacing SET state=CAST(X'ff' AS TEXT)",
                           "ALTER TABLE pacing RENAME COLUMN state TO unknown"):
            with writer.db:
                writer.db.execute(corruption)
            with self.assertRaises(HuntError):
                writer.load_pacing()
            writer.set_cooldown(2000, 1)
            writer.set_cooldown(0, 0)
            self.assertEqual(writer.cooldown(), (0, 0))

    def test_corrupt_pacing_data_never_clears_holds_or_cooldown(self):
        pending = issue(4, body="<!-- oci-a1-hunter:verify-AMD -->")
        LocalJournal.seed(self.path, [pending])
        writer = self.journal()
        writer.set_cooldown(9999, 2)
        writer.save_pacing({"gap": 40})
        for bad in ("{", "null", "[]", '{"gap":1,"gap":2}', '{"gap":true}', '{"gap":1.0}',
                    '{"gap":"x"}', '{"name!":1}', b'{"gap":1}', " " * 2047 + "{}"):
            with writer.db:
                writer.db.execute("UPDATE pacing SET state=?", (bad,))
            with closing(LocalJournal(self.path, readonly=True)) as reader:
                with self.assertRaises(HuntError):
                    reader.load_pacing()
                self.assertEqual(reader.cooldown(), (9999, 2))
                self.assertEqual(reader.api("GET", ISSUES + "/4"), (200, pending))
            writer.save_pacing({"gap": 65})
            self.assertEqual(writer.load_pacing(), {"gap": 65})

    def test_pacing_empty_or_invalid_table_fails_closed(self):
        LocalJournal.seed(self.path, [issue(4)])
        store = self.journal()
        store.db.execute("CREATE TABLE pacing (id INTEGER, state TEXT)")
        for row in (None, (2, "{}"), (1, "{}")):
            if row:
                with store.db:
                    store.db.execute("INSERT INTO pacing VALUES (?,?)", row)
            with self.assertRaises(HuntError):
                store.load_pacing()
        with self.assertRaises(HuntError):
            store.save_pacing({"gap": 42})
        self.assertEqual(store.api("GET", ISSUES + "/4"), (200, issue(4)))

    def test_pacing_write_refused_after_completion_and_on_io_errors(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        writer.save_pacing({"gap": 60})
        writer.db.execute("PRAGMA query_only=ON")
        with self.assertRaises(HuntError):
            writer.save_pacing({"gap": 30})
        writer.db.execute("PRAGMA query_only=OFF")
        writer.complete()
        for store in (self.journal(), self.journal(readonly=True)):
            with self.assertRaises(HuntError):
                store.save_pacing({"gap": 30})
            self.assertEqual(store.load_pacing(), {"gap": 60})
            self.assertTrue(store.completed)
        writer.close()
        with self.assertRaises(HuntError):
            writer.load_pacing()
        with self.assertRaises(HuntError):
            writer.save_pacing({"gap": 30})

    def test_pacing_failed_readback_rolls_back_table_or_previous_row(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        with patch.object(writer, "load_pacing", return_value=None), self.assertRaises(HuntError):
            writer.save_pacing({"gap": 40})
        self.assertIsNone(writer.load_pacing())
        writer.save_pacing({"gap": 60})
        for failure in (HuntError("read failed"), sqlite3.OperationalError("read failed")):
            with patch.object(writer, "load_pacing", side_effect=failure), self.assertRaises(HuntError):
                writer.save_pacing({"gap": 40})
            self.assertEqual(self.journal(readonly=True).load_pacing(), {"gap": 60})

    def test_pacing_cannot_commit_or_rollback_unrelated_changes(self):
        LocalJournal.seed(self.path, [issue(4)])
        writer = self.journal()
        writer.save_pacing({"gap": 60})
        with writer.db:
            writer.db.execute("UPDATE issues SET body='pending' WHERE number=4")
            with self.assertRaises(HuntError):
                writer.save_pacing({"gap": 45})
            self.assertTrue(writer.db.in_transaction)
        writer.db.execute("CREATE TRIGGER unexpected AFTER UPDATE ON pacing BEGIN "
                          "UPDATE hunt SET completed=1; UPDATE issues SET state='closed'; END")
        with self.assertRaises(HuntError):
            writer.save_pacing({"gap": 45})
        reader = self.journal(readonly=True)
        self.assertFalse(reader.completed)
        self.assertEqual(reader.api("GET", ISSUES + "/4"), (200, issue(4, body="pending")))
        self.assertEqual(reader.load_pacing(), {"gap": 60})
