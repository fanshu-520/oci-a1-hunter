"""Offline checks for AMD hunting while A1 checks are paused."""

import os
import unittest
from unittest.mock import Mock, patch

import hunt
from tests.fakes import FakeClient, make_cfg, saved_issue


def small_a1(state="RUNNING", instance_id="a1"):
    return dict(id=instance_id, displayName=hunt.DISPLAY_NAME, shape=hunt.SHAPE,
                lifecycleState=state, shapeConfig={"ocpus": 1, "memoryInGBs": 6})


class AmdOnlyTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"A1_RESIZE_MODE": "off"}, clear=True))
        self.enterContext(patch.multiple(hunt, HUNT_A1=False, HUNT_AMD=True,
                                         DRY_RUN=False, CAPACITY_PRECHECK=True))
        self.notify = self.enterContext(patch.object(hunt, "notify_ready", return_value=True))
        self.disable = self.enterContext(patch.object(hunt, "disable_workflow", return_value=True))
        self.enterContext(patch.object(hunt, "github_api", side_effect=AssertionError("GitHub I/O")))
        self.enterContext(patch.object(hunt, "require_live_writer"))
        self.summary = self.enterContext(patch.object(hunt, "write_summary"))

    def check_round(self, client):
        cfg = make_cfg()
        client.list_all = Mock(wraps=client.list_all)
        client.request = Mock(wraps=client.request)
        self.assertEqual(hunt.run(client, cfg), 0)
        for call in client.list_all.call_args_list:
            _, path, query = call.args
            if path.endswith("/instances"):
                self.assertEqual(query["compartmentId"], cfg.compartment_ocid)
            if path.endswith("/images"):
                self.assertEqual(query["shape"], hunt.AMD_SHAPE)
        for call in client.request.call_args_list:
            method, _, path = call.args
            self.assertEqual(method, "POST")
            body = call.kwargs["body"]
            if path.endswith("/computeCapacityReports"):
                self.assertEqual([r["instanceShape"] for r in body["shapeAvailabilities"]],
                                 [hunt.AMD_SHAPE])
            else:
                self.assertTrue(path.endswith("/instances"))
                self.assertEqual(body["shape"], hunt.AMD_SHAPE)
        for call in self.notify.call_args_list:
            self.assertEqual(call.args[0], hunt.AMD_SHAPE)

    def test_missing_a1_never_triggers_a1_requests(self):
        client = FakeClient(capacity="AVAILABLE")
        self.check_round(client)
        self.assertEqual([b["shape"] for b in client.launch_bodies], [hunt.AMD_SHAPE])
        self.assertEqual(hunt.LAST_STATUS, "pending")
        self.notify.assert_not_called()
        self.disable.assert_not_called()

    def test_dry_run_and_no_capacity(self):
        for dry, capacity, expected in ((True, "AVAILABLE", "dry_run_ok"),
                                        (False, "OUT_OF_HOST_CAPACITY", "no_capacity")):
            with self.subTest(dry=dry), patch.object(hunt, "DRY_RUN", dry):
                client = FakeClient(capacity="AVAILABLE", amd_capacity=capacity)
                client.responses["amd"] = 500, {"code": "OutOfHostCapacity"}, {}
                self.check_round(client)
                self.assertEqual(hunt.LAST_STATUS, expected)
                client.request.assert_called_once()
                path = "/computeCapacityReports" if dry else "/instances"
                self.assertTrue(client.request.call_args.args[2].endswith(path))
                self.assertEqual(len(client.launch_bodies), 0 if dry else 1)
                self.notify.assert_not_called()
                self.disable.assert_not_called()

    def test_running_small_a1_in_shared_inventory_allows_completion(self):
        client = FakeClient(existing_amd=True)
        client.extra = [small_a1()]
        self.check_round(client)
        self.notify.assert_called_once()
        self.assertTrue(self.notify.call_args.args[3])
        self.disable.assert_called_once()
        self.assertEqual(client.launch_bodies, [])

    def test_amd_ready_alone_does_not_confirm_both(self):
        for records in ([], [small_a1("STOPPED")], [small_a1(instance_id="amd")],
                        [small_a1(), small_a1(instance_id="another")],
                        [dict(small_a1(), shapeConfig={"ocpus": 4, "memoryInGBs": 24})]):
            with self.subTest(records=records):
                client = FakeClient(existing_amd=True)
                client.extra = records
                self.check_round(client)
                self.assertEqual(client.launch_bodies, [])
                self.assertFalse(any(call.args[3] for call in self.notify.call_args_list))
                self.assertNotIn("目标均为 RUNNING", str(self.summary.call_args))
                self.assertEqual(hunt.LAST_STATUS, "amd_ready")
                self.disable.assert_not_called()

    @patch.object(hunt, "read_holds", return_value={hunt.SHAPE: hunt.LaunchRecord(17)})
    def test_unseen_a1_hold_reserves_one_boot_volume(self, _holds):
        for reserved, expected_launches in ((100, 1), (101, 0)):
            with self.subTest(reserved=reserved):
                os.environ["HUNT_RESERVED_STORAGE_GBS"] = str(reserved)
                client = FakeClient(capacity="AVAILABLE")
                self.check_round(client)
                self.assertEqual(len(client.launch_bodies), expected_launches)
                self.notify.assert_not_called()
                self.disable.assert_not_called()


