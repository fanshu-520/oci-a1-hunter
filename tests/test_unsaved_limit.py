"""Exercise an unwritable primary pause with the real scheduler and no real sleep."""

import io
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import hunt
from hunter.local_journal import LocalJournal
from tests import test_cooldown
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd


class UnstoredLimitTest(unittest.TestCase):
    def setUp(self):
        self.session = test_cooldown.CooldownTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.log = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(hunt, "STEADY_RETRY", True))

    def simulate(self, method, status, failures, *, seconds=4500, jumped=0,
                 committed=False, lost_writer=False, broken_diagnostic=False, prior=0, readonly=False):
        LocalJournal.seed(self.session.path, [self.session.notice])
        cloud = waiting_for_amd()
        client = hunt.OciClient(make_cfg(), Path("unused"))
        self.start = self.wall = 1000.5
        self.tick = 0
        self.waits, self.attempts = [], []
        self.claims = 0
        body = io.BytesIO(b'{"code":"OutOfHostCapacity"}')
        response = HTTPError("unused", status, "pause", {"Retry-After": str(seconds)}, body)
        requests = []

        def request(verb, *args, **kwargs):
            requests.append((verb, self.tick))
            if verb == method:
                return send(verb, *args, **kwargs)
            return cloud.request(verb, *args, **kwargs)

        def sleep(delay):
            self.assertGreater(delay, 0)
            if not self.attempts:
                self.assertEqual(delay, hunt.TARGET_GAP_SECONDS)
                return
            self.assertTrue(body.closed)
            self.assertLessEqual(delay, 60)
            self.assertEqual([m for m, _ in requests].count(method), 1)
            if not self.waits:
                self.wall += jumped
            self.waits.append(delay)
            self.tick += delay
            self.wall += delay
            self.assertLessEqual(len(self.waits), 1000, "backoff loop did not progress")

        def claim():
            self.claims += 1
            if lost_writer and len(self.attempts) >= 2:
                raise hunt.HuntError("writer unavailable")

        with closing(LocalJournal(self.session.path)) as journal:
            original = journal.set_cooldown
            if prior:
                original(self.start - 1, prior)
            runtime = SimpleNamespace(journal=journal, database=self.session.path,
                                      check_writer=claim, observe_resize=lambda record: None)

            def persist(until, count):
                self.attempts.append((until, count))
                if len(self.attempts) <= failures:
                    if readonly:
                        journal.db.execute("PRAGMA query_only=ON")
                        try:
                            return original(until, count)
                        finally:
                            journal.db.execute("PRAGMA query_only=OFF")
                    if committed:
                        original(until, count)
                    raise hunt.HuntError("private diagnostic")
                original(until, count)

            def fail_finish(*args):
                raise OSError("diagnostics inaccessible")

            send = client.request
            with (patch.object(client, "_sign", return_value="unused"),
                  patch.object(client, "list_all", side_effect=cloud.list_all),
                  patch.object(client, "request", side_effect=request),
                  patch.object(client.opener, "open", side_effect=response) as opened,
                  patch.object(journal, "set_cooldown", side_effect=persist),
                  patch.multiple(hunt, LOCAL=runtime, DRY_RUN=False, LOOP_MINUTES=0),
                  patch.multiple(hunt.time, time=lambda: self.wall, monotonic=lambda: self.tick, sleep=sleep),
                  patch.object(hunt, "OciClient", return_value=client),
                  patch.object(hunt, "finish", new=fail_finish if broken_diagnostic else hunt.finish)):
                if failures >= 2:
                    with self.assertRaises(OSError if broken_diagnostic else hunt.HuntError):
                        hunt.run_round(make_cfg(), None)
                else:
                    hunt.run_round(make_cfg(), None)
            opened.assert_called_once()
            self.assertTrue(body.closed)
            self.assertEqual(self.attempts[0], self.attempts[1])
            self.assertTrue(all(n == prior + 1 for _, n in self.attempts))
            self.assertNotIn("private diagnostic", self.log.getvalue())
            self.assertTrue(all(tick == 0 for _, tick in requests))

    def test_first_failure_retries_same_decision_before_releasing_a_verified_write(self):
        for method in ("GET", "POST", "PUT"):
            for status in (429, 503):
                for committed in (False, True):
                    with self.subTest(method=method, status=status, committed=committed):
                        self.session.path = self.session.path.with_name(f"{method}-{status}-{committed}.db")
                        self.simulate(method, status, 1, committed=committed)
                        self.assertEqual(self.waits, [])
                        self.assertEqual(self.attempts, [(5500.5, 1)] * 2)
                        self.assertEqual(self.session.state(), (5500.5, 1))
                        self.session.assert_paused(self.session.cycle(5500), 1)
                        fresh = self.session.cycle(5500.5)
                        self.assertTrue(fresh.launch_bodies)
                        self.assertEqual(len(fresh.updates), int(method != "PUT"))

    def test_recovery_after_two_failures_preserves_both_targets_on_restart(self):
        for method in ("GET", "POST", "PUT"):
            for status in (429, 503):
                with self.subTest(method=method, status=status):
                    self.session.path = self.session.path.with_name(f"{method}-{status}.db")
                    self.simulate(method, status, 2)
                    self.assertEqual(self.waits, [60])
                    self.assertEqual(self.session.state(), (5500.5, 1))
                    self.session.assert_paused(self.session.cycle(1120.5), 4380)
                    self.session.assert_paused(self.session.cycle(5500), 1)
                    fresh = self.session.cycle(5500.5)
                    self.assertEqual(len(fresh.launch_bodies), int(method != "POST"))
                    self.assertEqual(len(fresh.updates), int(method == "GET"))
                    if method == "POST":
                        self.assertIn(hunt.AMD_SHAPE, fresh.holds)
                    if method == "PUT":
                        self.assertEqual(fresh.resize_record.work, "unconfirmed")

    def test_four_hour_pause_survives_continuous_failure_without_new_requests(self):
        self.simulate("GET", 503, 1000, seconds=14401)
        self.assertEqual(self.tick, 14401)
        self.assertEqual(self.waits, [60] * 240 + [1])
        self.assertEqual(self.session.state(), (0, 0))
        self.assertIn("15401.500", self.log.getvalue())
        fresh = self.session.cycle(self.wall)
        self.assertTrue(fresh.launch_bodies and fresh.updates)

    def test_forward_wall_clock_jump_extends_saved_deadline_to_cover_full_delay(self):
        self.simulate("GET", 429, 2, jumped=7000)
        self.assertEqual(self.session.state(), (12500.5, 1))
        self.session.assert_paused(self.session.cycle(12500), 1)

    def test_lost_writer_cannot_claim_a_durable_recovery(self):
        self.simulate("GET", 503, 2, seconds=125, lost_writer=True)
        self.assertEqual(self.waits, [60, 60, 5])
        self.assertEqual(len(self.attempts), 2)
        self.assertEqual(self.session.state(), (0, 0))

    def test_diagnostic_exception_still_waits_out_the_missing_deadline(self):
        self.simulate("GET", 429, 1000, seconds=121, broken_diagnostic=True)
        self.assertEqual(self.tick, 121)

    def test_real_sqlite_write_failure_preserves_exponential_backoff_once(self):
        self.simulate("GET", 429, 2, seconds=5, prior=2, readonly=True)
        self.assertEqual(self.waits, [60])
        self.assertEqual(self.attempts, [(1480.5, 3)] * 3)
        self.assertEqual(self.session.state(), (1480.5, 3))
        self.session.assert_paused(self.session.cycle(1480), 1)
        with closing(LocalJournal(self.session.path, readonly=True)) as journal:
            saved = journal.load_pacing()
            self.assertEqual(saved["strikes"], 3)
            self.assertGreaterEqual(saved["freeze"], 1480 + 12 * 3600)

    def test_extreme_retry_after_still_only_sleeps_in_bounded_pieces(self):
        self.simulate("GET", 429, 2, seconds=10**15)
        self.assertEqual(self.waits, [60])
        self.assertGreater(self.session.state()[0], 10**11)
        self.assertEqual(self.session.state()[1], 1)
