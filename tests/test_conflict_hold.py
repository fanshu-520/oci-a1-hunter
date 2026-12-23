"""An ambiguous AMD identity needs manual resolution, even after a VPS restart."""

import unittest
from contextlib import closing
from unittest.mock import patch

import hunt
import vps
from hunter.local_journal import ISSUES, LocalJournal
from tests import test_vps
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd
from tests.test_launch_recovery import amd
from tests.test_resize import Cloud, original


class ConflictHoldTest(unittest.TestCase):
    def setUp(self):
        self.session = test_vps.VPS()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.hold = hunt.hold_marker(hunt.AMD_SHAPE)
        self.idle = hunt.idle_marker(hunt.AMD_SHAPE)
        self.candidate = amd("RUNNING")

    def seed(self, body, name="journal"):
        self.session.db = self.session.state / f"{name}.db"
        self.session.rows[1]["body"] = body
        LocalJournal.seed(self.session.db, self.session.rows)

    def blocked(self, cloud):
        self.assertFalse(self.session.mock_cycle(cloud))
        self.assertFalse(cloud.launch_bodies or cloud.updates or cloud.reads)
        with closing(LocalJournal(self.session.db, readonly=True)) as journal:
            rows = list(vps.bot_history(journal.api, ISSUES))
            vps.validate_snapshot(rows, self.session.host, takeover=False)
            self.assertEqual(len(rows), 3)
            row = journal.api("GET", ISSUES + "/4")[1]
        self.assertEqual(row["state"], "open")
        self.assertIn(self.hold, row["body"])
        self.assertIn(hunt.AMD_CONFLICT, row["body"])
        self.assertNotIn(self.candidate["id"], row["body"])
        return row["body"]

    def test_ambiguous_list_never_becomes_an_order_or_a_completion(self):
        collisions = ([dict(self.candidate, shape="other")], [dict(self.candidate, displayName="other")],
                      [self.candidate, dict(self.candidate, id="another")], [dict(self.candidate, id="  ")])
        for index, rows in enumerate(collisions):
            for quota in (False, True):
                with self.subTest(index=index, quota=quota):
                    self.seed(self.idle + (hunt.AMD_QUOTA if quota else ""), f"{index}-{quota}")
                    cloud = waiting_for_amd()
                    cloud.extra.extend(rows)
                    body = self.blocked(cloud)
                    self.assertEqual(hunt.AMD_QUOTA in body, quota)
                    self.assertNotIn(hunt.ID_PREFIX, body)
                    self.assertEqual(self.blocked(waiting_for_amd()), body)
                    self.assertEqual(self.blocked(Cloud(original(2, 12))), body)

    def test_final_prelaunch_inventory_holds_conflicts_too(self):
        self.seed(self.idle)
        cloud = waiting_for_amd()
        listing = cloud.list_all

        def appear(*args, **kwargs):
            rows = listing(*args, **kwargs)
            if cloud.inventory_reads == 2:
                rows.append(dict(self.candidate, shape="other"))
            return rows

        with patch.object(cloud, "list_all", side_effect=appear):
            body = self.blocked(cloud)
        self.assertEqual(self.blocked(Cloud()), body)

    def test_existing_hold_keeps_its_digest_but_cannot_auto_claim_a_survivor(self):
        digest = hunt.resize.digest("amd")
        for known in (False, True):
            self.seed(self.hold + (f"\n{hunt.ID_PREFIX}{digest} -->" if known else ""), str(known))
            cloud = Cloud()
            cloud.extra.append(self.candidate)
            body = self.blocked(cloud)
            self.assertEqual(digest in body, known)
            self.assertEqual(self.blocked(Cloud(original(2, 12))), body)

    def test_one_different_id_keeps_the_original_digest_and_needs_manual_review(self):
        digest = hunt.resize.digest("amd")
        for state in ("RUNNING", "PROVISIONING", "STOPPED"):
            with self.subTest(state=state):
                self.seed(self.hold + f"\n{hunt.ID_PREFIX}{digest} -->", state)
                cloud = waiting_for_amd()
                cloud.extra.append(amd(state))
                body = self.blocked(cloud)
                self.assertIn(digest, body)
                self.assertEqual(self.blocked(waiting_for_amd()), body)
                self.assertEqual(self.blocked(Cloud(original(2, 12))), body)

    def test_only_an_actual_id_change_turns_a_previous_notice_into_a_conflict(self):
        self.session.rows[1]["state"] = "closed"
        self.session.rows.append(test_vps.record(6, hunt.ready_marker("amd") + "\n" + hunt.AMD_READY, "closed"))
        self.seed(self.idle)
        self.assertFalse(self.session.mock_cycle(waiting_for_amd()))
        with closing(LocalJournal(self.session.db, readonly=True)) as journal:
            self.assertEqual(journal.api("GET", ISSUES + "/7")[0], 404)
        cloud = waiting_for_amd()
        cloud.extra.append(self.candidate)
        self.assertFalse(self.session.mock_cycle(cloud))
        self.assertFalse(self.session.mock_cycle(Cloud(original(2, 12))))
        with closing(LocalJournal(self.session.db, readonly=True)) as journal:
            self.assertIn(hunt.AMD_CONFLICT, journal.api("GET", ISSUES + "/7")[1]["body"])

    def test_transient_same_id_or_terminated_other_id_does_not_create_a_conflict(self):
        digest = hunt.resize.digest("amd")
        for state in ("STOPPED", "PROVISIONING", "TERMINATED"):
            with self.subTest(state=state):
                self.seed(self.hold + f"\n{hunt.ID_PREFIX}{digest} -->", state)
                cloud = waiting_for_amd()
                cloud.extra.append(dict(amd(state), id="other" if state == "TERMINATED" else "amd"))
                self.assertFalse(self.session.mock_cycle(cloud))
                self.assertFalse(cloud.launch_bodies or cloud.updates)
                self.assertTrue(self.session.mock_cycle(Cloud(original(2, 12))))

    def test_known_id_conflict_survives_save_retry_until_manual_closure(self):
        self.seed(self.hold)
        cloud = waiting_for_amd(original(2, 12))
        cloud.known_ids[hunt.AMD_SHAPE] = "amd"
        cloud.extra.append(self.candidate)
        with patch.object(hunt, "write_record", return_value=False):
            self.assertFalse(self.session.mock_cycle(cloud))
        cloud.extra.pop()
        cloud.existing_amd = True
        self.assertIn(hunt.resize.digest("amd"), self.blocked(cloud))
        self.blocked(Cloud(original(2, 12)))
        with closing(LocalJournal(self.session.db)) as journal:
            journal.api("PATCH", ISSUES + "/4", {"state": "closed"})
        self.assertTrue(self.session.mock_cycle(cloud))
        self.assertFalse(cloud.launch_bodies or cloud.updates)

    def test_manual_closure_allows_clean_reconciliation_on_the_same_client(self):
        self.seed(self.idle)
        cloud = waiting_for_amd()
        cloud.extra.append(dict(self.candidate, displayName="other"))
        self.blocked(cloud)
        cloud.extra.pop()
        self.blocked(cloud)
        with closing(LocalJournal(self.session.db)) as journal:
            journal.api("PATCH", ISSUES + "/4", {"state": "closed"})
        self.assertFalse(self.session.mock_cycle(cloud))
        self.assertEqual((len(cloud.launch_bodies), len(cloud.updates)), (1, 1))

    def test_previous_undigested_hold_without_conflict_still_reconciles(self):
        self.seed(self.hold)
        self.assertTrue(self.session.mock_cycle(Cloud(original(2, 12))))

    def test_failed_conflict_patch_retries_before_accepting_a_survivor(self):
        self.seed(self.hold)
        cloud = Cloud(original(2, 12))
        cloud.extra.append(self.candidate)
        with patch.object(hunt, "write_record", return_value=False):
            self.assertFalse(self.session.mock_cycle(cloud))
        cloud.extra.pop()
        self.blocked(cloud)
        self.blocked(Cloud(original(2, 12)))

    def test_conflict_after_previous_ready_notice_is_also_durable(self):
        self.session.rows[1]["state"] = "closed"
        self.session.rows.append(test_vps.record(6, hunt.ready_marker("amd") + "\n" + hunt.AMD_READY))
        self.seed(self.idle)
        cloud = Cloud(original(2, 12))
        cloud.extra.append(self.candidate)
        self.assertFalse(self.session.mock_cycle(cloud))
        self.assertFalse(self.session.mock_cycle(Cloud(original(2, 12))))
        with closing(LocalJournal(self.session.db, readonly=True)) as journal:
            self.assertIn(hunt.AMD_CONFLICT, journal.api("GET", ISSUES + "/7")[1]["body"])

    def test_ambiguous_dry_run_never_writes_the_journal(self):
        self.seed(self.idle)
        before = self.session.db.read_bytes()
        cloud = Cloud()
        cloud.extra.append(self.candidate)
        with patch.object(hunt, "OciClient", return_value=cloud):
            self.assertEqual(vps.serve(self.session.db, None, make_cfg(), self.session.host, None, check=True), 2)
        self.assertFalse(cloud.launch_bodies or cloud.updates)
        self.assertEqual(self.session.db.read_bytes(), before)

    def test_broken_conflict_markers_cannot_be_interpreted_as_idle(self):
        for body in (hunt.AMD_CONFLICT, self.idle + hunt.AMD_CONFLICT,
                     self.hold + hunt.AMD_CONFLICT * 2, self.hold + hunt.AMD_CONFLICT + hunt.AMD_MISS):
            with self.assertRaises(hunt.HuntError):
                vps.Runtime.check_launch_record([test_vps.record(4, body)])
