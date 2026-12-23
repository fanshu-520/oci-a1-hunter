"""Deterministic retry floors, independent of network time and outer jitter."""

import json
import unittest

from hunter.adaptive import Pacer


class PacerTest(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000
        self.pacer = Pacer.restore(None, self.now)

    def misses(self, count, kind="dual"):
        floors = []
        for _ in range(count):
            self.now += self.pacer.delay + 7
            floors.append(self.pacer.success(kind, self.now))
        return floors

    def restart(self):
        saved = json.loads(json.dumps(self.pacer.state(), allow_nan=False))
        self.pacer = Pacer.restore(saved, self.now)

    def test_eight_same_target_misses_per_step_without_jitter_or_overshoot(self):
        for kind in ("dual", "amd", "a1"):
            with self.subTest(kind=kind):
                self.pacer = Pacer.restore(None, self.now)
                self.assertEqual(self.pacer.delay, 60)
                expected = [max(20, 60 - 5 * (n // 8)) for n in range(1, 81)]
                self.assertEqual(self.misses(80, kind), expected)
                self.assertEqual(self.pacer.delay, 20)

    def test_switching_targets_and_reset_drop_partial_streaks(self):
        for kind in ("dual", "amd", "a1"):
            self.assertEqual(self.misses(7, kind), [60] * 7)
        self.pacer.reset()
        self.assertEqual(self.misses(8, "a1"), [60] * 7 + [55])
        self.assertEqual(self.misses(8, "amd"), [60] * 7 + [55])
        self.assertEqual(self.misses(8, "dual"), [60] * 7 + [55])

    def test_later_limits_are_more_conservative_and_survive_restart(self):
        self.misses(64)
        for pause, delay, hours in ((120, 25, 2), (240, 35, 6), (480, 45, 12),
                                    (600, 55, 12), (600, 60, 12)):
            self.pacer.limited(self.now, pause)
            self.restart()
            self.assertFalse(self.pacer.eligible)
            self.assertEqual(self.pacer.delay, delay)
            self.assertEqual(self.pacer.last_until, self.now + pause)
            self.assertEqual(self.pacer.freeze, self.now + pause + hours * 3600)
            self.now += pause

    def test_pressure_windows_start_at_end_of_server_pause(self):
        self.misses(1)
        for minutes, inside, outside in ((70, 65, 60), (12, 75, 65)):
            self.pacer.limited(self.now, 4500)
            self.now = self.pacer.last_until
            for offset, expected in ((-1, inside), (0, inside), (1, outside)):
                with self.subTest(minutes=minutes, offset=offset):
                    now = self.now + minutes * 60 + offset
                    candidate = Pacer.restore(self.pacer.state(), now)
                    candidate.limited(now, 120)
                    self.assertEqual(candidate.delay, expected)

    def test_recurring_amd_pressure_at_hour_boundary_can_exceed_first_slow_tier(self):
        start = self.now
        self.pacer.limited(start, 120)
        self.pacer.limited(start + 300, 120)
        self.assertEqual(self.pacer.delay, 65)
        for seconds, expected in ((899, 70), (900, 65)):
            now = start + 3600 + seconds
            candidate = Pacer.restore(self.pacer.state(), now)
            candidate.limited(now, 120)
            self.assertEqual(candidate.delay, expected)

    def test_repeated_limits_before_first_miss_survive_restart_and_cap_at_115(self):
        for delay in (60, 65, 75, 85, 95, 105, 115, 115):
            self.pacer.limited(self.now, 600)
            self.now += 600
            self.restart()
            self.assertEqual(self.pacer.delay, delay)
        with self.assertRaises(ValueError):
            Pacer.restore(self.pacer.state() | {"delay": 120}, self.now)

    def test_high_pressure_reprobe_needs_eight_samples_then_retreats_one_step(self):
        self.misses(1)
        for _ in range(3):
            self.pacer.limited(self.now, 120)
            self.now += 120
        self.now += 6 * 3600
        self.restart()
        self.misses(7)
        self.assertEqual(self.pacer.delay, 75)
        self.assertEqual(self.misses(1), [70])
        failed = Pacer.restore(self.pacer.state(), self.now)
        failed.limited(self.now, 120)
        self.assertEqual(failed.delay, 75)
        self.assertEqual(self.misses(24)[7::8], [65, 60, 60])
        self.assertLess(self.now, self.pacer.freeze)
        self.now = self.pacer.freeze
        self.assertEqual(self.misses(8)[-1], 55)

    def test_pressure_tier_can_restart_with_one_new_strike_after_fifteen_hours(self):
        for _ in range(2):
            self.pacer.limited(self.now, 120)
            self.now += 120
        self.now += 15 * 3600
        self.restart()
        self.assertEqual(self.pacer.delay, 65)
        self.pacer.limited(self.now, 120)
        self.restart()
        self.assertGreater(self.pacer.delay, 60)
        self.assertEqual(self.pacer.strikes, 1)
        self.assertEqual(self.pacer.freeze, self.now + 120 + 2 * 3600)

    def test_failed_reprobe_costs_one_step_but_extends_the_next_freeze(self):
        self.misses(64)
        for strike, hours in enumerate((2, 6, 12), start=1):
            self.pacer.limited(self.now, 120)
            self.assertEqual((self.pacer.delay, self.pacer.strikes), (25, strike))
            self.assertEqual(self.pacer.freeze, self.now + 120 + hours * 3600)
            self.now = self.pacer.freeze
            self.restart()
            self.assertEqual(self.misses(8), [60] * 7 + [20])

    def test_six_hour_history_applies_even_when_short_freeze_ended_hours_ago(self):
        self.misses(64)
        self.pacer.limited(self.now, 120)
        for elapsed, strikes in ((6 * 3600 - 1, 2), (6 * 3600, 1)):
            with self.subTest(elapsed=elapsed):
                now = self.now + elapsed
                pacer = Pacer.restore(self.pacer.state(), now)
                pacer.limited(now, 120)
                self.assertEqual((pacer.delay, pacer.strikes), (30, strikes))

    def test_restart_cannot_supply_the_eighth_miss(self):
        self.misses(15)
        self.restart()
        self.assertEqual(self.pacer.delay, 55)
        self.assertEqual(self.misses(8), [60] * 7 + [50])
        self.now += 24 * 3600
        self.restart()
        self.assertEqual(self.pacer.delay, 60)

    def test_clock_rollback_within_a_tier_cannot_complete_the_next_step(self):
        self.misses(15)
        self.assertGreater(self.now - 1, self.pacer.updated)
        self.assertGreaterEqual(self.pacer.success("dual", self.now - 1), 60)
        self.assertEqual((self.pacer.clean, self.pacer.delay), (0, 55))
        self.assertEqual([self.pacer.success("dual", self.now) for _ in range(8)],
                         [60] * 7 + [50])

    def test_rollback_into_prior_freeze_cannot_reuse_fast_tier_or_corrupt_state(self):
        self.misses(64)
        self.pacer.limited(self.now, 120)
        self.now = self.pacer.freeze
        self.assertEqual(self.misses(8)[-1], 20)
        saved = self.pacer.state()
        for kind, when in (("dual", self.pacer.freeze - 1), ("a1", self.pacer.last_limit - 1)):
            self.assertGreaterEqual(self.pacer.success(kind, when), 60)
            self.assertEqual(self.pacer.clean, 0)
            self.assertEqual(self.pacer.state(), saved)
        self.restart()
        self.assertEqual(self.misses(8), [60] * 7 + [20])

    def test_long_retry_after_and_freeze_block_further_steps_until_expiry(self):
        self.misses(64)
        self.pacer.limited(self.now, 3600)
        self.restart()
        self.assertEqual(self.misses(16), [60] * 7 + [25] * 9)
        self.now = self.pacer.freeze - 600
        self.assertEqual(self.misses(8), [25] * 8)
        self.now = self.pacer.freeze
        self.assertEqual(self.misses(8), [25] * 7 + [20])

    def test_expiring_old_samples_never_shortens_an_active_freeze(self):
        self.misses(64)
        self.pacer.limited(self.now, 24 * 3600)
        deadline = self.pacer.freeze
        self.now += 24 * 3600
        self.restart()
        self.assertEqual(self.pacer.freeze, deadline)
        self.assertEqual(self.misses(8)[-1], 25)

    def test_reject_shortened_quiet_period_or_fastest_tier_during_freeze(self):
        self.misses(64)
        for hours in (2, 6, 12):
            self.pacer.limited(self.now, 120)
            saved = self.pacer.state()
            self.now = saved["last_until"]
            too_soon = self.now + hours * 3600 - 1
            for change in ({"freeze": too_soon}, {"delay": 20}):
                with self.subTest(hours=hours, change=change), self.assertRaises(ValueError):
                    Pacer.restore(saved | change, self.now)

    def test_reject_malformed_limit_deadline_and_rolled_back_clock(self):
        self.misses(64)
        with self.assertRaises(ValueError):
            Pacer.restore(self.pacer.state() | {"last_until": self.now + 1}, self.now)
        self.pacer.limited(self.now, 275)
        saved = self.pacer.state()
        for until in (True, None, "275", self.now + 275.0, -1, 0, self.now - 1, saved["freeze"] + 1):
            with self.subTest(until=until), self.assertRaises(ValueError):
                Pacer.restore(saved | {"last_until": until}, self.now)
        with self.assertRaises(ValueError):
            Pacer.restore({k: v for k, v in saved.items() if k != "last_until"}, self.now)
        with self.assertRaises(ValueError):
            Pacer.restore(saved, self.now - 1)

    def test_expired_freeze_and_stale_samples_together_reset_the_pacer(self):
        self.misses(64)
        self.pacer.limited(self.now, 24 * 3600)
        self.now = self.pacer.freeze
        self.restart()
        self.assertEqual(self.pacer.state(), Pacer.restore(None, self.now).state())

    def test_day_long_suspend_requalifies_like_a_restart_after_freeze(self):
        self.misses(64)
        self.pacer.limited(self.now, 120)
        self.now += 120
        self.assertEqual(self.misses(8)[-1], 25)
        self.now = self.pacer.updated + 24 * 3600
        self.assertEqual(self.pacer.success("dual", self.now), 60)
        self.assertEqual((self.pacer.clean, self.pacer.delay, self.pacer.strikes), (1, 60, 0))
        self.assertEqual(self.misses(7), [60] * 6 + [55])

    def test_suspend_never_clears_a_live_freeze(self):
        self.misses(64)
        self.pacer.limited(self.now, 24 * 3600)
        self.now += 24 * 3600
        self.assertEqual(self.misses(8)[-1], 25)
        self.assertEqual(self.pacer.strikes, 1)

    def test_malformed_or_partial_state_cannot_select_a_faster_floor(self):
        self.misses(64)
        valid = self.pacer.state()
        for change in ({"delay": True}, {"delay": 15}, {"delay": 21}, {"delay": "20"},
                       {"kind": 0}, {"kind": 4}, {"version": 2}, {"clean": 99},
                       {"updated": self.now + 1}, {"strikes": 4}, {"last_limit": self.now},
                       {"strikes": 1, "last_limit": self.now, "freeze": self.now - 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Pacer.restore(valid | change, self.now)
        with self.assertRaises(ValueError):
            Pacer.restore({"delay": 20}, self.now)
