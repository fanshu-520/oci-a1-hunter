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
