"""Replay real AMD/A1 outcomes through the VPS cadence without network or sleeps."""

import os
import unittest
from unittest.mock import Mock, patch

import hunt
from tests import test_resize
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd


class CadenceWindowTest(unittest.TestCase):
    def setUp(self):
        self.session = test_resize.ResizeTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        os.environ.pop("GITHUB_ACTIONS")
        runtime = Mock(host_digest=hunt.resize.digest(test_resize.original()["id"]))
        runtime.journal.cooldown.return_value = (0, 0)
        runtime.journal.load_pacing.return_value = None
        runtime.journal.completed = False
        self.enterContext(patch.multiple(hunt, LOCAL=runtime, RETRY_SECONDS=120, STEADY_RETRY=True))
        self.clock = self.enterContext(patch.object(hunt.time, "time", return_value=3600000))
        # Select each window's upper bound so overlapping intervals are distinguishable.
        self.jitter = self.enterContext(patch.object(hunt.random, "randint", side_effect=lambda lo, hi: hi))
        self.client = waiting_for_amd()
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {}
        self.client.hourly = hunt.HourlyProfile("")
        self.cadence = hunt.Cadence(pacer=hunt.Pacer())

    def cycle(self, expected="no_capacity"):
        hunt.run(self.client, make_cfg(), followup=self.cadence.followup)
        self.assertEqual(hunt.LAST_STATUS, expected)
        schedule = self.cadence.local_wait if hunt.LOCAL is not None else self.cadence.next_wait
        return schedule(self.client, expected, 2000)

    def test_only_eight_complete_dual_misses_earn_the_first_step(self):
        self.assertEqual([self.cycle(), self.cycle()], [90, 90])
        self.assertEqual(self.client.amd_result, "waiting")
        self.assertEqual((self.cadence.amd_misses, self.cadence.pacer.clean), (1, 1))
        self.assertEqual([self.cycle() for _ in range(7)], [90] * 6 + [59])
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (8, 9))
        self.assertEqual((self.cadence.reason, self.cadence.floor), ("adaptive", 55))
        self.assertEqual(self.client.hourly.window(), (60, 70))
        self.assertIn("60–70", self.client.hourly.describe())

    def test_real_round_restarts_streak_and_recovers_after_inherited_cooldown(self):
        waits = []

        def advance(seconds):
            self.clock.return_value += seconds
            if seconds != hunt.TARGET_GAP_SECONDS:
                waits.append(seconds)

        def replay(minutes):
            waits.clear()
            with (patch.multiple(hunt, LOOP_MINUTES=minutes, OciClient=Mock(return_value=self.client),
                                 Summary=Mock()),
                  patch.object(hunt.time, "monotonic", side_effect=lambda: self.clock.return_value),
                  patch.object(hunt.time, "sleep", side_effect=advance)):
                self.assertEqual(hunt.run_round(make_cfg(), None), 0)
            return waits

        hunt.LOCAL.journal.cooldown.return_value = (self.clock.return_value - 1, 1)
        self.assertEqual(replay(13), [90] * 8 + [70])
        hunt.LOCAL.journal.set_cooldown.assert_called_once_with(0, 0)
        saved = hunt.LOCAL.journal.save_pacing.call_args.args[0]
        hunt.LOCAL.journal.load_pacing.return_value = saved
        hunt.LOCAL.journal.cooldown.return_value = (0, 0)
        self.assertEqual(replay(11), [90, 90] + [70] * 7)
        self.clock.return_value = saved["freeze"]
        self.assertEqual(replay(13), [90] * 8 + [59])

    def test_hourly_fallback_prefers_live_limits_to_clean_history(self):
        self.cadence = hunt.Cadence()
        for _ in range(11):
            self.cycle()
        self.clock.return_value += 24 * 3600
        self.assertEqual([self.cycle() for _ in range(8)], [70] * 8)
        self.client.hourly.record(True)
        self.assertEqual(self.cycle(), 90)

    def test_quota_pause_breaks_amd_streak_and_restores_one_followup_on_release(self):
        for _ in range(3):
            self.cycle()
        self.client.responses["amd"] = 400, {"code": "QuotaExceeded"}, {}
        self.assertEqual(self.cycle(), 90)
        self.assertEqual(self.cadence.amd_misses, 0)
        self.session.issues[self.client.idle_issues[hunt.AMD_SHAPE]]["state"] = "closed"
        self.client.responses["amd"] = 500, {"code": "OutOfHostCapacity"}, {}
        self.assertEqual(self.cycle(), 90)
        self.assertIsNotNone(self.cadence.followup)
        self.assertEqual(self.cadence.amd_misses, 1)

    def test_invalid_mode_or_off_with_pending_resize_keeps_normal_wait(self):
        os.environ["A1_RESIZE_MODE"] = "invalid"
        self.assertEqual([self.cycle(), self.cycle()], [180, 180])
        os.environ["A1_RESIZE_MODE"] = "apply"
        self.client.update = TimeoutError()
        self.assertEqual(self.cycle("pending"), 180)
        os.environ["A1_RESIZE_MODE"] = "off"
        self.assertEqual([self.cycle(), self.cycle()], [180, 180])
        self.assertEqual(len(self.client.updates), 1)
        self.assertEqual(self.cadence.amd_misses, 0)

    def test_failed_inventory_resets_streak_and_query_429_slows_both_targets(self):
        for _ in range(9):
            self.cycle()
        with patch.object(self.client, "list_all", side_effect=hunt.HuntError("offline")):
            self.assertEqual(self.cycle("retry"), 180)
        self.assertEqual((self.cadence.amd_misses, self.cadence.pacer.clean), (0, 0))
        self.assertEqual([self.cycle() for _ in range(9)][-1], 54)
        for delay, upper in ((55, 59), (60, 70)):
            with patch.object(self.client, "list_all", side_effect=lambda *a: hunt.throttled(
                    self.client, {"Retry-After": "420"})):
                self.assertEqual(self.cycle("rate_limited"), 420)
            self.assertEqual((self.cadence.amd_misses, self.cadence.pacer.clean), (0, 0))
            self.assertEqual(self.cadence.pacer.delay, delay)
            self.clock.return_value += 420
            self.assertEqual([self.cycle() for _ in range(9)][-1], upper)

    def test_actions_retains_existing_clean_hour_window(self):
        with patch.object(hunt, "LOCAL", None), patch.dict(os.environ, GITHUB_ACTIONS="true"):
            self.assertEqual([self.cycle() for _ in range(9)][-1], 70)
            self.assertEqual(self.cadence.pacer.clean, 0)

    def test_closed_quota_record_keeps_429_across_restart_and_larger_clean_snapshot(self):
        self.client.responses["amd"] = 429, {}, {"Retry-After": "275"}
        self.assertEqual(self.cycle("rate_limited"), 275)
        self.clock.return_value += 275
        self.client.responses["amd"] = 400, {"code": "QuotaExceeded"}, {}
        self.cycle()
        self.session.issues[self.client.idle_issues[hunt.AMD_SHAPE]]["state"] = "closed"
        clean = hunt.HourlyProfile("")
        for _ in range(12):
            clean.record(False)
        body = hunt.idle_marker(hunt.AMD_SHAPE) + clean.marker()
        self.session.issues[8] = self.session.issue(8, body, "closed")

        self.client = waiting_for_amd()
        self.client.update = 500, {"code": "OutOfHostCapacity"}, {}
        self.client.hourly = hunt.HourlyProfile("")
        self.cadence = hunt.Cadence()
        self.assertEqual([self.cycle() for _ in range(9)], [90] * 9)
        self.assertEqual(self.client.hourly.buckets[self.clock.return_value // 3600], (20, 1))

    def test_disabled_adaptation_uses_hourly_wait_and_earns_no_samples(self):
        with patch.object(hunt, "STEADY_RETRY", False):
            self.assertEqual([self.cycle() for _ in range(9)][-1], 70)
            self.assertEqual(self.cadence.pacer.clean, 0)
            self.assertEqual(self.client.hourly.window(), (60, 70))
        self.assertEqual([self.cycle() for _ in range(8)], [70] * 7 + [59])

    def resume_after_limit(self):
        self.jitter.side_effect = lambda lo, hi: lo
        self.cadence.pacer.limited(self.clock.return_value, 120)
        self.clock.return_value += 120
        self.assertGreater(self.cadence.pacer.freeze, self.clock.return_value)

    def test_frozen_base_protects_both_halves_and_the_warmup(self):
        self.resume_after_limit()
        self.assertEqual(self.cycle(), 65)
        self.assertEqual((self.cadence.reason, self.cadence.floor), ("pressure", 65))
        self.assertIsNotNone(self.cadence.followup)
        self.assertEqual(self.cycle(), 65)
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (1, 2))
        self.assertEqual([self.cycle() for _ in range(7)], [65] * 7)
        self.assertEqual(self.cadence.pacer.delay, 60)
        self.clock.return_value = self.cadence.pacer.freeze
        self.assertEqual(self.cycle(), 60)

    def test_repeated_pressure_protects_the_split_wait_across_restart(self):
        for _ in range(4):
            self.resume_after_limit()
        self.cadence = hunt.Cadence(pacer=hunt.Pacer.restore(
            self.cadence.pacer.state(), self.clock.return_value))
        self.assertEqual([self.cycle(), self.cycle()], [90, 90])
        self.assertEqual((self.cadence.reason, self.cadence.floor), ("pressure", 90))
        self.assertEqual([self.cycle() for _ in range(7)], [90] * 7)

    def test_switching_from_frozen_a1_to_dual_protects_the_first_wait(self):
        for _ in range(64):
            self.cadence.pacer.success("a1", self.clock.return_value)
        self.resume_after_limit()
        self.assertEqual(self.cadence.pacer.delay, 25)
        self.resume_after_limit()
        self.assertEqual(self.cadence.pacer.delay, 35)
        self.assertEqual([self.cycle(), self.cycle()], [65, 65])
        self.assertEqual(self.cadence.pacer.delay, 60)

    def test_frozen_amd_only_respects_longer_hourly_windows(self):
        self.client.extra = [test_resize.original(2, 12)]
        self.resume_after_limit()
        self.assertEqual([self.cycle(), self.cycle()], [120, 70])
        self.assertIsNone(self.cadence.followup)
        self.client.hourly.record(True)
        self.assertEqual(self.cycle(), 75)
        self.client.hourly.record(True)
        self.assertEqual(self.cycle(), 100)
        self.jitter.side_effect = lambda lo, hi: hi
        self.assertEqual(self.cycle(), 130)
        self.assertFalse(self.client.updates)
