"""Exercise the real VPS scheduler and SQLite records without a clock or a network."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hunt
from hunter.local_journal import ISSUES, LocalJournal
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd
from tests.test_resize import original


class CooldownTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "journal.db"
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_REPOSITORY": "fanshu-520/oci-a1-hunter", "A1_RESIZE_MODE": "apply",
        }, clear=True))
        self.enterContext(patch.multiple(hunt, HUNT_A1=False, HUNT_AMD=True, RETRY_SECONDS=120))
        self.enterContext(patch.object(hunt.time, "sleep"))
        self.enterContext(patch.object(hunt.random, "randint", return_value=0))
        self.enterContext(patch.object(hunt, "remote_api", side_effect=AssertionError("GitHub access")))
        self.notice = {"number": 2, "user": {"login": "github-actions[bot]"}, "title": "A1",
                       "state": "closed", "body": hunt.ready_marker(original()["id"])}

    def cycle(self, now, cloud=None, *, preview=False, minutes=0):
        cloud = cloud or waiting_for_amd()
        with closing(LocalJournal(self.path, readonly=preview)) as journal:
            runtime = SimpleNamespace(journal=journal, database=self.path, check_writer=lambda: None,
                                      observe_resize=lambda record: None)
            with (patch.multiple(hunt, LOCAL=runtime, DRY_RUN=preview, LOOP_MINUTES=minutes),
                  patch.object(hunt.time, "time", return_value=now),
                  patch.object(hunt, "OciClient", return_value=cloud)):
                hunt.run_round(make_cfg(), None)
        return cloud

    def state(self):
        with closing(LocalJournal(self.path, readonly=True)) as journal:
            return journal.cooldown()

    def assert_paused(self, cloud, remaining):
        self.assertEqual(cloud.retry_after, remaining)
        self.assertEqual(cloud.inventory_reads, 0)
        self.assertFalse(cloud.launch_bodies or cloud.updates or cloud.reports)

    def test_restarts_keep_jitter_backoff_and_resume_only_after_expiry(self):
        LocalJournal.seed(self.path, [self.notice])
        now = 1000.5
        for count, wait in enumerate((139, 240, 480, 600, 600), 1):
            client = waiting_for_amd()
            client.responses["amd"] = 429, {}, {}
            with patch.object(hunt.random, "randint", return_value=19):
                self.cycle(now, client)
            self.assertEqual(len(client.launch_bodies), 1)
            self.assertFalse(client.updates)
            self.assertEqual(self.state(), (now + wait, count))
            before = self.path.read_bytes()
            self.assert_paused(self.cycle(now + 17, preview=True), wait - 17)
            self.assertEqual(hunt.LAST_STATUS, "dry_run_incomplete")
            self.assertEqual(before, self.path.read_bytes())
            self.assert_paused(self.cycle(now + wait - 3), 3)
            self.assertEqual(self.state(), (now + wait, count))
            now += wait
        clean = self.cycle(now)
        self.assertEqual(len(clean.launch_bodies), 1)
        self.assertEqual(len(clean.updates), 1)
        self.assertEqual(self.state(), (0, 0))

    def test_a1_long_retry_after_saved_before_boundary_sleep(self):
        LocalJournal.seed(self.path, [self.notice])
        client = waiting_for_amd()
        client.update = 429, {}, {"Retry-After": "4500"}

        def interrupt(seconds):
            if seconds > hunt.TARGET_GAP_SECONDS:
                self.assertEqual(self.state(), (5500, 1))
                raise InterruptedError

        with patch.object(hunt.time, "sleep", side_effect=interrupt), self.assertRaises(InterruptedError):
            self.cycle(1000, client, minutes=50)
        self.assert_paused(self.cycle(4300), 1200)
        self.assertEqual(self.state(), (5500, 1))
        with closing(LocalJournal(self.path, readonly=True)) as journal:
            self.assertEqual(len(journal.api("GET", ISSUES)[1]), 3)

    def test_query_429_preserves_minimum_and_no_sleep_before_commit(self):
        LocalJournal.seed(self.path, [self.notice])
        client = waiting_for_amd()
        with patch.object(client, "list_all", side_effect=lambda *a: hunt.throttled(client, {"retry-after": "5"})):
            self.cycle(1000, client)
        self.assertEqual(self.state(), (1120, 1))
        self.assert_paused(self.cycle(1090), 30)

    def test_amd_release_failure_keeps_both_hold_and_cooldown(self):
        LocalJournal.seed(self.path, [self.notice])
        client = waiting_for_amd()
        client.responses["amd"] = 429, {}, {"Retry-After": "360"}
        save = hunt.write_record

        def fail_release(client, shape, *, active, outcome=""):
            if not active:
                raise hunt.HuntError("local write failed")
            return save(client, shape, active=active, outcome=outcome)

        with patch.object(hunt, "write_record", side_effect=fail_release):
            self.cycle(1000, client)
        self.assertEqual(self.state(), (1360, 1))
        self.assert_paused(self.cycle(1100), 260)
        fresh = self.cycle(1360)
        self.assertEqual(hunt.LAST_STATUS, "pending")
        self.assertFalse(fresh.launch_bodies or fresh.updates)

    def test_diagnostics_failure_cannot_lose_throttle(self):
        LocalJournal.seed(self.path, [self.notice])
        client = waiting_for_amd()
        client.responses["amd"] = 429, {}, {"Retry-After": "720"}
        with patch.object(hunt.Summary, "cycle", side_effect=OSError), self.assertRaises(OSError):
            self.cycle(1000, client)
        self.assertEqual(self.state(), (1720, 1))
        self.assert_paused(self.cycle(1610), 110)

    def test_imported_pause_and_local_deadline_choose_later_without_rearming(self):
        for local_until, imported_until in ((1234, 1578), (1578, 1234)):
            with self.subTest(local_until=local_until):
                self.path = self.path.with_name(str(local_until) + ".db")
                notice = dict(self.notice, number=6, state="open",
                              body=f"<!-- oci-a1-hunter:retry-until:{imported_until} -->")
                LocalJournal.seed(self.path, [self.notice, notice])
                with closing(LocalJournal(self.path)) as journal:
                    journal.set_cooldown(local_until, 2)
                self.assert_paused(self.cycle(1200), 378)
                self.assertEqual(self.state(), (local_until, 2))
                self.assertTrue(self.cycle(1578).launch_bodies)
                with closing(LocalJournal(self.path, readonly=True)) as journal:
                    self.assertEqual(journal.api("GET", ISSUES + "/6")[1]["state"], "closed")

    def test_legacy_database_migrates_only_on_writer_open(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE hunt (completed INTEGER NOT NULL)")
            db.execute("INSERT INTO hunt VALUES (0)")
        before = self.path.read_bytes()
        self.assertEqual(self.state(), (0, 0))
        self.assertEqual(before, self.path.read_bytes())
        with closing(LocalJournal(self.path)) as journal:
            journal.set_cooldown(1250, 1)
        self.assertEqual(self.state(), (1250, 1))

    def test_corrupt_or_failed_persistence_never_appears_successful(self):
        LocalJournal.seed(self.path, [self.notice])
        with closing(LocalJournal(self.path)) as journal:
            journal.db.execute("PRAGMA query_only=ON")
            with self.assertRaises(hunt.HuntError):
                journal.set_cooldown(1250, 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE hunt SET throttles=-1")
        with self.assertRaises(hunt.HuntError):
            self.cycle(1000)

    def test_failed_cycle_reads_neither_clear_nor_extend_previous_pause(self):
        LocalJournal.seed(self.path, [self.notice])
        with closing(LocalJournal(self.path)) as journal:
            journal.set_cooldown(5500, 2)
        read = LocalJournal.cooldown
        reads = 0

        def fail_cycle_read(journal):
            nonlocal reads
            reads += 1
            if reads == 3:  # Opening the database and loading the round's count both succeeded.
                raise hunt.HuntError("cooldown unavailable")
            return read(journal)

        holds_fault = patch.object(hunt, "refresh_holds", side_effect=hunt.HuntError("holds unavailable"))
        for now, fault in ((1020, holds_fault), (1140, patch.object(LocalJournal, "cooldown", fail_cycle_read))):
            with self.subTest(now=now):
                client = waiting_for_amd()
                client.inventory_ok = True  # A previous cycle cannot authorize clearing this pause.
                with fault:
                    self.cycle(now, client)
                self.assertEqual(hunt.LAST_STATUS, "retry")
                self.assertFalse(client.inventory_ok)
                self.assertFalse(client.inventory_reads or client.launch_bodies or client.updates or client.reports)
                self.assertEqual(self.state(), (5500, 2))
        self.assertEqual(reads, 3)
        self.assert_paused(self.cycle(5499), 1)
        self.assertEqual(self.state(), (5500, 2))
        resumed = self.cycle(5500)
        self.assertTrue(resumed.inventory_ok)
        self.assertEqual((len(resumed.launch_bodies), len(resumed.updates)), (1, 1))
        self.assertEqual(self.state(), (0, 0))
