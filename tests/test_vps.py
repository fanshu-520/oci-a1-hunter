"""Exercise the VPS transport and ownership checks offline. No cloud credentials."""

import io
import os
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import hunt
import vps
from hunter.local_journal import ISSUES, LocalJournal
from tests.fakes import make_cfg
from tests.test_resize import Cloud, original


def record(number, body, state="open"):
    return {"number": number, "user": {"login": "github-actions[bot]"},
            "body": body, "state": state, "title": "test"}


class VPS(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GITHUB_REPOSITORY": vps.REPO,
                                                  "A1_RESIZE_MODE": "apply"}, clear=True))
        self.enterContext(patch.multiple(hunt, HUNT_A1=False, HUNT_AMD=True,
                                         DRY_RUN=True, CAPACITY_PRECHECK=True, LOOP_MINUTES=0))
        self.enterContext(patch.object(hunt.time, "sleep"))
        self.enterContext(patch.object(hunt, "remote_api", side_effect=AssertionError("GitHub write")))
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.state / "journal.db"
        self.host = original()["id"]
        self.rows = [
            record(2, hunt.ready_marker(self.host), "closed"),
            record(4, hunt.idle_marker(hunt.AMD_SHAPE)),
            record(5, f"{hunt.resize.MARKER}{hunt.resize.digest(self.host)}:idle:100:- -->"),
        ]
        self.cloud = Cloud()
        self.cloud.existing_amd = False

    def test_explicit_permission_required_before_import_or_run(self):
        with patch.object(vps, "APPROVAL", self.state / "absent"), patch.object(vps, "identity") as identity:
            for mode in ("import", "run"):
                with self.assertRaisesRegex(hunt.HuntError, "未授权"):
                    vps.main(mode)
            identity.assert_not_called()

    def test_preview_uses_readonly_copy(self):
        LocalJournal.seed(self.db, self.rows)
        before = self.db.read_bytes()
        with patch.object(hunt, "OciClient", return_value=self.cloud):
            self.assertEqual(0, vps.serve(self.db, None, make_cfg(), self.host, None, check=True))
        self.assertEqual(hunt.LAST_STATUS, "dry_run_ok")
        self.assertEqual(len(self.cloud.reports), 2)
        self.assertFalse(self.cloud.launch_bodies or self.cloud.updates)
        self.assertEqual(before, self.db.read_bytes())
        self.assertIsNone(hunt.LOCAL)

    def test_source_requires_stopped_and_drained(self):
        for state, status in [("active", "completed"), ("disabled_manually", "in_progress"),
                              ("disabled_manually", "queued"), ("disabled_manually", "waiting")]:
            with self.subTest(state=state, status=status):
                responses = [(200, {"id": vps.WORKFLOW_ID, "state": state}),
                             (200, {"object": {"sha": vps.BASE_SHA}}),
                             (200, {"workflow_runs": [{"status": status}]})]
                with patch.object(vps, "public_api", side_effect=responses), self.assertRaises(hunt.HuntError):
                    vps.check_source(takeover=True)

    def test_no_handoff_on_mismatch_or_inflight(self):
        vps.validate_snapshot(self.rows, self.host, takeover=True)
        with self.assertRaises(hunt.HuntError):
            vps.validate_snapshot(self.rows, "other", takeover=True)
        self.rows[1]["body"] = hunt.hold_marker(hunt.AMD_SHAPE)
        with self.assertRaises(hunt.HuntError):
            vps.validate_snapshot(self.rows, self.host, takeover=True)
        self.rows[1]["body"] = hunt.idle_marker(hunt.AMD_SHAPE)
        self.rows[2]["body"] = self.rows[2]["body"].replace(":idle:", ":pending:")
        with self.assertRaises(hunt.HuntError):
            vps.validate_snapshot(self.rows, self.host, takeover=True)

    @unittest.skipIf(os.name == "nt", "POSIX flock")
    def test_lock_rejects_second_process(self):
        with vps.exclusive(self.state):
            with self.assertRaises(hunt.HuntError), vps.exclusive(self.state):
                self.fail("two writers acquired the same lock")

    def mock_cycle(self, cloud):
        # Persist actual records in a temporary database between independent clients.
        with closing(LocalJournal(self.db)) as journal, (self.state / "writer.lock").open("a") as lock:
            local = vps.Runtime(journal, lock, self.db)
            with patch.object(vps, "require_approval"), patch.multiple(hunt, LOCAL=local, DRY_RUN=False):
                hunt.run(cloud, make_cfg())
            return journal.completed

    def test_uncertain_amd_survives_restart_without_duplicate(self):
        LocalJournal.seed(self.db, self.rows)
        self.cloud.responses["amd"] = (502, {}, {})
        self.assertFalse(self.mock_cycle(self.cloud))
        self.assertEqual(len(self.cloud.launch_bodies), 1)
        restarted = Cloud()
        restarted.existing_amd = False
        self.assertFalse(self.mock_cycle(restarted))
        self.assertFalse(restarted.launch_bodies or restarted.updates)
        self.assertEqual(hunt.LAST_STATUS, "pending")

    def test_ambiguous_resize_survives_restart(self):
        LocalJournal.seed(self.db, self.rows)
        first = Cloud()
        first.update = OSError("response lost")
        self.assertFalse(self.mock_cycle(first))
        self.assertEqual(len(first.updates), 1)
        restarted = Cloud()
        self.assertFalse(self.mock_cycle(restarted))
        self.assertFalse(restarted.updates)
        with closing(LocalJournal(self.db, readonly=True)) as journal:
            self.assertIn("unconfirmed", journal.api("GET", ISSUES + "/5")[1]["body"])

    def test_idle_legacy_record_reused_for_new_target_on_same_instance(self):
        key = hunt.resize.digest(self.host)
        self.rows[2]["body"] = f"<!-- oci-a1-hunter:resize-4x24:{key}:idle:100:- -->"
        LocalJournal.seed(self.db, self.rows)
        cloud = Cloud()
        self.assertFalse(self.mock_cycle(cloud))
        update, = cloud.updates
        self.assertEqual(update["body"]["shapeConfig"], {"ocpus": 2, "memoryInGBs": 12})
        self.assertFalse(cloud.launch_bodies)
        with closing(LocalJournal(self.db, readonly=True)) as journal:
            body = journal.api("GET", ISSUES + "/5")[1]["body"]
            self.assertIn(f"resize-2x12:{key}:pending:", body)
            self.assertNotIn("4x24", body)
        restarted = Cloud()
        self.assertFalse(self.mock_cycle(restarted))
        self.assertFalse(restarted.updates)

    def test_unresolved_legacy_update_never_resubmits_or_confirms_new_target(self):
        key = hunt.resize.digest(self.host)
        old = f"<!-- oci-a1-hunter:resize-4x24:{key}:pending:100:unconfirmed -->"
        self.rows[2]["body"] = old
        LocalJournal.seed(self.db, self.rows)
        for instance in (original(), original(2, 12), original(4, 24)):
            cloud = Cloud(instance)
            self.assertFalse(self.mock_cycle(cloud))
            self.assertEqual(hunt.LAST_STATUS, "resize_review")
            self.assertFalse(cloud.updates or cloud.launch_bodies)
        with closing(LocalJournal(self.db, readonly=True)) as journal:
            self.assertEqual(journal.api("GET", ISSUES + "/5")[1]["body"], old)

    def test_reboot_warns_even_when_amd_blocks_reconciliation(self):
        self.rows[2]["body"] = self.rows[2]["body"].replace(":idle:100:-", ":pending:100:unconfirmed")
        LocalJournal.seed(self.db, self.rows)
        log = io.StringIO()
        with closing(LocalJournal(self.db)) as journal, redirect_stdout(log), \
                patch("vps.time.time", return_value=150), patch.object(Path, "read_text", return_value="10 2"):
            runtime = vps.Runtime(journal, None, self.db)
            pending = vps.validate_snapshot(self.rows, self.host, takeover=False)
            runtime.observe_resize(pending, startup=True)
            runtime.observe_resize(pending)
        self.assertEqual(log.getvalue().count("<3>A1"), 1)
        self.assertIn("宿主重启", log.getvalue())
        self.assertIn("50 秒", log.getvalue())
        self.assertNotIn(self.host, log.getvalue())
        self.assertNotIn(pending.instance, log.getvalue())

    def test_reboot_at_target_does_not_imply_success_with_unknown_response(self):
        self.rows[2]["body"] = self.rows[2]["body"].replace(":idle:100:-", ":pending:100:unconfirmed")
        LocalJournal.seed(self.db, self.rows)
        restarted = Cloud(original(2, 12))
        self.assertFalse(self.mock_cycle(restarted))
        self.assertFalse(restarted.updates)
        self.assertEqual(hunt.LAST_STATUS, "resize_review")
        with closing(LocalJournal(self.db, readonly=True)) as journal:
            self.assertIn("unconfirmed", journal.api("GET", ISSUES + "/5")[1]["body"])

    def test_reboot_at_target_requires_matching_completed_work(self):
        work = hunt.resize.digest("matching-work")
        self.rows[2]["body"] = self.rows[2]["body"].replace(":idle:100:-", f":pending:100:{work}")
        LocalJournal.seed(self.db, self.rows)
        restarted = Cloud(original(2, 12))
        restarted.work = [{"id": "unrelated", "status": "SUCCEEDED"}]
        self.assertFalse(self.mock_cycle(restarted))
        self.assertFalse(restarted.updates)
        verified = Cloud(original(2, 12))
        verified.work = [{"id": "matching-work", "status": "SUCCEEDED"}]
        self.assertTrue(self.mock_cycle(verified))
        self.assertFalse(verified.updates)

    def test_vps_guard_rejects_dry_run_or_actions_context(self):
        with patch.object(hunt, "LOCAL") as local:
            with self.assertRaises(hunt.HuntError):
                hunt.require_live_writer()
            with patch.object(hunt, "DRY_RUN", False), patch.dict(os.environ, GITHUB_ACTIONS="true"):
                with self.assertRaises(hunt.HuntError):
                    hunt.require_live_writer()
            local.check_writer.assert_not_called()

    def test_only_finish_once_both_are_ready(self):
        LocalJournal.seed(self.db, self.rows)
        self.assertTrue(self.mock_cycle(Cloud(original(2, 12))))
        with closing(LocalJournal(self.db, readonly=True)) as journal:
            self.assertTrue(journal.completed)
            for number in (2, 4, 5):
                self.assertEqual(journal.api("GET", f"{ISSUES}/{number}")[1]["state"], "closed")
