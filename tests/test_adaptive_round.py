"""Replay whole VPS rounds using a virtual clock and a real temporary journal."""

import io
import os
import unittest
from contextlib import closing, nullcontext, redirect_stdout
from dataclasses import replace
from threading import get_ident
from unittest.mock import patch

import hunt
import vps
from hunter.adaptive import Pacer
from hunter.local_journal import LocalJournal
from tests import test_vps
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd


class AdaptiveRoundTest(unittest.TestCase):
    def setUp(self):
        self.service = test_vps.VPS()
        self.addCleanup(self.service.doCleanups)
        self.service.setUp()
        LocalJournal.seed(self.service.db, self.service.rows)
        self.now = 1_800_000_000
        self.enterContext(patch.multiple(hunt, LOOP_MINUTES=50, RETRY_SECONDS=120, DRY_RUN=False))
        self.enterContext(patch.object(vps, "require_approval"))
        self.enterContext(patch.object(hunt.random, "randint", new=lambda low, high: low))
        self.enterContext(patch.multiple(hunt.time, monotonic=lambda: self.now, time=lambda: self.now))

    def replay(self, waits, posts, puts, elapsed, *, enabled=True, runtime=None, cfg=None):
        start, owner = self.now, get_ident()
        events = []
        client = waiting_for_amd()
        client.update = 500, {"code": "OutOfHostCapacity"}, {}
        request = client.request

        def trace(method, host, path, **kwargs):
            self.assertEqual(get_ident(), owner)
            if method in ("POST", "PUT"):
                events.append(method)
            return request(method, host, path, **kwargs)

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.assertLess(self.now - start, 3200)
            events.append(seconds)
            self.now += seconds

        # Always create a new client. Only a running service retains its lock and connection.
        with ((nullcontext(runtime.journal) if runtime else closing(LocalJournal(self.service.db))) as journal,
              (nullcontext(runtime.lock) if runtime else (self.service.state / "writer.lock").open("a")) as lock,
              patch.object(client, "request", new=trace),
              patch.object(hunt.time, "sleep", new=sleep),
              patch.object(hunt, "OciClient", return_value=client),
              patch.multiple(hunt, STEADY_RETRY=enabled,
                             LOCAL=runtime or vps.Runtime(journal, lock, self.service.db,
                                                          hunt.resize.digest(self.service.host))),
              redirect_stdout(io.StringIO())):
            self.assertEqual(hunt.run_round(cfg or make_cfg(), None), 0)
            self.assertFalse(journal.completed)
            self.assertEqual(journal.cooldown(), (0, 0))

        self.assertEqual(hunt.LAST_STATUS, "no_capacity")
        self.assertFalse(client.holds or client.pending or client.reports)
        self.assertEqual((len(client.launch_bodies), len(client.updates)), (posts, puts))
        self.assertTrue(all(body["shape"] == hunt.AMD_SHAPE for body in client.launch_bodies))
        # Initial inventory, another before each write, and original A1 before/after PUT.
        self.assertEqual(client.inventory_reads, posts + 2 * puts)
        self.assertEqual(client.reads, 2 * puts)
        expected = []
        for cycle, wait in enumerate(waits):
            if cycle != 1:  # Exactly one A1-only followup during the initial AMD pause.
                expected.append("POST")
            expected.extend([5, "PUT", wait])
        self.assertEqual(events, expected)
        self.assertEqual(self.now - start, elapsed)
        self.assertLessEqual(elapsed - waits[-1], 3000)
        self.assertGreater(elapsed, 3000)  # Finish the full final wait across the boundary.

    def test_dual_misses_requalify_after_reopening_journal(self):
        # The first eight pauses contain seven dual attempts and one A1-only attempt.
        steps = [delay for delay in (60, 55, 50, 45, 40, 35, 30) for _ in range(8)]
        self.replay(steps + [25] * 7, posts=62, puts=63, elapsed=3010)
        self.replay([60] * 8 + [20] * 100, posts=107, puts=108, elapsed=3020)

    def live_writer(self):
        journal = self.enterContext(closing(LocalJournal(self.service.db)))
        lock = self.enterContext((self.service.state / "writer.lock").open("a"))
        self.runtime = vps.Runtime(journal, lock, self.service.db, hunt.resize.digest(self.service.host))
        self.cfg = make_cfg()
        self.enterContext(patch.multiple(hunt, LOCAL=self.runtime, STEADY_RETRY=True))
        self.enterContext(redirect_stdout(io.StringIO()))
        pacer = Pacer()
        for _ in range(64):
            pacer.success("dual", self.now)
        journal.save_pacing(pacer.state())
        return pacer

    def test_same_live_writer_still_splits_first_wait_and_needs_two_new_dual_misses(self):
        self.live_writer()
        self.replay([60] * 8 + [20] * 100, 107, 108, 3020, runtime=self.runtime, cfg=self.cfg)
        self.assertIsNotNone(self.runtime.previous_round)
        self.replay([60] * 2 + [20] * 115, 116, 117, 3005, runtime=self.runtime, cfg=self.cfg)
        self.assertNotIn("clean", self.runtime.journal.load_pacing())

    def boundary(self):
        """Exercise a real final dual miss without replaying fifty minutes per fault."""
        cadence = hunt.Cadence(pacer=self.live_writer(), amd_misses=8)
        cloud = waiting_for_amd()
        cloud.update = 500, {"code": "OutOfHostCapacity"}, {}
        hunt.run(cloud, self.cfg)
        wait = cadence.local_wait(cloud, hunt.LAST_STATUS, 1)
        self.assertEqual(wait, 20)
        self.runtime.previous_round = hunt.PreviousRound.capture(self.cfg, cloud, cadence, wait)
        self.assertIsNotNone(self.runtime.previous_round)
        self.now += wait
        return cloud

    def first_waits(self, cloud, count=3):
        waits = []

        def sleep(seconds):
            self.now += seconds
            if seconds != 5:
                waits.append(seconds)
                if len(waits) == count:
                    raise StopIteration

        with (patch.object(hunt, "OciClient", return_value=cloud),
              patch.object(hunt.time, "sleep", new=sleep), self.assertRaises(StopIteration)):
            hunt.run_round(self.cfg, None)
        self.assertIsNone(self.runtime.previous_round)
        return waits

    def test_verified_handoff_narrows_both_halves_only_and_reports_actual_waits(self):
        self.boundary()
        cloud = waiting_for_amd()
        cloud.update = 500, {"code": "OutOfHostCapacity"}, {}
        with (patch.object(hunt.random, "randint", new=lambda low, high: high),
              patch.object(hunt.Summary, "schedule") as schedule):
            self.assertEqual(self.first_waits(cloud), [64, 64, 24])
        self.assertEqual([call.args for call in schedule.call_args_list],
                         [(64, 0, "standard"), (64, 0, "standard"), (24, 20, "adaptive")])
        self.assertEqual((len(cloud.launch_bodies), len(cloud.updates)), (2, 3))

    def test_handoff_keeps_short_draws_and_redraws_only_above_64(self):
        cloud = self.boundary()
        with patch.object(hunt.random, "randint", side_effect=[4, 5, 0]) as draws:
            self.assertEqual(self.first_waits(cloud, 2), [64, 60])
        self.assertEqual([call.args for call in draws.call_args_list], [(0, 30), (0, 30), (0, 4)])

    def test_late_followup_cannot_buy_another_pair_by_shortening_the_wait(self):
        for remaining, diagnostics, expected in (
            (70, 0, [64, 90]), (64, 0, [64, 90]), (63, 0, [64, 90]),
            (89, 0, [64, 90]), (90, 0, [64, 64, 24]), (90, 20, [64, 64]),
        ):
            with self.subTest(remaining=remaining, diagnostics=diagnostics):
                self.boundary()
                deadline = self.now + hunt.LOOP_MINUTES * 60
                cloud = waiting_for_amd()
                cloud.update = 500, {"code": "OutOfHostCapacity"}, {}
                request = cloud.request
                scheduled, waits = [], []

                def delay_followup(method, *args, **kwargs):
                    if method == "PUT" and len(cloud.updates) == 1:
                        self.now = deadline - remaining
                    return request(method, *args, **kwargs)

                def schedule(wait, floor, reason):
                    scheduled.append(wait)
                    if len(scheduled) == 2:
                        self.now += diagnostics

                def sleep(seconds):
                    self.now += seconds
                    if seconds != 5:
                        waits.append(seconds)

                with (patch.object(hunt.random, "randint", new=lambda low, high: high),
                      patch.object(hunt, "OciClient", return_value=cloud),
                      patch.object(cloud, "request", new=delay_followup),
                      patch.object(hunt.Summary, "schedule", side_effect=schedule),
                      patch.object(hunt.time, "sleep", new=sleep)):
                    self.assertEqual(hunt.run_round(self.cfg, None), 0)
                self.assertEqual(scheduled, expected)
                self.assertEqual(waits, expected)
                self.assertEqual((len(cloud.launch_bodies), len(cloud.updates)),
                                 (len(expected) - 1, len(expected)))

    def test_saved_fast_tier_alone_never_narrows_the_split_wait(self):
        cloud = self.boundary()
        self.runtime.previous_round = None
        with patch.object(hunt.random, "randint", new=lambda low, high: high):
            self.assertEqual(self.first_waits(cloud, 2), [90, 90])

    def test_failed_pacing_save_keeps_both_original_waits(self):
        cloud = self.boundary()
        state = self.runtime.previous_round.state
        state["updated"] -= 3600  # The first new sample must refresh the durable tier.
        self.runtime.journal.save_pacing(state)
        with (patch.object(hunt.random, "randint", new=lambda low, high: high),
              patch.object(self.runtime.journal, "save_pacing", side_effect=hunt.HuntError("save failed")) as save):
            self.assertEqual(self.first_waits(cloud, 2), [90, 90])
        save.assert_called_once()

    def test_followup_service_pause_overrides_the_second_half(self):
        cloud = self.boundary()
        request = cloud.request

        def pause(method, *args, **kwargs):
            if method == "PUT" and len(cloud.updates) == 2:  # Old round, new pair, then extra PUT.
                hunt.note_throttle(cloud, {"Retry-After": "275"})
                cloud.update = 503, {"code": "OutOfHostCapacity"}, {"Retry-After": "275"}
            return request(method, *args, **kwargs)

        with (patch.object(hunt.random, "randint", new=lambda low, high: high),
              patch.object(cloud, "request", new=pause)):
            self.assertEqual(self.first_waits(cloud, 2), [64, 275])
        self.assertEqual((len(cloud.launch_bodies), len(cloud.updates)), (2, 3))
        self.assertEqual(self.runtime.journal.cooldown(), (self.now, 1))

    def test_old_or_skewed_clocks_changed_owner_and_persisted_tier_cannot_help(self):
        self.boundary()
        prior = self.runtime.previous_round
        cadence = hunt.Cadence()
        cadence.restore_pacing(0)
        self.assertTrue(prior.resume(self.cfg, cadence))
        self.assertFalse(prior.resume(make_cfg(), cadence))
        for wall, elapsed in ((-1, -1), (3, 3), (1, 0), (0, 1)):
            with (self.subTest(wall=wall, elapsed=elapsed),
                  patch.object(hunt.time, "time", return_value=self.now + wall),
                  patch.object(hunt.time, "monotonic", return_value=self.now + elapsed)):
                self.assertFalse(prior.resume(self.cfg, cadence))
        for attr, value in (("host_digest", "0" * 64), ("session", object()),
                            ("lock", self.enterContext((self.service.state / "writer.lock").open("a"))),
                            ("journal", self.enterContext(closing(LocalJournal(self.service.db))))):
            with self.subTest(attr=attr), patch.object(self.runtime, attr, value):
                self.assertFalse(prior.resume(self.cfg, cadence))
        with patch.object(self.runtime.journal, "load_pacing", side_effect=hunt.HuntError("read failed")):
            self.assertFalse(prior.resume(self.cfg, cadence))
        self.runtime.journal.save_pacing(cadence.pacer.state() | {"delay": 25})
        self.assertFalse(prior.resume(self.cfg, cadence))

    def test_new_record_with_same_host_invalidates_streak_before_first_put_rewrites_it(self):
        cloud = self.boundary()
        journal = self.runtime.journal
        arm = self.runtime.previous_round.arm
        with journal.db:
            journal.db.execute("UPDATE issues SET body=replace(body, ?, ':idle:99:') WHERE number=?",
                               (f":idle:{arm.timestamp}:", arm.number))
        with patch.object(hunt.random, "randint", new=lambda low, high: high):
            self.assertEqual(self.first_waits(cloud), [90, 90, 90])

    def test_settling_earlier_work_is_not_a_fresh_pair_of_misses(self):
        cloud = self.boundary()
        self.assertTrue(hunt.PreviousRound.same_idle_records(cloud))
        amd, arm = cloud.starting_idle
        for records in ((None, arm), (amd + 1, arm), (amd, replace(arm, target="4x24")),
                        (amd, replace(arm, state="pending", work="a" * 64))):
            with self.subTest(records=records):
                cloud.starting_idle = records
                self.assertFalse(hunt.PreviousRound.same_idle_records(cloud))

    def test_clock_rollback_during_the_extra_put_discards_the_old_samples(self):
        cloud = self.boundary()
        start = self.now
        with (patch.object(hunt.time, "time", new=lambda: self.now - (120 if self.now - start >= 60 else 0)),
              patch.object(hunt.random, "randint", new=lambda low, high: high)):
            self.assertEqual(self.first_waits(cloud), [64, 90, 90])

    def test_first_query_limit_discards_previous_round_without_a_write(self):
        self.boundary()
        cloud = waiting_for_amd()
        with patch.object(cloud, "list_all", side_effect=lambda *a: hunt.throttled(cloud, {"Retry-After": "275"})):
            self.assertEqual(self.first_waits(cloud, 1), [275])
        self.assertFalse(cloud.launch_bodies or cloud.updates)
        self.assertEqual(self.runtime.journal.cooldown(), (self.now, 1))

    def test_ambiguous_first_post_never_replays_or_starts_a_new_resize(self):
        self.boundary()
        cloud = waiting_for_amd()
        cloud.responses["amd"] = 500, {"code": "InternalError"}, {}
        waits = self.first_waits(cloud)
        self.assertTrue(all(wait >= 120 for wait in waits))
        self.assertEqual((len(cloud.launch_bodies), len(cloud.updates)), (1, 0))

    def test_disabled_adaptation_keeps_original_50_minute_round(self):
        prior = Pacer()
        for _ in range(64):
            prior.success("dual", self.now)
        with closing(LocalJournal(self.service.db)) as journal:
            journal.save_pacing(prior.state())
        self.replay([60] * 47, posts=46, puts=47, elapsed=3055, enabled=False)

    def test_incomplete_saved_tier_falls_back_for_the_whole_round(self):
        with closing(LocalJournal(self.service.db)) as journal:
            journal.save_pacing({"delay": 20})
        self.replay([60] * 47, posts=46, puts=47, elapsed=3055)

    def test_one_ineligible_cycle_breaks_the_dual_miss_streak(self):
        journal = self.enterContext(closing(LocalJournal(self.service.db)))
        lock = self.enterContext((self.service.state / "writer.lock").open("a"))
        runtime = vps.Runtime(journal, lock, self.service.db)
        self.enterContext(patch.multiple(hunt, LOCAL=runtime, STEADY_RETRY=True))
        self.enterContext(redirect_stdout(io.StringIO()))

        def cycle():
            hunt.run(client, make_cfg(), followup=cadence.followup)
            wait = cadence.local_wait(client, hunt.LAST_STATUS, 2000)
            self.now += wait + 5
            return wait

        for mode, enabled in (("apply", False), ("off", True), ("plan", True)):
            with self.subTest(mode=mode, enabled=enabled):
                client, cadence = waiting_for_amd(), hunt.Cadence(pacer=Pacer())
                client.update = 500, {"code": "OutOfHostCapacity"}, {}
                self.assertEqual([cycle() for _ in range(8)], [60] * 8)
                self.assertEqual(cadence.pacer.clean, 7)  # The extra A1 PUT does not count.
                with (patch.dict(os.environ, A1_RESIZE_MODE=mode),
                      patch.object(hunt, "STEADY_RETRY", enabled)):
                    self.assertGreaterEqual(cycle(), 60)
                self.assertEqual(cadence.pacer.clean, 0)
                self.assertEqual([cycle() for _ in range(8)], [60] * 7 + [55])
