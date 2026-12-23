"""AMD launch evidence must outlive the client that first observed it."""

import unittest
from contextlib import closing
from unittest.mock import patch

import hunt
import vps
from hunter.local_journal import ISSUES, LocalJournal
from tests import test_resize, test_vps
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd


def amd(state):
    return dict(id="observed-amd", displayName=hunt.AMD_DISPLAY_NAME,
                shape=hunt.AMD_SHAPE, lifecycleState=state)


class LaunchRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()

    def assert_held_after_restart(self, client, *, observed=False):
        self.assertEqual(len(client.updates), 0)
        fresh = waiting_for_amd()  # Same journal, no in-memory IDs and no visible AMD.
        self.assertEqual(hunt.run(fresh, make_cfg()), 0)
        self.assertEqual((len(fresh.launch_bodies), len(fresh.updates)), (0, 0))
        self.assertIn(hunt.AMD_SHAPE, fresh.holds)
        if observed:
            self.assertEqual(fresh.holds[hunt.AMD_SHAPE].digest, hunt.resize.digest("observed-amd"))
            self.assertNotIn("observed-amd", str(self.session.issues))
        self.assertFalse(self.session.disabled)

    def test_error_with_work_id_keeps_hold_even_on_quota_or_capacity_error(self):
        for code, reason in ((500, "OutOfHostCapacity"), (400, "QuotaExceeded"), (429, "TooManyRequests")):
            with self.subTest(code=code), patch.dict(self.session.issues):
                client = waiting_for_amd()
                headers = {"Opc-Work-Request-Id": "private-work-id", "Retry-After": "375"}
                client.responses["amd"] = code, {"code": reason}, headers
                self.session.check("rate_limited" if code == 429 else "pending", client)
                self.assertEqual(len(client.launch_bodies), 1)
                self.assertNotIn("private-work-id", str(self.session.issues))
                if code == 429:
                    self.assertEqual(client.retry_after, 375)
                self.assert_held_after_restart(client)

    def test_amd_appearing_in_last_prelaunch_inventory_survives_restart(self):
        client = waiting_for_amd()
        listing = client.list_all

        def appear(host, path, query=None):
            items = listing(host, path, query)
            if path.endswith("/instances") and client.inventory_reads == 2:
                items.append(amd("PROVISIONING"))
            return items

        with patch.object(client, "list_all", side_effect=appear):
            self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertEqual(len(client.launch_bodies), 0)
        self.assert_held_after_restart(client, observed=True)

    def test_nonrunning_amd_without_prior_notice_survives_empty_inventory(self):
        for state in ("STOPPED", "REBOOTING"):
            with self.subTest(state=state), patch.dict(self.session.issues):
                client = waiting_for_amd()
                client.extra.append(amd(state))
                self.assertEqual(hunt.run(client, make_cfg()), 0)
                self.assertEqual(len(client.launch_bodies), 0)
                self.assert_held_after_restart(client, observed=True)

    def test_nonrunning_amd_does_not_replace_quota_pause(self):
        pause = self.session.issue(3, hunt.idle_marker(hunt.AMD_SHAPE) + "\n" + hunt.AMD_QUOTA)
        for state in ("STOPPED", "PROVISIONING"):
            with self.subTest(state=state), patch.dict(self.session.issues, {3: pause.copy()}):
                client = waiting_for_amd()
                client.extra.append(amd(state))
                self.assertEqual(hunt.run(client, make_cfg()), 0)
                self.assertEqual((len(client.launch_bodies), len(client.updates)), (0, 0))
                fresh = waiting_for_amd()
                self.assertEqual(hunt.run(fresh, make_cfg()), 0)
                self.assertEqual(fresh.amd_result, "pending")
                self.assertFalse(fresh.launch_bodies or fresh.updates)
                self.assertIn(hunt.AMD_QUOTA, self.session.issues[3]["body"])
                self.assertEqual(fresh.holds[hunt.AMD_SHAPE].digest, hunt.resize.digest("observed-amd"))


class VPSLaunchRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.session = test_vps.VPS()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        LocalJournal.seed(self.session.db, self.session.rows)

    @staticmethod
    def late_inventory(client, matches, *, read=3):
        listing = client.list_all

        def appear(host, path, query=None):
            items = listing(host, path, query)
            if path.endswith("/instances") and client.inventory_reads == read:
                items.extend(matches)
            return items

        return patch.object(client, "list_all", new=appear)

    def test_amd_first_seen_before_put_or_completion_survives_empty_restart(self):
        for state, size in (("PROVISIONING", (1, 6)), ("STOPPED", (1, 6)), ("RUNNING", (2, 12))):
            with self.subTest(state=state):
                self.session.db = self.session.state / f"{state}.db"
                LocalJournal.seed(self.session.db, self.session.rows)
                client = waiting_for_amd(test_resize.original(*size))
                with self.late_inventory(client, [amd(state)]):
                    self.assertFalse(self.session.mock_cycle(client))
                self.assertEqual(hunt.LAST_STATUS, "pending")
                self.assertEqual((len(client.launch_bodies), len(client.updates)), (1, 0))
                self.assertEqual(client.inventory_reads, 3)
                fresh = waiting_for_amd()
                self.assertFalse(self.session.mock_cycle(fresh))
                self.assertFalse(fresh.launch_bodies or fresh.updates)
                self.assertEqual(fresh.holds[hunt.AMD_SHAPE].digest, hunt.resize.digest("observed-amd"))
                with closing(LocalJournal(self.session.db, readonly=True)) as journal:
                    self.assertEqual(journal.api("GET", ISSUES + "/5")[1], self.session.rows[2])
                    self.assertEqual(len(journal.api("GET", ISSUES)[1]), 3)

    def assert_identity_conflict(self):
        with closing(LocalJournal(self.session.db, readonly=True)) as journal:
            self.assertFalse(journal.completed)
            self.assertIn(hunt.AMD_CONFLICT, journal.api("GET", ISSUES + "/4")[1]["body"])
            self.assertFalse(any(hunt.AMD_READY in row["body"] for row in journal.api("GET", ISSUES)[1]))
        fresh = waiting_for_amd()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertFalse(fresh.launch_bodies or fresh.updates)

    def test_incomplete_or_misplaced_amd_keeps_conflict_at_every_inventory(self):
        target = amd("RUNNING")
        bad = [{k: v for k, v in target.items() if k != field} for field in ("id", "shape", "displayName")]
        bad.extend([dict(target, id=None), dict(target, compartmentId="other")])
        for index, item in enumerate(bad):
            for read in (1, 2, 3):
                with self.subTest(index=index, read=read):
                    self.session.db = self.session.state / f"identity-{index}-{read}.db"
                    LocalJournal.seed(self.session.db, self.session.rows)
                    client = waiting_for_amd()
                    with self.late_inventory(client, [item], read=read):
                        self.assertFalse(self.session.mock_cycle(client))
                    self.assertEqual((len(client.launch_bodies), len(client.updates)), (int(read == 3), 0))
                    self.assert_identity_conflict()

    def test_wrong_compartment_never_completes_or_updates_the_original(self):
        for cores in (1, 2):
            with self.subTest(cores=cores):
                self.session.db = self.session.state / f"compartment-{cores}.db"
                LocalJournal.seed(self.session.db, self.session.rows)
                client = waiting_for_amd(test_resize.original(cores, cores * 6))
                client.extra.append(dict(amd("RUNNING"), compartmentId="other"))
                self.assertFalse(self.session.mock_cycle(client))
                self.assertFalse(client.launch_bodies or client.updates or client.reads)
                self.assert_identity_conflict()

    def test_wrong_compartment_on_exact_get_preserves_original_hold(self):
        client = waiting_for_amd()
        del client.responses["amd"]
        self.assertFalse(self.session.mock_cycle(client))
        client.responses[hunt.resize.instance_path("amd")] = (
            200, dict(amd("RUNNING"), id="amd", compartmentId="other"), {})
        self.assertFalse(self.session.mock_cycle(client))
        self.assertEqual((len(client.launch_bodies), len(client.updates)), (1, 0))
        self.assertEqual(client.holds[hunt.AMD_SHAPE].digest, hunt.resize.digest("amd"))
        self.assert_identity_conflict()

    def test_matching_compartment_and_id_allow_confirmed_completion(self):
        client = waiting_for_amd(test_resize.original(2, 12))
        del client.responses["amd"]
        self.assertFalse(self.session.mock_cycle(client))
        ready = dict(amd("RUNNING"), id="amd", compartmentId=make_cfg().compartment_ocid)
        client.responses[hunt.resize.instance_path("amd")] = 200, ready, {}
        with self.late_inventory(client, [ready], read=client.inventory_reads + 2):
            self.assertTrue(self.session.mock_cycle(client))
        self.assertEqual((len(client.launch_bodies), len(client.updates)), (1, 0))

    def test_unrelated_incomplete_instance_does_not_lock_amd(self):
        client = waiting_for_amd()
        client.extra.append(dict(shape="other", displayName="other", lifecycleState="RUNNING"))
        self.assertFalse(self.session.mock_cycle(client))
        self.assertFalse(client.launch_bodies or client.updates)
        fresh = waiting_for_amd()
        fresh.extra.append(dict(amd("RUNNING"), id=None, lifecycleState="TERMINATED"))
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual((len(fresh.launch_bodies), len(fresh.updates)), (1, 1))

    def test_new_quota_pause_and_late_collision_both_survive_restart(self):
        client = waiting_for_amd()
        client.responses["amd"] = 400, {"code": "QuotaExceeded"}, {}
        with self.late_inventory(client, [amd("RUNNING"), dict(amd("RUNNING"), id="other")]):
            self.assertFalse(self.session.mock_cycle(client))
        self.assertFalse(client.updates)
        with closing(LocalJournal(self.session.db, readonly=True)) as journal:
            body = journal.api("GET", ISSUES + "/4")[1]["body"]
            self.assertIn(hunt.AMD_CONFLICT, body)
            self.assertIn(hunt.AMD_QUOTA, body)
        self.assertFalse(self.session.mock_cycle(test_resize.Cloud(test_resize.original(2, 12))))

    def test_changed_ready_amd_id_at_completion_blocks_even_if_first_id_returns(self):
        client = test_resize.Cloud(test_resize.original(2, 12))
        listing = client.list_all

        def replace(host, path, query=None):
            items = listing(host, path, query)
            if path.endswith("/instances") and client.inventory_reads == 2:
                items[-1] = amd("RUNNING")
            return items

        with patch.object(client, "list_all", new=replace):
            self.assertFalse(self.session.mock_cycle(client))
        self.assertEqual(client.amd_result, "conflict")
        fresh = test_resize.Cloud(test_resize.original(2, 12))
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertFalse(fresh.launch_bodies or fresh.updates or fresh.reads)

    def test_late_hold_write_failure_retries_only_the_marker(self):
        client = waiting_for_amd()
        write = hunt.write_record

        def fail_late(*args, **kwargs):
            return False if client.inventory_reads >= 3 else write(*args, **kwargs)

        with (self.late_inventory(client, [amd("PROVISIONING")]),
              patch.object(hunt, "write_record", new=fail_late)):
            self.assertFalse(self.session.mock_cycle(client))
        self.assertEqual(hunt.LAST_STATUS, "retry")
        self.assertIn(hunt.AMD_SHAPE, client.pending)
        self.assertFalse(self.session.mock_cycle(client))
        self.assertEqual((len(client.launch_bodies), len(client.updates)), (1, 0))
        fresh = waiting_for_amd()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertFalse(fresh.launch_bodies or fresh.updates)

    def test_late_amd_in_preview_never_writes_the_journal(self):
        client = waiting_for_amd(test_resize.original(2, 12))
        before = self.session.db.read_bytes()
        with (self.late_inventory(client, [amd("RUNNING")], read=2),
              patch.object(hunt, "OciClient", return_value=client)):
            self.assertEqual(vps.serve(self.session.db, None, make_cfg(), self.session.host, None, check=True), 2)
        self.assertFalse(client.launch_bodies or client.updates)
        self.assertEqual(self.session.db.read_bytes(), before)

    def test_first_running_amd_survives_notice_failure_and_immediate_restart(self):
        client = waiting_for_amd()
        client.extra.append(amd("RUNNING"))
        with patch.object(hunt, "notify_ready", return_value=False) as notify:
            self.assertFalse(self.session.mock_cycle(client))
        notify.assert_called_once()
        self.assertEqual((len(client.launch_bodies), len(client.updates)), (0, 0))
        fresh = waiting_for_amd()
        self.assertFalse(self.session.mock_cycle(fresh))
        self.assertEqual((len(fresh.launch_bodies), len(fresh.updates)), (0, 0))
        self.assertEqual(fresh.holds[hunt.AMD_SHAPE].digest, hunt.resize.digest("observed-amd"))

    def test_approval_revoked_during_prelaunch_inventory_stops_both_writes(self):
        client = waiting_for_amd()

        def approval():
            if client.inventory_reads >= 2:
                raise hunt.HuntError("approval revoked")

        with (closing(LocalJournal(self.session.db)) as journal,
              (self.session.state / "writer.lock").open("a") as lock,
              patch.object(vps, "require_approval", side_effect=approval),
              patch.multiple(hunt, LOCAL=vps.Runtime(journal, lock, self.session.db), DRY_RUN=False)):
            self.assertEqual(hunt.run(client, make_cfg()), 0)
            self.assertEqual(client.inventory_reads, 2)
            self.assertEqual((len(client.launch_bodies), len(client.updates)), (0, 0))
            self.assertEqual(journal.api("GET", ISSUES + "/4")[1], self.session.rows[1])
