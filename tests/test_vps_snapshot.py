"""VPS restart, journal integrity and local AD discovery, without credentials."""

import io
import os
import tempfile
import unittest
from contextlib import closing, nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

import hunt
import vps
from hunter.local_journal import ISSUES, LocalJournal
from tests.fakes import make_cfg
from tests.test_resize import Cloud, original
from tests.test_vps import record


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_REPOSITORY": vps.REPO, "A1_RESIZE_MODE": "apply",
        }, clear=True))
        self.enterContext(patch.multiple(hunt, DRY_RUN=False, HUNT_A1=False,
                                         HUNT_AMD=True, LOOP_MINUTES=0))
        self.enterContext(patch.object(hunt.time, "sleep"))
        self.enterContext(patch.object(hunt, "remote_api", side_effect=AssertionError("GitHub")))
        self.enterContext(patch.object(vps, "require_approval"))
        self.host = original()["id"]
        self.notice = record(2, hunt.ready_marker(self.host), "closed")
        self.amd = record(4, hunt.idle_marker(hunt.AMD_SHAPE))
        self.a1 = record(5, f"{hunt.resize.MARKER}{hunt.resize.digest(self.host)}:idle:100:- -->")

    def run_once(self, rows, cloud, *, damage=None):
        """Run the actual startup and one complete live-loop round in isolation."""
        class RoundFinished(Exception):
            pass

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = directory / "journal.db"
        LocalJournal.seed(db, rows)
        run_round = hunt.run_round

        def once(*args):
            if damage:
                hunt.LOCAL.journal.api("PATCH", f"{ISSUES}/{damage}", {"body": "lost marker"})
            run_round(*args)
            raise RoundFinished

        with (patch.object(hunt, "OciClient", return_value=cloud), patch.object(hunt, "run_round", once),
              (directory / "writer.lock").open("a") as lock, self.assertRaises(RoundFinished)):
            vps.serve(db, None, make_cfg(), self.host, lock, check=False)
        self.assertIsNone(hunt.LOCAL)
        with closing(LocalJournal(db, readonly=True)) as journal:
            self.assertFalse(journal.completed)
            return {i["number"]: i for i in journal.api("GET", ISSUES)[1]}

    def test_resize_damage_survives_restart_without_blocking_amd_or_replaying_a1(self):
        wrong = self.a1["body"].replace(hunt.resize.digest(self.host), "0" * 64)
        for bad in ([record(5, "lost marker")], [record(5, hunt.resize.MARKER + "broken")],
                    [record(5, wrong)], [self.a1, dict(self.a1, number=8)]):
            rows = [self.notice, self.amd, *bad]
            for takeover in (True, False):
                with self.assertRaises(hunt.HuntError):
                    vps.validate_snapshot(rows, self.host, takeover=takeover)
            cloud = Cloud()
            cloud.existing_amd = False
            cloud.responses["amd"] = 500, {"code": "OutOfHostCapacity"}, {}
            saved = self.run_once(rows, cloud)
            self.assertEqual(len(cloud.launch_bodies), 1)
            self.assertEqual(cloud.resize_result, "resize_review")
            self.assertFalse(cloud.updates)
            for item in bad:
                self.assertEqual(saved[item["number"]], item)

    def test_restart_still_requires_host_identity_and_intact_launch_record(self):
        idle, held = hunt.idle_marker(hunt.AMD_SHAPE), hunt.hold_marker(hunt.AMD_SHAPE)
        for body in ("missing", idle + held, idle * 2, held + hunt.AMD_MISS,
                     hunt.AMD_QUOTA, idle + self.a1["body"]):
            with self.assertRaises(hunt.HuntError):
                vps.validate_snapshot([self.notice, record(4, body), self.a1], self.host,
                                      takeover=False, recovering=True)
        with self.assertRaises(hunt.HuntError):
            vps.validate_snapshot([self.notice, self.amd, self.a1], "different-host",
                                  takeover=False, recovering=True)
        with self.assertRaises(hunt.HuntError):
            vps.validate_snapshot([self.notice, self.amd, dict(self.amd, number=8), self.a1],
                                  self.host, takeover=False, recovering=True)

    def test_recheck_after_startup_blocks_unknown_launch_and_premature_completion(self):
        rows = [self.notice, self.amd, self.a1]
        missing = Cloud()
        missing.existing_amd = False
        self.run_once(rows, missing, damage=4)
        self.assertFalse(missing.launch_bodies or missing.updates)
        ready = Cloud(original(2, 12))
        saved = self.run_once(rows, ready, damage=5)
        self.assertEqual(ready.resize_result, "resize_review")
        self.assertFalse(ready.updates)
        self.assertEqual(saved[5]["body"], "lost marker")

    def test_damaged_or_ambiguous_held_id_cannot_be_treated_as_a_legacy_hold(self):
        held = hunt.hold_marker(hunt.AMD_SHAPE)
        digest = hunt.ID_PREFIX + "a" * 64 + " -->"
        for body in (held + digest * 2, held + hunt.ID_PREFIX + "short -->", self.amd["body"] + digest):
            with self.subTest(body=body), self.assertRaises(hunt.HuntError):
                vps.validate_snapshot([self.notice, record(4, body), self.a1], self.host, takeover=False)
        vps.validate_snapshot([self.notice, record(4, held), self.a1], self.host, takeover=False)

    def test_incomplete_read_cannot_signal_pending_resize_resolved(self):
        pending = dict(self.a1, body=self.a1["body"].replace(":idle:100:-", ":pending:100:unconfirmed"))
        with (patch.object(vps.Runtime, "observe_resize", autospec=True) as observe,
              patch.object(hunt, "refresh_holds", side_effect=hunt.HuntError("temporary"))):
            self.run_once([self.notice, self.amd, pending], Cloud())
        observe.assert_called_once()
        self.assertTrue(observe.call_args.kwargs["startup"])
        self.assertEqual(observe.call_args.args[1].work, "unconfirmed")

    def test_missing_history_after_startup_does_not_reinitialize_a_record(self):
        for number in (2, 4, 5):
            with self.subTest(number=number), self.assertRaises(hunt.HuntError):
                vps.Runtime.check_launch_record([], {2, 4, 5} - {number})

    def test_closed_resize_record_does_not_let_another_notified_a1_replace_the_host(self):
        # The in-memory cloud contains a different, fully addressable A1 with the same name.
        other_notice = dict(self.notice, number=7)
        self.host = "ocid1.instance.current-host"
        closed = record(5, f"{hunt.resize.MARKER}{hunt.resize.digest(self.host)}:idle:100:- -->", "closed")
        rows = [record(2, hunt.ready_marker(self.host), "closed"), self.amd, closed, other_notice]
        for mode, size, expected in (("apply", (1, 6), "resize_review"), ("apply", (2, 12), "resize_review"),
                                     ("off", (2, 12), "amd_ready")):
            with self.subTest(mode=mode, size=size), patch.dict(os.environ, A1_RESIZE_MODE=mode):
                cloud = Cloud(original(*size))
                saved = self.run_once(rows, cloud)
                self.assertEqual(hunt.LAST_STATUS, expected)
                self.assertFalse(cloud.reads or cloud.updates or cloud.launch_bodies)
                self.assertEqual(saved[5], closed)
                self.assertFalse(any(hunt.resize.success_marker(original()["id"]) in row["body"]
                                     for row in saved.values()))

    def prepare_check(self, rows=None):
        cfg = make_cfg()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(directory) / "journal.db"
        LocalJournal.seed(db, rows or [self.notice, self.amd, self.a1])
        (db.parent / "user.ocid").write_text(cfg.user_ocid, encoding="ascii")
        self.enterContext(patch.dict(os.environ, STATE_DIRECTORY=directory, CREDENTIALS_DIRECTORY=directory))
        self.enterContext(patch.object(vps, "exclusive", return_value=nullcontext()))
        self.enterContext(patch.object(vps, "identity", return_value=(self.host, cfg)))
        self.enterContext(patch.multiple(hunt, LOOP_MINUTES=50, RETRY_SECONDS=120, CAPACITY_PRECHECK=True))
        return db, cfg

    def test_check_probes_work_access_once_readonly_and_reports_denial_or_throttle(self):
        db, cfg = self.prepare_check()
        before = db.read_bytes()
        for status, data in ((200, []), (403, {}), (404, {}), (429, {})):
            cloud = Cloud()
            cloud.existing_amd = False
            cloud.responses["work_access"] = status, data, {"Retry-After": "720"}
            with (self.subTest(status=status), patch.object(hunt, "OciClient", return_value=cloud),
                  redirect_stdout(io.StringIO()) as log,
                  patch.object(cloud, "request", wraps=cloud.request) as requests):
                self.assertEqual(vps.main("check"), 0 if status == 200 else 2)
                self.assertEqual(hunt.LAST_STATUS, "dry_run_ok" if status == 200 else "dry_run_incomplete")
                self.assertEqual([c for c in requests.call_args_list if c.args[2].endswith("/workRequests")],
                                 [call("GET", hunt.IAAS_HOST, "/20160918/workRequests",
                                       query={"compartmentId": cfg.compartment_ocid,
                                              "resourceId": self.host, "limit": 1})])
                self.assertEqual(cloud.retry_after, 720 if status == 429 else 0)
                waits = [s for s in log.getvalue().splitlines() if s.startswith("retry_after_s=")]
                self.assertEqual(waits, ["retry_after_s=720"] if status == 429 else [])
                self.assertFalse(cloud.updates or cloud.launch_bodies)
                self.assertEqual(db.read_bytes(), before)

    def test_damaged_work_table_blocks_readable_list_but_never_masks_throttling(self):
        db, cfg = self.prepare_check()
        with closing(LocalJournal(db)) as journal:
            journal.db.execute("CREATE TABLE work_request(id INTEGER, work_id TEXT)")
        before = db.read_bytes()
        done = dict(id="old-job", status="SUCCEEDED", compartmentId=cfg.compartment_ocid)
        for status, data in ((200, []), (200, [done]), (404, {"code": "NotAuthorizedOrNotFound"}), (429, {})):
            cloud = Cloud()
            cloud.existing_amd = False
            cloud.responses["work_access"] = status, data, {"Retry-After": "720"}
            with (self.subTest(status=status, data=data), patch.object(hunt, "OciClient", return_value=cloud),
                  patch.object(cloud, "request", wraps=cloud.request) as requests, redirect_stdout(io.StringIO()) as log):
                self.assertEqual(vps.main("check"), 2)
                self.assertEqual(hunt.LAST_STATUS, "dry_run_incomplete")
                self.assertEqual(cloud.retry_after, 720 if status == 429 else 0)
                self.assertEqual("工作请求记录表结构无效" in log.getvalue(), status != 429)
                self.assertEqual(sum("/workRequests" in c.args[2] for c in requests.call_args_list), 1)
                self.assertFalse(cloud.updates or cloud.launch_bodies)
                self.assertEqual(db.read_bytes(), before)

    def test_list_denial_allows_direct_recovery_only_with_reconciled_history(self):
        for status, code, state, expected in (
                (404, "NotAuthorizedOrNotFound", "idle", 0),
                (404, "NotFound", "idle", 2),
                (403, "NotAuthorized", "idle", 2),
                (404, "NotAuthorizedOrNotFound", "pending", 2),
                (404, "NotAuthorizedOrNotFound", "missing", 2)):
            a1 = dict(self.a1, body=self.a1["body"].replace(":idle:", f":{state}:"))
            if state == "missing":
                a1 = dict(self.a1, state="closed")
            db, _ = self.prepare_check([self.notice, self.amd, a1])
            before = db.read_bytes()
            cloud = Cloud()
            cloud.existing_amd = False
            cloud.responses["work_access"] = status, {"code": code, "message": "PRIVATE"}, {}
            with (self.subTest(status=status, code=code, state=state),
                  patch.object(hunt, "OciClient", return_value=cloud), redirect_stdout(io.StringIO()) as log):
                self.assertEqual(vps.main("check"), expected)
                self.assertEqual("新工作按精确 ID 核验" in log.getvalue(), expected == 0)
                self.assertNotIn("PRIVATE", log.getvalue())
                self.assertFalse(cloud.updates or cloud.launch_bodies)
                self.assertEqual(db.read_bytes(), before)

    def test_check_rejects_contradictory_work_and_incomplete_jobs(self):
        db, cfg = self.prepare_check()
        before = db.read_bytes()
        good = dict(id="old-job", status="SUCCEEDED", compartmentId=cfg.compartment_ocid)
        for rows, expected in (([good], 0), ([dict(good, status="CANCELED")], 0),
                               ([dict(good, status="ACCEPTED")], 2), ([{}], 2),
                               ([dict(good, status="IN_PROGRESS")], 2),
                               ([dict(good, compartmentId="wrong")], 2),
                               ([dict(good, resourceId="wrong")], 2), ([good, good], 2)):
            cloud = Cloud()
            cloud.existing_amd = False
            cloud.responses["work_access"] = 200, rows, {}
            with self.subTest(rows=rows), patch.object(hunt, "OciClient", return_value=cloud):
                self.assertEqual(vps.main("check"), expected)
                self.assertFalse(cloud.updates or cloud.launch_bodies)
                self.assertEqual(db.read_bytes(), before)

    def test_completed_database_cannot_fall_back_to_direct_recovery(self):
        db, _ = self.prepare_check()
        with closing(LocalJournal(db)) as journal:
            self.assertTrue(journal.complete())
        before = db.read_bytes()
        cloud = Cloud()
        cloud.existing_amd = False
        cloud.responses["work_access"] = 404, {"code": "NotAuthorizedOrNotFound"}, {}
        with patch.object(hunt, "OciClient", return_value=cloud):
            self.assertEqual(vps.main("check"), 2)
            self.assertFalse(cloud.updates or cloud.launch_bodies)
            self.assertEqual(db.read_bytes(), before)

    def test_check_reports_remaining_cooldown_without_requests_or_writes(self):
        db, _ = self.prepare_check()
        with closing(LocalJournal(db)) as journal:
            journal.set_cooldown(1400, 1)
        before = db.read_bytes()
        cloud = Cloud()
        with (patch.object(hunt.time, "time", return_value=1000.5),
              patch.object(hunt, "OciClient", return_value=cloud), redirect_stdout(io.StringIO()) as log):
            self.assertEqual(vps.main("check"), 2)
        self.assertIn("retry_after_s=400", log.getvalue().splitlines())
        self.assertFalse(cloud.inventory_reads or cloud.updates or cloud.launch_bodies)
        self.assertEqual(db.read_bytes(), before)

    def test_check_rejects_stale_inventory_even_with_a_success_notice(self):
        for listed, done in ((original(2, 12), False), (original(2, 12), True),
                             (original(state="REBOOTING"), False),
                             (dict(original(), availabilityDomain="other"), False),
                             (dict(original(), compartmentId="other"), False)):
            rows = [self.notice, self.amd, dict(self.a1, state="closed"),
                    record(6, hunt.resize.success_marker(self.host))] if done else None
            db, _ = self.prepare_check(rows)
            before = db.read_bytes()
            cloud = Cloud(listed)
            cloud.existing_amd = False
            with (self.subTest(done=done, listed=listed), patch.object(hunt, "OciClient", return_value=cloud),
                  patch.object(hunt.resize, "get_original", return_value=(original(), cloud.etag)) as get):
                self.assertEqual(vps.main("check"), 2)
                get.assert_called_once()
                self.assertEqual(hunt.LAST_STATUS, "dry_run_incomplete")
                self.assertEqual(cloud.resize_result, "resize_review")
                self.assertFalse(cloud.updates or cloud.launch_bodies)
                self.assertEqual(db.read_bytes(), before)

    def test_normal_dual_miss_does_not_probe_work_requests(self):
        cloud = Cloud()
        cloud.existing_amd = False
        cloud.responses["amd"] = cloud.update = 500, {"code": "OutOfHostCapacity"}, {}
        with (patch.object(cloud, "request", wraps=cloud.request) as requests,
              patch.object(cloud, "list_all", wraps=cloud.list_all) as lists):
            self.run_once([self.notice, self.amd, self.a1], cloud)
        self.assertEqual((cloud.amd_result, cloud.resize_result), ("no_capacity", "no_capacity"))
        self.assertEqual((len(cloud.launch_bodies), len(cloud.updates)), (1, 1))
        self.assertFalse(any("/workRequests" in c.args[2] for c in requests.call_args_list))
        self.assertFalse(any("/workRequests" in c.args[1] for c in lists.call_args_list))

    def test_new_record_numbers_after_manual_closure_are_accepted_and_checked(self):
        history = [self.notice, dict(self.amd, state="closed"), dict(self.a1, state="closed")]
        amd = dict(self.amd, number=7, title="AMD 创建记录")
        a1 = dict(self.a1, number=8, title="A1 原地扩容记录")
        cloud = Cloud()
        cloud.existing_amd = False
        cloud.responses["amd"] = cloud.update = 500, {"code": "OutOfHostCapacity"}, {}
        saved = self.run_once([*history, amd, a1], cloud)
        self.assertEqual((len(cloud.launch_bodies), len(cloud.updates)), (1, 1))
        self.assertEqual([saved[i] for i in (2, 4, 5)], history)
        self.assertIn(hunt.AMD_MISS, saved[7]["body"])
        self.assertIn(":idle:", saved[8]["body"])
        for issue in (amd, a1):
            with self.assertRaises(hunt.HuntError):
                vps.validate_snapshot([*history, dict(issue, body="lost marker")],
                                      self.host, takeover=True)


