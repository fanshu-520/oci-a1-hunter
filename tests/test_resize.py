"""AMD-first scheduling with in-memory OCI and GitHub endpoints."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import hunt
from hunter import resize
from tests.fakes import FakeClient, make_cfg


def original(cores=1, memory=6, state="RUNNING"):
    return dict(id="ocid1.instance.original", shape=hunt.SHAPE, displayName=hunt.DISPLAY_NAME,
                shapeConfig={"ocpus": cores, "memoryInGBs": memory}, lifecycleState=state,
                availabilityDomain="original-ad", compartmentId=make_cfg().compartment_ocid)


class Cloud(FakeClient):
    def __init__(self, instance=None):
        super().__init__(capacity="AVAILABLE", existing_amd=True)
        self.extra = [instance or original()]
        self.update = (200, {}, {})
        self.etag = '"version-1"'
        self.updates = []
        self.reads = 0
        self.reports = []
        self.work = []
        self.errors = []

    def list_all(self, host, path, query=None):
        if path.endswith("/workRequests"):
            return self.work
        if path.endswith("/errors"):
            return self.errors
        return super().list_all(host, path, query)

    def request(self, method, host, path, **kwargs):
        if method == "GET" and path == "/20160918/workRequests":
            return self.responses.get("work_access", (200, self.work, {}))
        if method == "GET" and path.startswith("/20160918/workRequests/"):
            if "work_detail" in self.responses:
                return self.responses["work_detail"]
            matches = [w for w in self.work if w.get("id") == path.rsplit("/", 1)[1]]
            if len(matches) != 1:
                return 200, {}, {}
            detail = dict(operationType="UPDATE_INSTANCE", compartmentId=make_cfg().compartment_ocid,
                          resources=[dict(entityType="instance", identifier=original()["id"], actionType="UPDATED")])
            return 200, detail | matches[0], {}
        if path.endswith("/computeCapacityReports"):
            self.reports.append(kwargs["body"])
        if path == resize.instance_path(original()["id"]):
            if method == "GET":
                self.reads += 1
                return 200, self.extra[0], {"ETag": self.etag}
            if method == "PUT":
                self.updates.append(kwargs)
                if isinstance(self.update, Exception):
                    raise self.update
                return self.update
        return super().request(method, host, path, **kwargs)


class ResizeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "GITHUB_SHA": "head", "GITHUB_REF": "refs/heads/main",
            "GITHUB_REPOSITORY": "owner/hunter", "GITHUB_RUN_ID": "123", "A1_RESIZE_MODE": "apply",
        }, clear=True))
        self.enterContext(patch.multiple(hunt, HUNT_A1=False, HUNT_AMD=True, DRY_RUN=False,
                                         CAPACITY_PRECHECK=True))
        self.enterContext(patch.object(hunt.time, "sleep"))
        self.client = Cloud()
        self.issues = {2: self.issue(2, hunt.ready_marker(original()["id"]), "closed")}
        self.ref = "head"
        self.fail_payload = ""
        self.disabled = False
        self.api = self.enterContext(patch.object(hunt, "github_api", side_effect=self.github))

    @staticmethod
    def issue(number, body, state="open"):
        return dict(user={"login": "github-actions[bot]"}, number=number, body=body, state=state)

    def github(self, method, path, payload=None):
        if method == "GET":
            if path.endswith("/git/ref/heads/main"):
                return 200, {"object": {"sha": self.ref}}
            if path.endswith("/hunt.yml"):
                return 200, {"state": "active"}
            if "/issues?" in path:
                return 200, [v for v in self.issues.values() if "state=all" in path or v["state"] == "open"]
            return 200, self.issues[int(path.split("/")[-1])]
        if method == "PUT":
            self.assertTrue(path.endswith("/hunt.yml/disable"))
            if self.fail_payload == "disable":
                return 503, {}
            self.disabled = True
            return 204, {}
        if self.fail_payload and self.fail_payload in str(payload):
            return 503, {}
        if method == "POST":
            n = max(self.issues, default=2) + 1
            self.issues[n] = dict(self.issue(n, payload["body"]), **payload)
            return 201, self.issues[n]
        self.assertEqual(method, "PATCH")
        n = int(path.split("/")[-1])
        self.assertNotEqual(n, 2, "Never change the original A1 notice")
        self.issues[n].update(payload)
        return 200, self.issues[n]

    def check(self, expected, client=None):
        code = hunt.run(client or self.client, make_cfg())
        self.assertEqual(hunt.LAST_STATUS, expected)
        self.assertEqual(code, 2 if expected == "dry_run_incomplete" else 0)
        if expected != "resized":
            self.assertFalse(self.disabled)

    def test_missing_amd_uses_only_amd_and_pending_amd_never_touches_a1(self):
        self.client.existing_amd = False
        self.check("pending")
        self.check("pending")
        self.assertEqual([b["shape"] for b in self.client.launch_bodies], [hunt.AMD_SHAPE])
        self.assertFalse(self.client.reports)
        self.assertEqual(self.client.reads, 0)
        self.assertFalse(self.client.updates)
        self.client.existing_amd = True
        self.check("pending")
        self.assertEqual(self.issues[3]["state"], "closed")
        self.assertEqual(len(self.client.updates), 1)

    def test_paused_or_duplicate_amd_blocks_a1(self):
        amd = dict(id="other", displayName=hunt.AMD_DISPLAY_NAME, shape=hunt.AMD_SHAPE)
        self.client.extra.append(dict(amd, lifecycleState="RUNNING"))
        self.check("retry")
        self.client.existing_amd = False
        self.client.extra[1]["lifecycleState"] = "STOPPED"
        self.check("retry")
        self.assertEqual(self.client.reads, 0)

    def test_conflicting_modes_fail_before_io(self):
        with patch.object(hunt, "HUNT_A1", True), self.assertRaises(hunt.HuntError):
            hunt.run(self.client, make_cfg())
        self.api.assert_not_called()
        self.assertEqual(self.client.inventory_reads, 0)

    def test_invalid_mode_only_blocks_resize(self):
        os.environ["A1_RESIZE_MODE"] = "yes"
        self.client.existing_amd = False
        self.check("pending")
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.client.existing_amd = True
        self.check("resize_review")
        self.assertEqual(self.client.reads, 0)

    def test_plan_and_dry_run_never_submit_or_close(self):
        with patch.object(hunt, "DRY_RUN", True):
            self.check("dry_run_ok")
        self.assertTrue(all(c.args[0] == "GET" for c in self.api.call_args_list))
        del os.environ["A1_RESIZE_MODE"]
        self.check("resize_plan")
        self.assertEqual(len(self.client.reports), 2)
        for report in self.client.reports:
            self.assertEqual(report["availabilityDomain"], "original-ad")
            self.assertEqual(report["shapeAvailabilities"], [
                {"instanceShape": hunt.SHAPE, "instanceShapeConfig": {"ocpus": 2, "memoryInGBs": 12}}
            ])
        self.assertFalse(self.client.updates)
        self.assertEqual(len(self.issues), 2)  # original A1 and normal AMD notices

    def test_apply_dry_run_at_target_does_not_notify_or_disable(self):
        self.client.extra = [original(2, 12)]
        with patch.object(hunt, "DRY_RUN", True):
            self.check("dry_run_ok")
        self.assertTrue(all(call.args[0] == "GET" for call in self.api.call_args_list))
        self.assertFalse(self.client.updates)
        self.assertFalse(self.disabled)

    def test_apply_direct_conditional_update_ignores_capacity_report(self):
        self.client.capacity = "OUT_OF_HOST_CAPACITY"
        self.check("pending")
        self.assertFalse(self.client.launch_bodies)
        self.assertFalse(self.client.reports)
        expected = {"ocpus": 2, "memoryInGBs": 12}
        update, = self.client.updates
        self.assertEqual(update["body"], {"shape": hunt.SHAPE, "shapeConfig": expected})
        self.assertEqual(update["extra_headers"]["if-match"], self.client.etag)
        self.assertNotIn(update["extra_headers"]["opc-retry-token"], str(self.issues))
        self.assertNotIn(original()["id"], str(self.issues))
        self.assertEqual(hunt.A1_TIERS, [(2, 12), (1, 6)])
        self.assertIn("AMD", self.issues[3]["title"])
        self.assertNotIn("已停用", self.issues[3]["body"])
        self.assertIn(":pending:", self.issues[4]["body"])

    def test_identity_tier_state_and_etag_checks(self):
        for records in ([], [original(), original()], [original(2, 6)], [original(1, 12)],
                        [original(4, 24)], [original(state="STOPPED")],
                        [dict(original(), id="amd")], [dict(original(), id="replaced")],
                        [dict(original(), availabilityDomain="")]):
            with self.subTest(records=records):
                self.client.extra = records
                self.check("resize_review")
                self.assertFalse(self.client.updates)
        self.client.extra = [original()]
        self.client.etag = ""
        self.check("resize_review")
        self.assertFalse(self.client.updates)

    def test_unresolved_launch_or_failed_notification_prevents_update(self):
        self.issues[3] = self.issue(3, hunt.hold_marker(hunt.SHAPE))
        self.check("resize_review")
        self.issues[3]["state"] = "closed"
        self.issues.pop(4)
        self.fail_payload = "AMD 已就绪"
        self.check("retry")
        self.assertFalse(self.client.updates)
        self.assertEqual(self.client.reads, 0)

    def test_failed_journal_stale_sha_and_root_query_failure_prevent_put(self):
        self.fail_payload = resize.MARKER
        self.check("retry")
        self.fail_payload = ""
        self.client.faults["root"] = True
        self.check("retry")
        self.client.faults.clear()
        self.ref = "other"
        self.check("retired")
        self.assertFalse(self.client.updates)

    def test_plan_unavailable_malformed_or_forbidden_report_never_updates(self):
        os.environ["A1_RESIZE_MODE"] = "plan"
        self.client.capacity = "OUT_OF_HOST_CAPACITY"
        self.check("resize_plan")
        for result in ((403, {}, {}), (200, {}, {}), (500, {}, {})):
            self.client.responses["precheck"] = result
            self.check("retry")
        with patch.object(hunt, "CAPACITY_PRECHECK", False):
            self.check("resize_review")
        self.assertFalse(self.client.updates)
        self.assertEqual(len(self.issues), 2)

    def test_pending_survives_runner_restart_and_reboot(self):
        self.client.update = TimeoutError("lost")
        self.check("pending")
        self.check("pending")
        self.assertEqual(len(self.client.updates), 1)
        fresh = Cloud()
        self.check("pending", fresh)
        fresh.extra = [original(2, 12, "STARTING")]
        self.check("pending", fresh)
        fresh.extra = [original(2, 12)]
        self.check("resize_review", fresh)
        self.assertIn(":unconfirmed", self.issues[4]["body"])
        self.assertEqual(self.issues[4]["state"], "open")
        self.assertNotIn(5, self.issues)
        self.assertFalse(fresh.updates)

    def test_confirmed_response_without_work_id_can_finish_after_reboot(self):
        self.client.update = (202, {}, {})
        self.check("pending")
        fresh = Cloud(original(2, 12))
        self.check("resized", fresh)
        self.assertFalse(fresh.updates)
        self.assertTrue(self.disabled)
        self.assertEqual(self.issues[4]["state"], "closed")
        self.assertIn("2 OCPU / 12 GB", self.issues[5]["title"])
        self.assertIn("2 OCPU / 12 GB", self.issues[5]["body"])
        self.assertIn("resized-2x12:", self.issues[5]["body"])

    def test_old_success_marker_is_not_target_confirmation(self):
        key = resize.digest(original()["id"])
        self.issues[3] = self.issue(3, f"<!-- oci-a1-hunter:resized-4x24:{key} -->", "closed")
        self.client.extra = [original(4, 24)]
        self.check("resize_review")
        self.assertFalse(self.client.updates or self.client.launch_bodies)
        self.assertFalse(any("resized-2x12:" in issue["body"] for issue in self.issues.values()))
        self.client.extra = [original(2, 12)]
        self.check("resized")
        self.assertTrue(any("resized-2x12:" in issue["body"] for issue in self.issues.values()))
        self.assertFalse(self.client.updates or self.client.launch_bodies)

    def test_uncertain_5xx_cannot_finalise_from_target_size_alone(self):
        self.client.update = (503, {"message": "not out of host capacity"}, {})
        self.check("pending")
        self.assertIn(":unconfirmed", self.issues[4]["body"])
        fresh = Cloud(original(2, 12))
        self.check("resize_review", fresh)
        self.assertFalse(fresh.updates)
        self.assertNotIn(5, self.issues)

    def test_uncertain_5xx_keeps_returned_work_id_until_verified(self):
        self.client.update = (500, {"code": "OutOfHostCapacity"}, {"opc-work-request-id": "work"})
        self.check("pending")
        fresh = Cloud(original(2, 12))
        fresh.work = [{"id": "work", "status": "IN_PROGRESS"}]
        self.check("pending", fresh)
        fresh.work[0]["status"] = "SUCCEEDED"
        self.check("resized", fresh)
        self.assertFalse(fresh.updates)

    def test_429_with_work_id_still_waits_and_requires_verification(self):
        self.client.update = (429, {}, {"opc-work-request-id": "work", "Retry-After": "390"})
        self.check("rate_limited")
        self.assertEqual(self.client.retry_after, 390)
        self.assertIn(resize.digest("work"), self.issues[4]["body"])
        fresh = Cloud()
        self.check("pending", fresh)
        self.assertFalse(fresh.updates)

    def test_uncertain_never_repeats_or_creates_even_if_amd_disappears(self):
        self.client.update = (500, {"message": "private details"}, {})
        self.check("pending")
        fresh = Cloud()
        fresh.existing_amd = False
        self.check("resize_review", fresh)
        self.assertFalse(fresh.launch_bodies)
        with patch.dict(os.environ, {"A1_RESIZE_MODE": "off"}):
            self.check("resize_review")
        with patch.object(resize.time, "time", return_value=10**10):
            self.check("resize_review", Cloud())
        self.assertNotIn("private details", str(self.issues))

    def test_conflict_without_capacity_error_stays_pending(self):
        self.client.update = (409, {"code": "IncorrectState"}, {})
        self.check("pending")
        self.check("pending")
        self.assertEqual(len(self.client.updates), 1)
        self.assertIn(":pending:", self.issues[4]["body"])

    def test_quota_error_takes_precedence_over_capacity_text_and_survives_restart(self):
        self.client.update = (409, {"code": "QuotaExceeded", "message": "Out of capacity"}, {})
        self.check("resize_review")
        self.assertIn(":quota:", self.issues[4]["body"])
        fresh = Cloud()
        self.check("resize_review", fresh)
        self.assertFalse(fresh.updates)

    def test_confirmed_capacity_failures_retry_each_tick_with_fresh_tokens(self):
        self.client.update = (500, {"message": "Out of host capacity"}, {})
        for attempt in (1, 2):
            self.check("no_capacity")
            self.assertEqual(self.client.reads, attempt * 2)  # initial GET and rejection readback
            self.assertEqual(len(self.client.updates), attempt)
            self.assertIn(":idle:", self.issues[4]["body"])
        self.client.update = (202, {}, {})
        self.check("pending")
        self.assertEqual(self.client.reads, 5)
        self.check("pending")
        self.assertEqual(len(self.client.updates), 3)
        tokens = {request["extra_headers"]["opc-retry-token"] for request in self.client.updates}
        self.assertEqual(len(tokens), 3)
        self.assertTrue(all(token and token not in str(self.issues) for token in tokens))
        self.assertFalse(self.client.reports)
        self.assertIn(":pending:", self.issues[4]["body"])
        self.assertEqual(len(self.issues), 3)
        fresh = Cloud()
        self.check("pending", fresh)
        self.assertFalse(fresh.updates)

    def test_existing_idle_record_is_reusable_only_after_fresh_validation(self):
        key = resize.digest(original()["id"])
        self.issues[3] = self.issue(3, f"{resize.MARKER}{key}:idle:{int(resize.time.time())}:- -->")
        self.client.extra = [original(state="STOPPED")]
        self.check("resize_review")
        self.assertFalse(self.client.updates)
        fresh = Cloud()
        self.check("pending", fresh)
        self.assertEqual(fresh.reads, 1)
        self.assertEqual(len(fresh.updates), 1)
        self.assertIn(":pending:", self.issues[3]["body"])

    def test_failure_to_persist_release_keeps_update_blocked(self):
        self.client.update = (500, {"message": "Out of host capacity"}, {})
        self.fail_payload = ":idle:"
        self.check("retry")
        self.assertEqual(len(self.client.updates), 1)
        self.assertIn(":pending:", self.issues[4]["body"])
        self.fail_payload = ""
        fresh = Cloud()
        self.check("pending", fresh)
        self.assertFalse(fresh.updates)

    def test_async_capacity_failure_matches_work_request_without_exposing_id(self):
        work_id = "ocid1.workrequest.unpublished"
        self.client.update = (202, {}, {"Opc-Work-Request-Id": work_id})
        self.check("pending")
        self.assertNotIn(work_id, str(self.issues))
        fresh = Cloud()
        fresh.work = [{"id": "other", "status": "FAILED"}]
        fresh.errors = [{"message": "Out of host capacity"}]
        self.check("pending", fresh)
        fresh.work = [{"id": work_id, "status": "FAILED"}]
        self.check("resize_review", fresh)
        self.assertIn(":pending:", self.issues[4]["body"])
        fresh.errors[0]["code"] = "InternalError"
        self.check("no_capacity", fresh)
        self.assertIn(":idle:", self.issues[4]["body"])
        self.assertFalse(fresh.updates)

    def test_async_quota_overrides_capacity_and_pauses_new_runners(self):
        self.client.update = (202, {}, {"opc-work-request-id": "work"})
        self.check("pending")
        fresh = Cloud()
        fresh.work = [{"id": "work", "status": "FAILED"}]
        fresh.errors = [{"code": "OutOfHostCapacity"},
                        {"code": "QuotaExceeded", "message": "Out of capacity"}]
        self.check("resize_review", fresh)
        self.assertIn(":quota:", self.issues[4]["body"])
        self.assertFalse(fresh.updates)
        another = Cloud()
        self.check("resize_review", another)
        self.assertFalse(another.updates)

    def test_async_unknown_error_prevents_release(self):
        self.client.update = (202, {}, {"opc-work-request-id": "work"})
        self.check("pending")
        fresh = Cloud()
        fresh.work = [{"id": "work", "status": "FAILED"}]
        fresh.errors = [{"code": "OutOfHostCapacity"}, {"code": "Unknown"}]
        self.check("resize_review", fresh)
        self.assertIn(":pending:", self.issues[4]["body"])
        self.assertFalse(fresh.updates)

    def test_stale_idle_list_cannot_overwrite_newer_pending_record(self):
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {}
        self.check("no_capacity")
        old = self.issues[4].copy()
        self.client.update = TimeoutError()
        self.check("pending")

        def stale_list(method, path, payload=None):
            if method == "GET" and "/issues?" in path:
                return 200, [self.issues[2], self.issues[3], old]
            return self.github(method, path, payload)

        self.api.side_effect = stale_list
        self.check("resize_review")
        self.assertEqual(len(self.client.updates), 2)
        fresh = Cloud()
        self.check("resize_review", fresh)
        self.assertFalse(fresh.updates)
        self.assertIn(":pending:", self.issues[4]["body"])

    def test_lost_work_request_write_blocks_early_success_after_restart(self):
        work_id = "private-work-id"
        self.client.update = 202, {}, {"opc-work-request-id": work_id}
        self.fail_payload = resize.digest(work_id)
        self.check("retry")
        self.assertIn(":unconfirmed", self.issues[4]["body"])
        fresh = Cloud(original(2, 12))
        fresh.work = [{"id": work_id, "status": "IN_PROGRESS"}]
        self.check("resize_review", fresh)
        self.assertFalse(fresh.updates)
        self.assertEqual(self.issues[4]["state"], "open")
        self.assertNotIn(5, self.issues)

    def test_capacity_rejection_then_readback_failure_needs_another_verified_read(self):
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {}
        with patch.object(resize, "get_original", side_effect=[
                (original(), self.client.etag), hunt.HuntError("read failed")]):
            self.check("retry")
        self.assertIn(":rejected:", self.issues[4]["body"])
        fresh = Cloud()
        self.check("retry", fresh)
        self.assertFalse(fresh.updates)
        self.check("pending", fresh)
        self.assertEqual(len(fresh.updates), 1)

    def test_throttle_respects_retry_after_and_delays_readback(self):
        self.client.update = (429, {}, {"Retry-After": "300"})
        self.check("rate_limited")
        self.assertEqual(self.client.retry_after, 300)
        self.assertEqual(self.client.reads, 1)
        self.check("retry")
        self.assertEqual(self.client.reads, 2)
        self.assertEqual(len(self.client.updates), 1)
        self.assertIn(":idle:", self.issues[4]["body"])
        self.client.update = (202, {}, {})
        self.check("pending")
        self.assertEqual(len(self.client.updates), 2)
        self.assertEqual(self.client.reads, 3)

    def test_completion_retries_only_notification_or_shutdown(self):
        self.client.extra = [original(2, 12)]
        self.fail_payload = "resized-2x12"
        self.check("retry")
        self.fail_payload = "disable"
        self.check("retry")
        self.fail_payload = ""
        self.check("resized")
        self.assertTrue(self.disabled)
        self.assertFalse(self.client.updates)
        self.assertEqual(sum("resized-2x12" in i["body"] for i in self.issues.values()), 1)

    def test_running_target_does_not_override_an_unfinished_work_request(self):
        self.client.update = (202, {}, {"opc-work-request-id": "work"})
        self.check("pending")
        fresh = Cloud(original(2, 12))
        for state, expected in (("IN_PROGRESS", "pending"), ("FAILED", "resize_review"),
                                ("CANCELED", "resize_review"), ("SUCCEEDED", "resized")):
            fresh.work = [{"id": "work", "status": state}]
            self.check(expected, fresh)
        self.assertFalse(fresh.updates)

    def test_recheck_both_targets_before_update_and_completion(self):
        for instance, expected in ((original(), "resize_review"), (original(2, 12), "pending")):
            client = Cloud(instance)
            original_list = client.list_all

            def remove_amd(host, path, query=None):
                if path.endswith("/instances") and client.inventory_reads >= 1:
                    client.existing_amd = False
                return original_list(host, path, query)

            client.list_all = remove_amd
            self.check(expected, client)
            self.assertFalse(client.updates)

    def test_one_retry_policy_for_loop_and_workflow(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            os.environ["GITHUB_OUTPUT"] = str(output)
            for state in (*hunt.RETRY_STATES, "resize_plan", "resize_review", "resized", "hold_failed"):
                hunt.set_output("status", state)
                value = output.read_text().splitlines()[-1]
                self.assertEqual(value, "continue_hunt=" + str(state in hunt.RETRY_STATES).lower())
            with patch.object(hunt, "DRY_RUN", True):
                hunt.set_output("status", "retry")
            self.assertEqual(output.read_text().splitlines()[-1], "continue_hunt=false")

    def test_etag_conflict_is_never_blindly_retried(self):
        self.client.update = (412, {"code": "NoEtagMatch"}, {})
        self.check("retry")
        self.assertEqual(len(self.client.updates), 1)
        self.assertEqual(self.client.reads, 2)
        self.assertIn(":idle:", self.issues[4]["body"])
        self.client.etag = '"version-2"'
        self.client.update = (202, {}, {})
        self.check("pending")
        self.assertEqual(len(self.client.updates), 2)
        self.assertEqual(self.client.reads, 3)
        self.assertEqual(self.client.updates[1]["extra_headers"]["if-match"], self.client.etag)

    def test_wrong_shape_in_capacity_report_is_not_positive(self):
        os.environ["A1_RESIZE_MODE"] = "plan"
        self.client.responses["precheck"] = (200, {"shapeAvailabilities": [
            {"instanceShape": hunt.AMD_SHAPE, "availabilityStatus": "AVAILABLE"}]}, {})
        self.check("retry")
        self.assertFalse(self.client.updates)

    def test_untrusted_duplicate_and_damaged_resize_records(self):
        record = self.issue(7, resize.MARKER + "a" * 64 + ":pending:1:- -->")
        forged = dict(record, user={"login": "outsider"})
        self.assertIsNone(resize.read_record([forged, dict(record, pull_request={})]))
        with self.assertRaises(hunt.HuntError):
            resize.read_record([record, self.issue(8, record["body"])])
        with self.assertRaises(hunt.HuntError):
            resize.read_record([self.issue(7, resize.MARKER + "broken")])
        old = record["body"].replace("resize-2x12:", "resize-4x24:")
        with self.assertRaises(hunt.HuntError):
            resize.read_record([record, self.issue(8, old)])
        with self.assertRaises(hunt.HuntError):
            resize.read_record([self.issue(7, record["body"] + old)])

    def test_missing_original_notice_blocks_resize(self):
        self.issues[2]["body"] = hunt.ready_marker("changed-id")
        self.check("resize_review")
        self.assertEqual(self.client.reads, 0)
        self.assertFalse(self.client.updates)

    def test_amd_fails_to_close_launch_record(self):
        self.issues[3] = self.issue(3, hunt.hold_marker(hunt.AMD_SHAPE))
        self.fail_payload = "closed"
        self.check("retry")
        self.assertEqual(self.client.reads, 0)
        self.assertFalse(self.client.updates)

    def test_open_pending_record_does_not_expire_into_new_put(self):
        key = resize.digest(original()["id"])
        self.issues[3] = self.issue(3, f"{resize.MARKER}{key}:pending:1:- -->")
        self.check("resize_review")
        self.assertEqual(self.issues[3]["state"], "open")
        self.assertFalse(self.client.updates)
        self.assertFalse(self.client.reports)


class WorkByIdTest(unittest.TestCase):
    """Reopen the pending record for each check. Listing is unavailable on the VPS."""

    work_id = "private-work"
    path = "/20160918/workRequests/private-work"

    def setUp(self):
        self.session = ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.store = Mock(spec=resize.LocalJournal)
        self.store.lookup_work_id.side_effect = lambda _: self.work_id if self.store.save_work_id.called else None
        self.client = Cloud()
        self.client.update = 200, original(), {"opc-work-request-id": self.work_id}

    def record(self):
        return resize.read_record([i for i in self.session.issues.values() if i["state"] == "open"])

    def step(self, client):
        client.retry_after = 0
        journal = resize.Journal(self.session.github, "/repos/owner/hunter/issues", self.record(),
                                 durable_rejection=True, local_store=self.store)
        listing = client.list_all

        def without_listing(host, path, query=None):
            self.assertFalse(path.endswith("/workRequests"), "Do not fall back from an exact ID")
            return listing(host, path, query)

        with patch.object(client, "list_all", side_effect=without_listing):
            return resize.step(client, make_cfg(), original()["id"], "amd", journal=journal,
                               guard=lambda: None, dry_run=False, precheck=True, already_notified=False)[0]

    def test_reused_private_id_cannot_reuse_a_previous_failed_result(self):
        self.assertEqual(self.step(self.client), "pending")
        failed = Cloud()
        failed.work = [dict(id=self.work_id, status="FAILED")]
        failed.errors = [{"code": "OutOfHostCapacity"}]
        self.assertEqual(self.step(failed), "no_capacity")
        self.assertEqual(self.step(self.client), "pending")
        self.assertEqual(self.record().work, "unconfirmed")
        for _ in range(2):
            self.assertEqual(self.step(failed), "pending")
        self.assertFalse(failed.updates)
        self.assertEqual(len(self.client.updates), 2)
        self.store.save_work_id.assert_called_once_with(self.work_id)

    def test_verified_digest_precedes_private_save_and_exact_get_after_restart(self):
        def saved(work_id):
            self.assertEqual((self.record().state, self.record().work), ("pending", resize.digest(work_id)))

        self.store.save_work_id.side_effect = saved
        self.assertEqual(self.step(self.client), "pending")
        self.store.save_work_id.assert_called_once_with(self.work_id)
        self.assertNotIn(self.work_id, str(self.session.issues))
        for operation in ("UpdateInstance", "Update Instance", "UPDATE_INSTANCE"):
            fresh = Cloud(original(2, 12))
            fresh.work = [dict(id=self.work_id, status="IN_PROGRESS", operationType=operation)]
            with patch.object(fresh, "request", wraps=fresh.request) as request:
                self.assertEqual(self.step(fresh), "pending")
                request.assert_any_call("GET", hunt.IAAS_HOST, self.path)
            self.assertFalse(fresh.updates)
        fresh.work[0]["status"] = "SUCCEEDED"
        self.assertEqual(self.step(fresh), "resized")
        self.assertIsNone(self.record())
        self.assertFalse(fresh.updates)

    def test_wrong_owner_or_operation_cannot_release_or_complete(self):
        self.assertEqual(self.step(self.client), "pending")
        pending = self.record()
        ref = dict(entityType="instance", identifier=original()["id"], actionType="UPDATED")
        valid = dict(id=self.work_id, compartmentId=make_cfg().compartment_ocid,
                     resources=[ref], operationType="UPDATE_INSTANCE")
        for change in (dict(id="other"), dict(compartmentId="other"), dict(operationType=None),
                       dict(operationType="UPDATE_INSTANCE_POOL"), dict(operationType=["UpdateInstance"]),
                       dict(resources=[]), dict(resources=[ref, {}]), dict(resources=[ref, None]),
                       dict(resources=[dict(ref, identifier="other")]), dict(resources=[ref, ref]),
                       dict(resources=[dict(ref, entityType="volume")]),
                       dict(resources=[ref, dict(ref, entityType="volume")]),
                       dict(resources=[dict(ref, entityType=["instance"])]), dict(resources=[dict(ref, identifier=None)])):
            for state, instance in (("FAILED", original()), ("SUCCEEDED", original(2, 12))):
                with self.subTest(change=change, state=state):
                    fresh = Cloud(instance)
                    fresh.responses["work_detail"] = 200, valid | change | {"status": state}, {}
                    fresh.errors = [{"code": "OutOfHostCapacity"}]
                    self.assertEqual(self.step(fresh), "pending")
                    self.assertEqual(self.record(), pending)
                    self.assertFalse(fresh.updates)

    def test_terminal_work_requires_original_instance_updated(self):
        self.assertEqual(self.step(self.client), "pending")
        pending = self.record()
        ref = dict(entityType="Instance", identifier=original()["id"])
        actions = (None, "", "CREATED", "RELATED", "DELETED", "IN_PROGRESS", "UNKNOWN", ["UPDATED"], 1)
        for change in [{}] + [dict(actionType=a) for a in actions]:
            for state, instance in (("FAILED", original()), ("SUCCEEDED", original(2, 12))):
                with self.subTest(action=change, state=state):
                    fresh = Cloud(instance)
                    fresh.work = [dict(id=self.work_id, status=state, resources=[ref | change])]
                    fresh.errors = [{"code": "OutOfHostCapacity", "message": "Out of host capacity."}]
                    with patch.object(fresh, "list_all", side_effect=AssertionError("unverified resource")):
                        self.assertEqual(self.step(fresh), "pending")
                    self.assertEqual(self.record(), pending)
                    self.assertFalse(fresh.updates)
        fresh = Cloud(original(2, 12))
        related = dict(entityType="volume", identifier="other", actionType="RELATED")
        fresh.work = [dict(id=self.work_id, status="SUCCEEDED", operationType="UpdateInstance",
                           resources=[related, dict(ref, actionType="UPDATED")])]
        self.assertEqual(self.step(fresh), "resized")
        self.assertFalse(fresh.updates)

    def test_failed_work_only_releases_after_confirmed_capacity_errors(self):
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {"opc-work-request-id": self.work_id}
        self.assertEqual(self.step(self.client), "pending")
        fresh = Cloud()
        fresh.work = [dict(id=self.work_id, status="FAILED", operationType="UpdateInstance")]
        fresh.errors = [{"code": "OutOfHostCapacity"}, {"code": "Unknown"}]
        self.assertEqual(self.step(fresh), "resize_review")
        self.assertEqual(self.record().state, "pending")
        fresh.errors.pop()
        self.assertEqual(self.step(fresh), "no_capacity")
        self.assertEqual(self.record().state, "idle")
        self.assertFalse(fresh.updates)

    def test_async_error_message_alone_cannot_release_exact_work(self):
        self.assertEqual(self.step(self.client), "pending")
        pending = self.record()
        fresh = Cloud()
        fresh.work = [dict(id=self.work_id, status="FAILED")]
        message = {"message": "Out of host capacity for shape VM.Standard.A1.Flex."}
        codes = (None, "", " ", "Unknown", 500, ["InternalError"])
        for fields in [{}, dict(code="OutOfCapacity", message=[])] + [dict(code=c) for c in codes]:
            with self.subTest(fields=fields):
                fresh.errors = [{"code": "OutOfCapacity"}, message | fields]
                self.assertEqual(self.step(fresh), "resize_review")
                self.assertEqual(self.record(), pending)
        fresh.errors = [dict(message, code=c) for c in (
            "OutOfHostCapacity", "OutOfCapacity", "InternalError", "InternalServerError", "ServiceUnavailable")]
        self.assertEqual(self.step(fresh), "no_capacity")
        self.assertEqual(self.record().state, "idle")
        self.assertFalse(fresh.updates)

    def test_unreadable_or_throttled_exact_get_keeps_the_hold(self):
        self.assertEqual(self.step(self.client), "pending")
        pending = self.record()
        for code in (403, 404, 429, 503):
            fresh = Cloud()
            # Positive 503 pauses need the real transport, covered in WorkReadRecoveryTest.
            fresh.responses["work_detail"] = code, {}, {} if code == 503 else {"Retry-After": "720"}
            if code == 429:
                with self.assertRaisesRegex(hunt.HuntError, "429"):
                    self.step(fresh)
                self.assertEqual(fresh.retry_after, 720)
            else:
                self.assertEqual(self.step(fresh), "pending" if code == 503 else "resize_review")
            self.assertEqual(self.record(), pending)
            self.assertFalse(fresh.updates)

    def test_private_save_failure_does_not_lose_429_or_digest(self):
        self.client.update = 429, {}, {"opc-work-request-id": self.work_id, "Retry-After": "720"}
        self.store.save_work_id.side_effect = hunt.HuntError("unavailable")
        with self.assertRaisesRegex(hunt.HuntError, "429"):
            self.step(self.client)
        self.assertEqual(self.client.retry_after, 720)
        self.store.save_work_id.assert_called_once_with(self.work_id)
        self.assertEqual((self.record().state, self.record().work), ("pending", resize.digest(self.work_id)))
        self.store.lookup_work_id.side_effect = hunt.HuntError("unavailable")
        self.assertEqual(self.step(self.client), "resize_review")
        self.assertEqual(len(self.client.updates), 1)