class ActionsAmdTest(unittest.TestCase):
    """Model a shared GitHub issue store and a new OCI client on each runner."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, dict(
            A1_RESIZE_MODE="off", GITHUB_ACTIONS="true", GITHUB_REPOSITORY="owner/hunter",
            GITHUB_REF="refs/heads/main", GITHUB_SHA="current"), clear=True))
        self.enterContext(patch.multiple(hunt, HUNT_A1=False, HUNT_AMD=True,
                                         DRY_RUN=False, CAPACITY_PRECHECK=True))
        self.notify = self.enterContext(patch.object(hunt, "notify_ready", return_value=True))
        self.disable = self.enterContext(patch.object(hunt, "disable_workflow", return_value=True))
        self.api = self.enterContext(patch.object(hunt, "github_api", side_effect=self.github))
        self.issues = {}
        self.writer = saved_issue
        self.workflow = "active"

    def github(self, method, path, payload=None):
        if method == "GET":
            if path.endswith("/git/ref/heads/main"):
                return 200, {"object": {"sha": "current"}}
            if path.endswith("/actions/workflows/hunt.yml"):
                return 200, {"state": self.workflow}
            if "/issues?" in path:
                return 200, [i for i in self.issues.values()
                             if "state=all" in path or i["state"] == "open"]
            return 200, self.issues[int(path.split("/")[-1])]
        if payload == {"state": "closed"}:
            self.issues[12].update(payload)
            return 200, self.issues[12]
        status, issue = self.writer(method, path, payload)
        if issue:
            self.issues[issue["number"]] = issue
        return status, issue

    def check(self, client, status):
        hunt.run(client, make_cfg())
        self.assertEqual(hunt.LAST_STATUS, status)

    def test_stale_branch_or_disabled_workflow_never_launches_or_disables(self):
        for ref, sha, state in (("other", "current", "active"), ("main", "old", "active"),
                                ("main", "current", "disabled_manually")):
            with self.subTest(ref=ref, sha=sha, state=state):
                os.environ.update(GITHUB_REF="refs/heads/" + ref, GITHUB_SHA=sha)
                self.workflow = state
                client = FakeClient(capacity="AVAILABLE")
                self.check(client, "retired")
                self.assertEqual(client.launch_bodies, [])
                self.check(FakeClient(existing=True, existing_amd=True), "retired")
                self.disable.assert_not_called()
                self.notify.assert_not_called()
                self.assertFalse(self.issues)

    def test_local_live_launch_cannot_bypass_github_records(self):
        del os.environ["GITHUB_ACTIONS"]
        client = FakeClient(capacity="AVAILABLE")
        self.check(client, "retry")
        self.assertFalse(client.launch_bodies)
        self.api.assert_not_called()

    def test_no_shutdown_if_closing_record_is_unconfirmed(self):
        self.check(FakeClient(capacity="AVAILABLE"), "pending")
        self.issues[2] = dict(number=2, state="closed", user={"login": "github-actions[bot]"},
                              body=hunt.ready_marker("a1"))
        self.api.side_effect = lambda method, path, payload=None: (
            (200, {"state": "open"}) if method == "PATCH" else self.github(method, path, payload))
        self.check(FakeClient(existing=True, existing_amd=True), "retry")
        self.disable.assert_not_called()

    def test_dry_run_does_not_write_issues_even_if_no_capacity(self):
        with patch.object(hunt, "DRY_RUN", True):
            self.check(FakeClient(), "dry_run_ok")
            self.check(FakeClient(capacity="AVAILABLE"), "dry_run_ok")
        self.assertTrue(all(c.args[0] == "GET" for c in self.api.call_args_list))

    def test_amd_quota_rejection_pauses_writes_across_runners_until_closed(self):
        client = FakeClient()
        client.responses["amd"] = 400, {"code": "LimitExceeded"}, {}
        self.check(client, "quota_paused")
        self.assertIn(hunt.AMD_QUOTA, self.issues[12]["body"])
        fresh = FakeClient()
        self.check(fresh, "quota_paused")
        self.assertFalse(fresh.launch_bodies)
        self.issues[12]["state"] = "closed"
        self.check(fresh, "pending")
        self.assertEqual(len(fresh.launch_bodies), 1)

    def test_amd_conflict_keeps_hold_even_after_restart(self):
        client = FakeClient()
        client.responses["amd"] = 409, {"code": "IncorrectState"}, {}
        self.check(client, "pending")
        fresh = FakeClient()
        self.check(fresh, "pending")
        self.assertFalse(fresh.launch_bodies)

    def test_stale_idle_amd_listing_never_overwrites_live_hold(self):
        client = FakeClient()
        client.responses["amd"] = 500, {"code": "OutOfHostCapacity"}, {}
        self.check(client, "no_capacity")
        old = self.issues[12].copy()
        client.responses["amd"] = TimeoutError()
        self.check(client, "pending")
        self.api.side_effect = lambda method, path, payload=None: (
            (200, [old]) if "/issues?" in path else self.github(method, path, payload))
        fresh = FakeClient()
        self.check(fresh, "retry")
        self.assertIn(hunt.hold_marker(hunt.AMD_SHAPE), self.issues[12]["body"])
        self.assertFalse(fresh.launch_bodies)

    def test_missing_or_closed_record_prevents_submission(self):
        for result in ((503, {}), (201, {}), (201, {"number": 12, "state": "closed"})):
            with self.subTest(result=result):
                self.writer = Mock(return_value=result)
                client = FakeClient(capacity="AVAILABLE")
                self.check(client, "retry")
                self.assertFalse(client.launch_bodies)
                self.assertNotIn(hunt.AMD_SHAPE, client.pending)

    def test_uncertain_request_never_resubmitted_after_restart(self):
        client = FakeClient(capacity="AVAILABLE")
        client.responses["amd"] = TimeoutError()
        original = client.request

        def request(method, host, path, **kwargs):
            if path.endswith("/instances"):
                self.assertIn(hunt.hold_marker(hunt.AMD_SHAPE), self.issues[12]["body"])
            return original(method, host, path, **kwargs)

        client.request = request
        self.check(client, "pending")
        self.assertEqual(len(client.launch_bodies), 1)
        fresh = FakeClient(capacity="AVAILABLE")
        self.check(fresh, "pending")
        self.assertEqual(fresh.launch_bodies, [])

    def test_explicit_rejection_reuses_same_issue_and_honors_backoff(self):
        for response, expected in (((500, {"message": "Out of host capacity"}, {}), "no_capacity"),
                                   ((403, {}, {}), "retry"),
                                   ((429, {}, {"Retry-After": "300"}), "rate_limited")):
            client = FakeClient(capacity="AVAILABLE")
            client.responses["amd"] = response
            self.check(client, expected)
            self.assertEqual(len(client.launch_bodies), 1)
            self.assertIn(hunt.idle_marker(hunt.AMD_SHAPE), self.issues[12]["body"])
            self.assertEqual(self.issues[12]["state"], "open")
            self.assertFalse(client.pending)
        self.assertEqual(client.retry_after, 300)
        self.assertEqual(sum(c.args[0] == "POST" for c in self.api.call_args_list), 1)
        for call in self.api.call_args_list:
            if call.args[0] == "PATCH":
                self.assertEqual(call.args[1], "/repos/owner/hunter/issues/12")
                self.assertEqual(set(call.args[2]), {"body"})

    def test_closed_patch_response_blocks_launch_even_after_open_record_check(self):
        def closed_on_save(method, path, payload):
            status, issue = saved_issue(method, path, payload)
            return status, dict(issue, state="closed")

        self.issues[12] = dict(number=12, state="open", user={"login": "github-actions[bot]"},
                               body=hunt.idle_marker(hunt.AMD_SHAPE))
        self.writer = Mock(side_effect=closed_on_save)
        client = FakeClient()
        self.check(client, "retry")
        self.writer.assert_called_once()
        self.assertEqual(self.writer.call_args.args[0], "PATCH")
        self.assertFalse(client.launch_bodies)
        self.assertFalse(client.pending)

    def test_mismatched_instance_after_restart_blocks_completion(self):
        client = FakeClient(capacity="AVAILABLE")
        client.responses["amd"] = 201, {"id": "ocid1.instance.original"}, {}
        self.check(client, "pending")
        self.assertNotIn("ocid1.instance.original", self.issues[12]["body"])
        self.assertNotIn(client.launch_tokens[0], self.issues[12]["body"])
        self.check(FakeClient(existing=True, existing_amd=True), "retry")
        self.disable.assert_not_called()
        self.notify.assert_not_called()
        self.assertEqual(self.issues[12]["state"], "open")

    def test_duplicate_pending_records_block_writes(self):
        for n in (10, 11):
            self.issues[n] = dict(number=n, state="open", user={"login": "github-actions[bot]"},
                                  body=hunt.hold_marker(hunt.AMD_SHAPE))
        self.check(FakeClient(existing=True, existing_amd=True), "retry")
        self.disable.assert_not_called()
        self.notify.assert_not_called()

    def test_only_matching_a1_notice_allows_shutdown_and_stays_closed(self):
        self.check(FakeClient(capacity="AVAILABLE"), "pending")
        prior = self.issues[2] = dict(number=2, state="closed", user={"login": "github-actions[bot]"},
                                     body=hunt.ready_marker("other"))
        client = FakeClient(existing_amd=True)
        client.extra = [small_a1()]
        self.check(client, "amd_ready")
        self.assertFalse(self.notify.call_args.args[3])
        self.disable.assert_not_called()
        self.assertEqual(self.issues[12]["state"], "closed")
        prior["body"] = hunt.ready_marker("a1")
        self.check(client, "already_exists")
        self.assertTrue(self.notify.call_args.args[3])
        self.assertTrue(all(c.args[0] == hunt.AMD_SHAPE for c in self.notify.call_args_list))
        self.assertEqual(prior["state"], "closed")
        self.disable.assert_called_once()
