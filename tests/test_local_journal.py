"""VPS handoff, persistence and fail-closed checks, with no external calls."""

import os
import tempfile
import unittest
from pathlib import Path

from hunter import resize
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