class MetadataTest(unittest.TestCase):
    def discover(self, ad, configured=""):
        base = make_cfg()
        data = dict(original(), tenantId=base.tenancy_ocid, canonicalRegionName=hunt.REGION,
                    availabilityDomain=ad, metadata={"ssh_authorized_keys": base.ssh_public_key})
        with (patch.dict(os.environ, {"OCI_AVAILABILITY_DOMAIN": configured}, clear=True),
              patch.object(vps, "read_json", return_value=data), patch.object(vps.subprocess, "run") as key):
            key.return_value.stdout = b"test public data"
            _, cfg = vps.identity(None, base.user_ocid)
        cloud = Cloud()
        with patch.object(cloud, "list_all", wraps=cloud.list_all) as calls:
            domain, _ = hunt.discover_network(cloud, cfg)
        paths = [call.args[1] for call in calls.call_args_list]
        return domain, paths

    def test_imds_domain_avoids_only_the_ad_call_and_respects_explicit_settings(self):
        local = "T7ab:AP-SINGAPORE-1-AD-1"
        explicit = "B4cd:AP-SINGAPORE-1-AD-1"
        for configured in ("", explicit):
            domain, paths = self.discover(local, configured)
            self.assertEqual(domain, configured or local)
            self.assertEqual(paths, ["/20160918/subnets"])

    def test_unrecognized_domain_falls_back_to_live_discovery(self):
        for ad in (None, {}, "missing", "x:AP-SINGAPORE-1-AD-2", "x:AP-SINGAPORE-2-AD-1",
                   "x:AP-SINGAPORE-1-AD-1\n", ":AP-SINGAPORE-1-AD-1"):
            domain, paths = self.discover(ad)
            self.assertEqual(domain, "AbCd:AP-SINGAPORE-1-AD-1")
            self.assertEqual(paths, ["/20160918/availabilityDomains", "/20160918/subnets"])
