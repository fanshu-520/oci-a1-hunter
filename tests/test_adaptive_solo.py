"""Exercise single-target pacing through the real VPS journal, with an offline OCI client."""

import io
import unittest
from contextlib import closing, redirect_stdout
from unittest.mock import patch

import hunt
import vps
from hunter.local_journal import ISSUES, LocalJournal
from tests import test_vps
from tests.fakes import make_cfg
from tests.test_resize import Cloud, original


MISS = 500, {"code": "OutOfHostCapacity"}, {}


class AdaptiveSoloTest(unittest.TestCase):
    def setUp(self):
        session = test_vps.VPS()
        self.addCleanup(session.doCleanups)
        session.setUp()
        self.enterContext(redirect_stdout(io.StringIO()))
        LocalJournal.seed(session.db, session.rows)
        self.store = self.enterContext(closing(LocalJournal(session.db)))
        lock = self.enterContext((session.state / "writer.lock").open("a"))
        runtime = vps.Runtime(self.store, lock, session.db, hunt.resize.digest(session.host))
        self.enterContext(patch.object(vps, "require_approval"))
        self.enterContext(patch.multiple(hunt, LOCAL=runtime, DRY_RUN=False, RETRY_SECONDS=120, STEADY_RETRY=True))
        self.clock = self.enterContext(patch.object(hunt.time, "time", return_value=1000))
        self.jitter = self.enterContext(patch.object(hunt.random, "randint", side_effect=lambda low, high: low))
        self.client = Cloud()
        self.client.update = self.client.responses["amd"] = MISS
        self.client.hourly = hunt.HourlyProfile("")
        self.cadence = hunt.Cadence(pacer=hunt.Pacer.restore(None, 1000))

    def cycle(self, status="no_capacity"):
        hunt.run(self.client, make_cfg(), followup=self.cadence.followup)
        self.assertEqual(hunt.LAST_STATUS, status)
        wait = self.cadence.local_wait(self.client, status, 2000)
        self.clock.return_value += wait + 7
        return wait

    def amd_only(self):
        self.client.existing_amd = False
        self.client.extra = [original(2, 12)]

    def assert_steps(self, count, *, first_amd=False, jitter=0):
        for n in range(1, count + 1):
            wait = self.cycle()
            if n < 8:
                # With A1 finished the initial AMD pause is not split into two waits.
                window = range(120, 181) if first_amd and n == 1 else range(60, 91)
                self.assertIn(wait, window, f"cycle {n}")
                self.assertEqual(self.cadence.reason, "standard")
            else:
                self.assertEqual(wait, max(20, 60 - 5 * (n // 8)) + jitter, f"cycle {n}")
                self.assertEqual(self.cadence.reason, "adaptive")
            self.assertIsNone(self.cadence.followup)

    def test_ready_amd_only_a1_can_accelerate_to_the_floor(self):
        self.assert_steps(66)
        self.assertEqual((self.client.amd_result, self.client.resize_result), ("ready", "no_capacity"))
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (0, 66))
        self.assertEqual(self.client.reads, 132)  # Fresh ETag and confirmed 1/6 after each rejection.
        self.assertEqual(self.client.resize_record.state, "idle")

    def test_finished_a1_only_amd_uses_upper_jitter_without_more_puts(self):
        self.amd_only()
        self.jitter.side_effect = lambda low, high: high
        self.assert_steps(66, first_amd=True, jitter=4)
        self.assertEqual((self.client.amd_result, self.client.resize_result), ("no_capacity", "resized"))
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (66, 0))
        self.assertEqual(self.client.reads, 1)
        self.assertIsNone(self.client.resize_record)

    def test_releasing_amd_quota_does_not_transfer_a1_speed_to_both_writes(self):
        self.client.existing_amd = False
        self.client.responses["amd"] = 400, {"code": "QuotaExceeded"}, {}
        self.assert_steps(16)
        self.assertEqual(self.client.amd_result, "quota_paused")
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (1, 16))
        number = self.client.idle_issues[hunt.AMD_SHAPE]
        self.assertEqual(self.store.api("PATCH", f"{ISSUES}/{number}", {"state": "closed"})[0], 200)
        self.client.responses["amd"] = MISS
        self.assertGreaterEqual(self.cycle(), 60)
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (2, 17))
        self.assertIsNotNone(self.cadence.followup)
        self.assertGreaterEqual(self.cycle(), 60)
        self.assertEqual(self.client.amd_result, "waiting")
        self.assertEqual([self.cycle() for _ in range(7)], [60] * 6 + [55])

    def test_a1_completion_cannot_transfer_dual_speed_to_amd(self):
        self.client.existing_amd = False
        waits = [self.cycle() for _ in range(17)]
        self.assertLess(waits[-1], 60)
        self.client.extra = [original(2, 12)]
        self.assert_steps(8)
        self.assertEqual(self.client.resize_result, "resized")
        self.assertEqual(len(self.client.updates), 17)

    def test_etag_change_requires_a_fresh_streak_and_a_new_etag(self):
        self.assert_steps(8)
        self.client.update = 412, {"code": "NoEtagMatch"}, {}
        self.assertGreaterEqual(self.cycle("retry"), 120)
        self.client.update = MISS
        self.client.etag = '"version-2"'
        self.assert_steps(7)
        self.assertLess(self.cycle(), 60)
        self.assertEqual(self.client.updates[9]["extra_headers"]["if-match"], self.client.etag)

    def test_manual_review_ends_round_and_requires_new_clean_samples(self):
        self.assert_steps(8)
        self.client.etag = "*"
        self.assertEqual(self.cycle("resize_review"), 0)
        self.assertEqual(self.cadence.reason, "review")
        self.assertEqual(len(self.client.updates), 8)
        self.clock.return_value += 3600
        self.client.etag = '"version-2"'
        self.cadence = hunt.Cadence()
        self.cadence.restore_pacing(0)
        self.assert_steps(7)
        self.assertLess(self.cycle(), 60)

    def test_ambiguous_put_blocks_resubmission_and_early_completion(self):
        self.assert_steps(8)
        self.client.update = 503, {"code": "ServiceUnavailable"}, {}
        self.assertGreaterEqual(self.cycle("pending"), 120)
        self.assertGreaterEqual(self.cycle("pending"), 120)
        self.client.extra = [original(2, 12)]
        self.assertEqual(self.cycle("resize_review"), 0)
        self.assertEqual(len(self.client.updates), 9)
        self.assertEqual(self.client.resize_record.work, "unconfirmed")
        self.assertFalse(self.store.completed)

    def test_ambiguous_amd_post_blocks_fast_retry_after_a1_finished(self):
        self.amd_only()
        self.assert_steps(8, first_amd=True)
        self.client.responses["amd"] = 500, {"code": "InternalError"}, {}
        self.assertGreaterEqual(self.cycle("pending"), 120)
        self.assertGreaterEqual(self.cycle("pending"), 120)
        self.assertIn(hunt.AMD_SHAPE, self.client.holds)
        self.assertEqual((len(self.client.launch_bodies), len(self.client.updates)), (9, 0))

    def test_review_hidden_by_amd_miss_cannot_preserve_fast_wait(self):
        self.amd_only()
        self.assert_steps(8, first_amd=True)
        self.client.extra = [original()]
        self.assertGreaterEqual(self.cycle(), 120)
        self.assertEqual(self.client.resize_result, "resize_review")
        self.client.extra = [original(2, 12)]
        self.assert_steps(7, first_amd=True)
        self.assertLess(self.cycle(), 60)
        self.assertEqual(len(self.client.updates), 0)

    def test_work_in_progress_prevents_retry_until_confirmed_failure(self):
        self.assert_steps(8)
        self.client.update = 200, {}, {"opc-work-request-id": "work"}
        self.assertGreaterEqual(self.cycle("pending"), 120)
        self.client.work = [{"id": "work", "status": "IN_PROGRESS"}]
        self.assertGreaterEqual(self.cycle("pending"), 120)
        self.client.work[0]["status"] = "FAILED"
        self.client.errors = [MISS[1]]
        self.assertGreaterEqual(self.cycle(), 60)
        self.assertEqual(self.client.resize_record.state, "idle")
        self.assertEqual(len(self.client.updates), 9)
