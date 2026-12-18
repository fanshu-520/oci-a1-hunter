"""Exercise the real retry loop and handoff using simulated time and transports."""

import unittest
from unittest.mock import call, patch

import hunt
from tests import test_resize
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.enterContext(patch.object(hunt, "RETRY_SECONDS", 120))
        self.enterContext(patch.object(hunt, "load_config", return_value=make_cfg()))
        self.sleep = self.enterContext(patch.object(hunt.time, "sleep"))

    def test_jitter_and_consecutive_429s(self):
        with patch.object(hunt.random, "randint", return_value=60) as jitter:
            self.assertEqual(hunt.retry_delay(0, 0), 180)
            jitter.assert_called_once_with(0, 60)
        with patch.object(hunt.random, "randint", return_value=0):
            self.assertEqual([hunt.retry_delay(120, n) for n in range(1, 6)],
                             [120, 240, 480, 600, 600])
            self.assertEqual(hunt.retry_delay(1400, 5), 1400)
            self.assertEqual(hunt.retry_delay(0, 0), 120)
        with patch.object(hunt.random, "randint", return_value=30) as jitter:
            self.assertEqual(hunt.retry_delay(0, 0, fast=True), 90)
            jitter.assert_called_once_with(0, 30)
            self.assertEqual(hunt.retry_delay(315, 2, fast=True), 315)

    def first_miss(self):
        client = waiting_for_amd()
        client.update = 500, {"code": "OutOfHostCapacity"}, {}
        self.session.check("no_capacity", client)
        cadence = hunt.Cadence()
        self.assertIn(cadence.next_wait(client, hunt.LAST_STATUS, 2400), range(60, 91))
        self.assertIsNotNone(cadence.followup)
        return client, cadence

    def test_initial_split_then_both_targets_run_faster(self):
        client = waiting_for_amd()
        client.update = 500, {"code": "OutOfHostCapacity"}, {}
        events = []
        request = client.request

        def trace(method, host, path, **kwargs):
            if method in ("POST", "PUT"):
                events.append(method)
            return request(method, host, path, **kwargs)

        self.sleep.side_effect = events.append
        with (patch.object(client, "request", side_effect=trace),
              patch.object(hunt, "OciClient", return_value=client),
              patch.object(hunt, "LOOP_MINUTES", 5),
              patch.object(hunt.random, "randint", return_value=0),
              patch.object(hunt.time, "monotonic", side_effect=[0, 20, 100, 180, 260])):
            self.assertEqual(hunt.main(), 0)
        self.assertEqual(events, ["POST", 5, "PUT", 60, 5, "PUT", 60,
                                  "POST", 5, "PUT", 60, "POST", 5, "PUT", 60])
        self.assertEqual(len(self.session.issues), 3)

    def test_followup_rechecks_amd_record_before_any_write(self):
        client, cadence = self.first_miss()
        self.session.issues[3]["body"] = hunt.idle_marker(hunt.AMD_SHAPE)
        hunt.run(client, make_cfg(), followup=cadence.followup)
        self.assertEqual(hunt.LAST_STATUS, "retry")
        self.assertEqual(len(client.launch_bodies), 1)
        self.assertEqual(len(client.updates), 1)

    def test_followup_does_not_replace_a_changed_a1_record(self):
        client, cadence = self.first_miss()
        self.session.issues[4]["body"] = self.session.issues[4]["body"].replace(":idle:", ":pending:")
        hunt.run(client, make_cfg(), followup=cadence.followup)
        self.assertEqual(len(client.launch_bodies), 1)
        self.assertEqual(len(client.updates), 1)
        self.assertIn(":pending:", self.session.issues[4]["body"])

    def test_new_amd_while_waiting_cancels_the_extra_put(self):
        client, cadence = self.first_miss()
        client.existing_amd = True
        hunt.run(client, make_cfg(), followup=cadence.followup)
        self.assertEqual(len(client.launch_bodies), 1)
        self.assertEqual(len(client.updates), 1)
        self.assertFalse(self.session.disabled)

    def test_throttle_during_followup_resets_speed_for_both(self):
        client, cadence = self.first_miss()
        client.update = 429, {}, {"Retry-After": "370"}
        hunt.run(client, make_cfg(), followup=cadence.followup)
        self.assertEqual(hunt.LAST_STATUS, "rate_limited")
        self.assertEqual(cadence.next_wait(client, hunt.LAST_STATUS, 2000), 370)
        self.assertEqual(cadence.amd_misses, 0)
        self.assertIsNone(cadence.followup)
        self.assertEqual(len(client.launch_bodies), 1)
        self.assertEqual(len(client.updates), 2)
        client.responses["amd"] = 429, {}, {}
        self.session.check("rate_limited", client)
        self.assertEqual(cadence.next_wait(client, hunt.LAST_STATUS, 1600), 240)
        self.assertEqual(len(client.updates), 2)

    def test_ambiguous_amd_never_schedules_a_followup(self):
        client, cadence = self.first_miss()
        hunt.run(client, make_cfg(), followup=cadence.followup)
        cadence.next_wait(client, hunt.LAST_STATUS, 2200)
        client.responses["amd"] = 500, {"code": "InternalError"}, {}
        self.session.check("pending", client)
        self.assertIn(cadence.next_wait(client, hunt.LAST_STATUS, 2000), range(120, 181))
        self.assertIsNone(cadence.followup)
        self.assertEqual(cadence.amd_misses, 0)
        self.assertEqual(len(client.updates), 2)

    def test_aggregate_no_capacity_cannot_accelerate_a_resize_review(self):
        client = waiting_for_amd(test_resize.original(state="STOPPED"))
        cadence = hunt.Cadence()
        for _ in range(2):
            self.session.check("no_capacity", client)
            self.assertIn(cadence.next_wait(client, hunt.LAST_STATUS, 2000), range(120, 181))
            self.assertIsNone(cadence.followup)
        self.assertFalse(client.updates)

    def test_when_amd_ready_a1_can_retry_faster_without_extra_launch(self):
        client = self.session.client
        client.update = 500, {"code": "OutOfHostCapacity"}, {}
        self.session.check("no_capacity", client)
        cadence = hunt.Cadence()
        self.assertIn(cadence.next_wait(client, hunt.LAST_STATUS, 2000), range(60, 91))
        self.assertIsNone(cadence.followup)
        self.assertFalse(client.launch_bodies)

    def test_last_cycle_waits_before_handoff_and_resets_backoff(self):
        client = waiting_for_amd()
        client.update = 500, {"code": "OutOfHostCapacity"}, {}
        client.responses["amd"] = 429, {}, {}

        def recover_after_second_throttle(seconds):
            if seconds == 240:
                client.responses["amd"] = 500, {"code": "OutOfHostCapacity"}, {}

        self.sleep.side_effect = recover_after_second_throttle
        with (patch.object(hunt, "OciClient", return_value=client),
              patch.object(hunt, "LOOP_MINUTES", 7),
              patch.object(hunt.random, "randint", return_value=0),
              patch.object(hunt.time, "monotonic", side_effect=[0, 1, 125, 390])):
            self.assertEqual(hunt.main(), 0)
        self.assertEqual(self.sleep.call_args_list, [call(120), call(240), call(5), call(120)])
        self.assertEqual(len(client.launch_bodies), 3)
        self.assertEqual(len(client.updates), 1)
        self.assertEqual(hunt.LAST_STATUS, "no_capacity")

    def test_retry_after_beyond_timeout_blocks_next_runner_before_oci(self):
        client = waiting_for_amd()
        client.responses["amd"] = 429, {}, {"Retry-After": "4500"}
        with (patch.object(hunt, "OciClient", return_value=client),
              patch.object(hunt, "LOOP_MINUTES", 50),
              patch.object(hunt.time, "time", return_value=1000),
              patch.object(hunt.time, "monotonic", side_effect=[0, 2990])):
            self.assertEqual(hunt.main(), 0)
        self.sleep.assert_called_once_with(610)
        fresh = waiting_for_amd()
        with patch.object(hunt.time, "time", return_value=2000):
            self.session.check("rate_limited", fresh)
        self.assertEqual(fresh.retry_after, 3500)
        self.assertEqual(fresh.inventory_reads, 0)
        self.assertFalse(fresh.launch_bodies)
        self.assertFalse(fresh.updates)
        with patch.object(hunt.time, "time", return_value=5501):
            self.session.check("pending", fresh)
        self.assertEqual(len(fresh.launch_bodies), 1)
        self.assertEqual(len(fresh.updates), 1)
        self.assertEqual(self.session.issues[4]["state"], "closed")

    def test_amd_quota_pause_still_allows_a1_and_independent_completion(self):
        client = waiting_for_amd()
        client.responses["amd"] = 400, {"code": "QuotaExceeded"}, {}
        self.session.check("pending", client)
        self.assertEqual(len(client.updates), 1)
        fresh = waiting_for_amd(test_resize.original(4, 24))
        self.session.check("quota_paused", fresh)
        self.assertFalse(fresh.launch_bodies)
        self.assertFalse(fresh.updates)
        self.assertFalse(self.session.disabled)
        self.assertEqual(self.session.issues[4]["state"], "closed")

    def test_a1_quota_pause_still_allows_amd_after_restart(self):
        client = waiting_for_amd()
        client.update = 400, {"code": "QuotaExceeded"}, {}
        self.session.check("no_capacity", client)
        fresh = waiting_for_amd()
        self.session.check("no_capacity", fresh)
        self.assertEqual(len(fresh.launch_bodies), 1)
        self.assertFalse(fresh.updates)
        self.session.issues[4]["state"] = "closed"
        self.session.check("pending", fresh)
        self.assertEqual(len(fresh.updates), 1)
