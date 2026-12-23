"""Offline integration tests for AMD-first checks and independent A1 progress."""

import os
import unittest
from unittest.mock import patch

import hunt
from tests import test_resize
from tests.fakes import make_cfg


def waiting_for_amd(instance=None):
    client = test_resize.Cloud(instance)
    client.existing_amd = False
    client.amd_capacity = "OUT_OF_HOST_CAPACITY"
    client.responses["amd"] = 500, {"message": "Out of host capacity"}, {}
    return client


class DualTest(unittest.TestCase):
    def setUp(self):
        # Share the simulated GitHub issue store across runner restarts without
        # inheriting (and running twice) all the original resize tests.
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.sleep = self.enterContext(patch.object(hunt.time, "sleep"))
        self.client = waiting_for_amd()

    def still_hunting(self, client):
        self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertIn(hunt.LAST_STATUS, hunt.RETRY_STATES)
        self.assertFalse(self.session.disabled)

    def test_no_amd_capacity_staggers_requests_then_updates_only_the_original(self):
        events = []
        request = self.client.request

        def traced(method, host, path, **kwargs):
            if path.endswith("/instances"):
                events.append((method, kwargs["body"]["shape"]))
            if "/instances/" in path:
                events.append(method)
            return request(method, host, path, **kwargs)

        self.sleep.side_effect = events.append
        with patch.object(self.client, "request", side_effect=traced):
            self.still_hunting(self.client)
        self.assertEqual(events, [("POST", hunt.AMD_SHAPE), 5, "GET", "PUT"])
        self.assertFalse(self.client.reports)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.assertEqual(len(self.client.updates), 1)
        self.assertEqual(self.client.updates[0]["body"]["shapeConfig"], {"ocpus": 2, "memoryInGBs": 12})

    def test_amd_capacity_rejection_releases_hold_before_resize(self):
        self.still_hunting(self.client)
        self.assertEqual([body["shape"] for body in self.client.launch_bodies], [hunt.AMD_SHAPE])
        self.assertNotIn(hunt.AMD_SHAPE, self.client.holds)
        self.assertEqual(len(self.client.updates), 1)

    def test_unknown_amd_result_still_blocks_resize_after_restart(self):
        self.client.responses["amd"] = TimeoutError("lost")
        self.still_hunting(self.client)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.assertFalse(self.client.updates)
        fresh = waiting_for_amd()
        self.still_hunting(fresh)
        self.assertFalse(fresh.launch_bodies)
        self.assertFalse(fresh.updates)
        self.assertFalse(fresh.reports)

    def test_amd_throttle_defers_both_tasks(self):
        self.client.responses["amd"] = 429, {}, {"Retry-After": "330"}
        self.still_hunting(self.client)
        self.assertEqual(self.client.retry_after, 330)
        self.assertEqual(self.client.reads, 0)
        self.assertFalse(self.client.reports)
        self.assertFalse(self.client.updates)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.sleep.assert_not_called()

    def test_503_retry_after_stops_before_next_target_or_readback(self):
        for limited in ("POST", "PUT"):
            client = waiting_for_amd()
            request = client.request
            sent = []

            def traced(method, host, path, **kwargs):
                sent.append(method)
                result = request(method, host, path, **kwargs)
                if method == limited:
                    client.retry_after = 450  # Set by the transport upon reading the headers.
                    return 503, {"code": "OutOfHostCapacity"}, {"Retry-After": "450"}
                return result

            with self.subTest(method=limited), patch.object(client, "request", side_effect=traced):
                self.still_hunting(client)
                self.assertEqual(client.retry_after, 450)
                self.assertEqual(sent[-1], limited)
                self.assertFalse(client.holds or client.pending)
                if limited == "PUT":
                    self.assertEqual(client.resize_record.state, "rejected")
                    fresh = waiting_for_amd()
                    self.still_hunting(fresh)
                    self.assertEqual(fresh.resize_record.state, "idle")
                    self.assertFalse(fresh.updates)
                else:
                    self.assertFalse(client.updates)

    def test_amd_retries_two_confirmed_failures_then_only_reconciles(self):
        self.client.update = 500, {"message": "Out of host capacity"}, {}
        for attempt in (1, 2):
            self.still_hunting(self.client)
            self.assertEqual(len(self.client.launch_bodies), attempt)
            self.assertEqual(len(self.client.updates), attempt)
            self.assertNotIn(hunt.AMD_SHAPE, self.client.holds)
        del self.client.responses["amd"]
        self.still_hunting(self.client)
        self.still_hunting(self.client)
        self.assertEqual([b["shape"] for b in self.client.launch_bodies], [hunt.AMD_SHAPE] * 3)
        self.assertEqual(len(self.client.updates), 2)
        self.assertIn(hunt.AMD_SHAPE, self.client.holds)
        self.assertFalse(self.client.reports)
        self.assertEqual(self.sleep.call_count, 2)

    def test_non_capacity_amd_rejection_does_not_authorize_resize(self):
        self.client.responses["amd"] = 403, {"code": "NotAuthorized"}, {}
        self.still_hunting(self.client)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.assertFalse(self.client.updates)
        self.assertFalse(self.client.reports)
        self.sleep.assert_not_called()

    def test_plan_checks_a1_capacity_but_still_submits_amd_directly(self):
        with patch.dict(os.environ, {"A1_RESIZE_MODE": "plan"}):
            self.still_hunting(self.client)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.assertEqual([r["shapeAvailabilities"][0]["instanceShape"] for r in self.client.reports],
                         [hunt.SHAPE])
        self.assertFalse(self.client.updates)

    def test_resize_finishes_first_and_amd_can_later_launch_and_finish(self):
        self.still_hunting(self.client)
        self.assertEqual(len(self.client.updates), 1)
        fresh = waiting_for_amd(test_resize.original(2, 12))
        self.still_hunting(fresh)

        def resize_notices():
            return [issue for issue in self.session.issues.values() if "resized-2x12" in issue["body"]]

        notice, = resize_notices()
        self.assertNotIn("AMD 已就绪", notice["body"])
        self.assertEqual(self.session.issues[2]["state"], "closed")
        self.still_hunting(fresh)
        del fresh.responses["amd"]
        self.still_hunting(fresh)
        self.assertEqual([body["shape"] for body in fresh.launch_bodies], [hunt.AMD_SHAPE] * 3)
        self.assertFalse(fresh.updates)
        ready = test_resize.Cloud(test_resize.original(2, 12))
        self.assertEqual(hunt.run(ready, make_cfg()), 0)
        self.assertTrue(self.session.disabled)
        self.assertEqual(len(resize_notices()), 1)
        self.assertFalse(ready.updates)
        self.assertFalse(ready.launch_bodies)

    def test_ambiguous_a1_never_replays_or_blocks_new_amd_capacity(self):
        self.client.update = TimeoutError("lost")
        self.still_hunting(self.client)
        self.assertEqual(len(self.client.updates), 1)
        fresh = waiting_for_amd()
        self.still_hunting(fresh)
        del fresh.responses["amd"]
        self.still_hunting(fresh)
        self.assertFalse(fresh.updates)
        self.assertEqual([body["shape"] for body in fresh.launch_bodies], [hunt.AMD_SHAPE] * 2)

    def test_missing_stopped_or_unreadable_a1_does_not_break_amd_retries(self):
        self.client.extra = []
        self.still_hunting(self.client)
        self.client.extra = [test_resize.original(state="STOPPED")]
        self.still_hunting(self.client)
        self.client.extra = [test_resize.original()]
        self.client.faults["root"] = True
        self.still_hunting(self.client)
        del self.client.responses["amd"]
        self.still_hunting(self.client)
        self.assertEqual([body["shape"] for body in self.client.launch_bodies], [hunt.AMD_SHAPE] * 4)
        self.assertFalse(self.client.updates)

    def test_dry_run_checks_both_without_oci_or_github_mutation(self):
        with patch.object(hunt, "DRY_RUN", True):
            self.assertEqual(hunt.run(self.client, make_cfg()), 0)
        self.assertEqual([body["shapeAvailabilities"][0]["instanceShape"] for body in self.client.reports],
                         [hunt.AMD_SHAPE, hunt.SHAPE])
        self.assertFalse(self.client.launch_bodies)
        self.assertFalse(self.client.updates)
        self.assertTrue(all(call.args[0] == "GET" for call in self.session.api.call_args_list))
        self.assertFalse(self.session.disabled)

    def test_unconfirmed_release_of_amd_record_blocks_update(self):
        self.session.fail_payload = hunt.idle_marker(hunt.AMD_SHAPE)
        self.still_hunting(self.client)
        self.assertIn(hunt.AMD_SHAPE, self.client.holds)
        self.assertFalse(self.client.updates)

    def test_amd_appearing_during_stagger_prevents_resize(self):
        def provisioning(_seconds):
            self.client.extra.append(dict(id="new", displayName=hunt.AMD_DISPLAY_NAME,
                                          shape=hunt.AMD_SHAPE, lifecycleState="PROVISIONING"))

        self.sleep.side_effect = provisioning
        self.still_hunting(self.client)
        self.sleep.assert_called_once_with(5)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.assertFalse(self.client.updates)

    def test_closed_amd_notice_still_blocks_replacement(self):
        self.session.issues[3] = self.session.issue(
            3, hunt.ready_marker("amd") + "\n" + hunt.AMD_READY, "closed")
        del self.client.responses["amd"]
        self.session.check("resize_review", self.client)
        self.assertFalse(self.client.launch_bodies)
        self.assertFalse(self.client.updates)

    def test_done_marker_stops_a1_checks_and_does_not_authorize_a_second_resize(self):
        from hunter import resize
        a1 = test_resize.original(2, 12)
        self.session.issues[3] = self.session.issue(3, resize.success_marker(a1["id"]), "closed")
        self.client.extra = [a1]
        self.still_hunting(self.client)
        self.assertEqual(self.client.reads, 0)
        self.assertFalse(self.client.reports)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.client.extra = [test_resize.original()]
        self.still_hunting(self.client)
        self.assertFalse(self.client.updates)
        self.assertFalse(self.client.reports)
        self.assertEqual(len(self.client.launch_bodies), 2)

    def test_invalid_resize_record_never_blocks_amd_creation_or_allows_shutdown(self):
        from hunter import resize
        self.session.issues[3] = self.session.issue(3, resize.MARKER + "damaged")
        self.still_hunting(self.client)
        self.assertFalse(self.client.updates)
        del self.client.responses["amd"]
        self.still_hunting(self.client)
        self.assertEqual(len(self.client.launch_bodies), 2)
        self.client.existing_amd = True
        self.session.check("resize_review", self.client)
        self.assertFalse(self.client.updates)

    def test_amd_unavailable_does_not_stop_if_a1_launch_notice_is_missing(self):
        self.session.issues[2]["body"] = hunt.ready_marker("unrelated")
        self.still_hunting(self.client)
        self.assertFalse(self.client.updates)
        self.assertFalse(self.client.reports)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.assertEqual(self.client.reads, 0)
        queries = [c for c in self.session.api.call_args_list if "/issues?" in c.args[1]]
        self.assertEqual(len(queries), 1)

    def test_dry_run_amd_precheck_throttle_stops_before_a1(self):
        self.client.responses["precheck"] = 429, {}, {"Retry-After": "330"}
        with patch.object(hunt, "DRY_RUN", True):
            self.session.check("dry_run_incomplete", self.client)
        self.assertEqual(self.client.retry_after, 330)
        self.assertEqual(len(self.client.reports), 1)
        self.assertEqual(self.client.reports[0]["shapeAvailabilities"], [{"instanceShape": hunt.AMD_SHAPE}])
        self.assertFalse(self.client.launch_bodies)
        self.assertFalse(self.client.updates)
        self.assertEqual(self.client.reads, 0)

    def test_legacy_open_amd_hold_prevents_direct_submission(self):
        self.session.issues[3] = self.session.issue(3, hunt.hold_marker(hunt.AMD_SHAPE))
        self.still_hunting(self.client)
        self.assertFalse(self.client.launch_bodies)
        self.assertFalse(self.client.reports)
        self.assertFalse(self.client.updates)
        self.assertEqual(self.session.issues[3]["state"], "open")
