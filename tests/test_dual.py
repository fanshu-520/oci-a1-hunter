"""Offline integration tests for AMD-first checks and independent A1 progress."""

import unittest
from unittest.mock import patch

import hunt
from tests import test_resize
from tests.fakes import make_cfg


def waiting_for_amd(instance=None):
    client = test_resize.Cloud(instance)
    client.existing_amd = False
    client.amd_capacity = "OUT_OF_HOST_CAPACITY"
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
            if path.endswith("/computeCapacityReports"):
                events.append(kwargs["body"]["shapeAvailabilities"][0]["instanceShape"])
            if "/instances/" in path:
                events.append(method)
            return request(method, host, path, **kwargs)

        self.sleep.side_effect = events.append
        with patch.object(self.client, "request", side_effect=traced):
            self.still_hunting(self.client)
        self.assertEqual(events[:2], [hunt.AMD_SHAPE, 5])
        self.assertLess(events.index(hunt.SHAPE), events.index("PUT"))
        self.assertFalse(self.client.launch_bodies)
        self.assertEqual(len(self.client.updates), 1)
        self.assertEqual(self.client.updates[0]["body"]["shapeConfig"], {"ocpus": 4, "memoryInGBs": 24})

    def test_amd_capacity_rejection_releases_hold_before_resize(self):
        self.client.amd_capacity = "AVAILABLE"
        self.client.responses["amd"] = 500, {"message": "Out of host capacity"}, {}
        self.still_hunting(self.client)
        self.assertEqual([body["shape"] for body in self.client.launch_bodies], [hunt.AMD_SHAPE])
        self.assertNotIn(hunt.AMD_SHAPE, self.client.holds)
        self.assertEqual(len(self.client.updates), 1)

    def test_unknown_amd_result_still_blocks_resize_after_restart(self):
        self.client.amd_capacity = "AVAILABLE"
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
        self.client.responses["precheck"] = 429, {}, {"Retry-After": "330"}
        self.still_hunting(self.client)
        self.assertEqual(self.client.retry_after, 330)
        self.assertEqual(self.client.reads, 0)
        self.assertEqual(len(self.client.reports), 1)
        self.assertFalse(self.client.updates)
        self.assertFalse(self.client.launch_bodies)

    def test_resize_finishes_first_and_amd_can_later_launch_and_finish(self):
        self.still_hunting(self.client)
        self.assertEqual(len(self.client.updates), 1)
        fresh = waiting_for_amd(test_resize.original(4, 24))
        self.still_hunting(fresh)

        def resize_notices():
            return [issue for issue in self.session.issues.values() if "resized-4x24" in issue["body"]]

        notice, = resize_notices()
        self.assertNotIn("AMD 已就绪", notice["body"])
        self.assertEqual(self.session.issues[2]["state"], "closed")
        self.still_hunting(fresh)
        fresh.amd_capacity = "AVAILABLE"
        self.still_hunting(fresh)
        self.assertEqual([body["shape"] for body in fresh.launch_bodies], [hunt.AMD_SHAPE])
        self.assertFalse(fresh.updates)
        ready = test_resize.Cloud(test_resize.original(4, 24))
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
        fresh.amd_capacity = "AVAILABLE"
        self.still_hunting(fresh)
        self.assertFalse(fresh.updates)
        self.assertEqual([body["shape"] for body in fresh.launch_bodies], [hunt.AMD_SHAPE])

    def test_missing_stopped_or_unreadable_a1_does_not_break_amd_retries(self):
        self.client.extra = []
        self.still_hunting(self.client)
        self.client.extra = [test_resize.original(state="STOPPED")]
        self.still_hunting(self.client)
        self.client.extra = [test_resize.original()]
        self.client.faults["root"] = True
        self.still_hunting(self.client)
        self.client.amd_capacity = "AVAILABLE"
        self.still_hunting(self.client)
        self.assertEqual([body["shape"] for body in self.client.launch_bodies], [hunt.AMD_SHAPE])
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
        self.client.amd_capacity = "AVAILABLE"
        self.client.responses["amd"] = 500, {"message": "Out of host capacity"}, {}
        self.session.fail = hunt.idle_marker(hunt.AMD_SHAPE)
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
        self.assertFalse(self.client.launch_bodies)
        self.assertFalse(self.client.updates)

    def test_closed_amd_notice_still_blocks_replacement(self):
        self.session.issues[3] = self.session.issue(
            3, hunt.ready_marker("amd") + "\n" + hunt.AMD_READY, "closed")
        self.client.amd_capacity = "AVAILABLE"
        self.session.check("resize_review", self.client)
        self.assertFalse(self.client.launch_bodies)
        self.assertFalse(self.client.updates)

    def test_done_marker_stops_a1_checks_and_does_not_authorize_a_second_resize(self):
        from hunter import resize
        a1 = test_resize.original(4, 24)
        self.session.issues[3] = self.session.issue(3, resize.success_marker(a1["id"]), "closed")
        self.client.extra = [a1]
        self.still_hunting(self.client)
        self.assertEqual(self.client.reads, 0)
        self.assertEqual(len(self.client.reports), 1)
        self.client.extra = [test_resize.original()]
        self.still_hunting(self.client)
        self.assertFalse(self.client.updates)
        self.assertEqual(len(self.client.reports), 2)

    def test_invalid_resize_record_never_blocks_amd_creation_or_allows_shutdown(self):
        from hunter import resize
        self.session.issues[3] = self.session.issue(3, resize.MARKER + "damaged")
        self.still_hunting(self.client)
        self.assertFalse(self.client.updates)
        self.client.amd_capacity = "AVAILABLE"
        self.still_hunting(self.client)
        self.assertEqual(len(self.client.launch_bodies), 1)
        self.client.existing_amd = True
        self.session.check("resize_review", self.client)
        self.assertFalse(self.client.updates)

    def test_amd_unavailable_does_not_stop_if_a1_launch_notice_is_missing(self):
        self.session.issues[2]["body"] = hunt.ready_marker("unrelated")
        self.still_hunting(self.client)
        self.assertFalse(self.client.updates)
        self.assertEqual(len(self.client.reports), 1)
        self.assertEqual(self.session.api.call_count, 1)
