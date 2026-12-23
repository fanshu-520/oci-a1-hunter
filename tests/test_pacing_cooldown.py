"""Check adaptive pacing against the independent, durable VPS rate-limit gate."""

import unittest
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import hunt
from hunter.adaptive import Pacer
from hunter.local_journal import LocalJournal
from tests import test_cooldown
from tests.test_dual import waiting_for_amd


NOW = 1000 + 32 * 60
PAUSE = 4500
UNTIL = NOW + PAUSE


class PacingCooldownTest(unittest.TestCase):
    def setUp(self):
        self.vps = test_cooldown.CooldownTest()
        self.addCleanup(self.vps.doCleanups)
        self.vps.setUp()
        self.enterContext(patch.object(hunt, "STEADY_RETRY", True))
        LocalJournal.seed(self.vps.path, [self.vps.notice])
        pace = Pacer.restore(None, 1000)
        initial = pace.delay
        for n in range(32):
            pace.success("dual", 1000 + n * 60)
        self.fast = pace.delay
        self.assertLess(self.fast, initial)
        with closing(LocalJournal(self.vps.path)) as journal:
            journal.save_pacing(pace.state())

    def pacing(self, now):
        with closing(LocalJournal(self.vps.path, readonly=True)) as journal:
            return Pacer.restore(journal.load_pacing(), now)

    def throttle(self, source):
        client = waiting_for_amd()
        headers = {"Retry-After": str(PAUSE)}
        if source == "GET":
            def limited(*args, **kwargs):
                hunt.throttled(client, headers)

            with patch.object(client, "list_all", side_effect=limited) as query:
                self.vps.cycle(NOW, client)
            query.assert_called_once()
        else:
            if source == "AMD":
                client.responses["amd"] = 429, {}, headers
            else:
                client.update = 429, {}, headers
            self.vps.cycle(NOW, client)
        self.assertEqual(hunt.LAST_STATUS, "rate_limited")
        self.assertEqual(len(client.launch_bodies), int(source != "GET"))
        self.assertEqual(len(client.updates), int(source == "A1"))
        self.assertEqual(self.vps.state(), (UNTIL, 1))

    def check_resume(self, source):
        self.throttle(source)
        pace = self.pacing(NOW)
        self.assertEqual((pace.delay, pace.strikes, pace.last_limit), (self.fast + 5, 1, NOW))
        self.assertEqual(pace.freeze, UNTIL + 2 * 3600)
        for t in (NOW + 1, NOW + 3600, UNTIL - 1):
            self.vps.assert_paused(self.vps.cycle(t), UNTIL - t)
            self.assertEqual(self.vps.state(), (UNTIL, 1))
            self.assertEqual(self.pacing(t).state(), pace.state())
        fresh = self.vps.cycle(UNTIL)
        self.assertEqual(self.vps.state(), (0, 0))
        self.assertEqual(len(fresh.launch_bodies), 1)
        if source == "A1":
            self.assertEqual(fresh.reads, 1)
            self.assertFalse(fresh.updates)
            self.assertEqual(fresh.resize_record.state, "idle")
        else:
            self.assertEqual(len(fresh.updates), 1)

    def test_query_429_slows_both_targets_once(self):
        self.check_resume("GET")

    def test_amd_429_slows_both_targets_once(self):
        self.check_resume("AMD")

    def test_resize_429_slows_both_and_requires_readback(self):
        self.check_resume("A1")

    def test_pacing_save_failure_cannot_roll_back_server_deadline(self):
        def fail_save(journal, state):
            # Re-open independently to verify the primary transaction already committed.
            self.assertEqual(self.vps.state(), (UNTIL, 1))
            raise hunt.HuntError("pacing unavailable")

        with patch.object(LocalJournal, "save_pacing", autospec=True, side_effect=fail_save) as save:
            self.throttle("AMD")
        save.assert_called_once()
        self.vps.assert_paused(self.vps.cycle(NOW + 1), PAUSE - 1)
        restored = self.pacing(NOW + 1)
        self.assertEqual((restored.delay, restored.strikes), (self.fast + 5, 1))
        self.vps.assert_paused(self.vps.cycle(UNTIL - 1), 1)
        self.assertEqual(self.vps.state(), (UNTIL, 1))
        self.assertEqual(self.pacing(UNTIL - 1).state(), restored.state())

    def test_transient_first_table_failure_retries_acknowledgment_before_clearing(self):
        # This VPS started without a pacing table and never restarted during the pause.
        path = self.vps.path.with_name("first-save.db")
        LocalJournal.seed(path, [self.vps.notice])
        with (closing(LocalJournal(path)) as journal,
              patch.multiple(hunt, LOCAL=SimpleNamespace(journal=journal), DRY_RUN=False),
              patch.object(hunt.time, "time", return_value=NOW) as clock):
            cadence = hunt.Cadence()
            cadence.restore_pacing(0)
            client = SimpleNamespace(retry_after=PAUSE, retry_until=0, inventory_ok=False)
            with patch.object(journal, "save_pacing", side_effect=hunt.HuntError("offline")):
                self.assertEqual(cadence.local_wait(client, "rate_limited", 5000), PAUSE)
            self.assertEqual(journal.cooldown(), (UNTIL, 1))
            self.assertIsNone(journal.load_pacing())
            clock.return_value = UNTIL
            client.retry_after, client.inventory_ok = 0, True
            cadence.local_wait(client, "retry", 500)
            self.assertEqual(journal.cooldown(), (0, 0))
            self.assertFalse(cadence.pacing_ok)
            restored = Pacer.restore(journal.load_pacing(), UNTIL)
            self.assertEqual((restored.delay, restored.freeze), (60, UNTIL + 7200))

    def test_pacing_load_failure_keeps_deadline_and_next_exponential_step(self):
        self.throttle("GET")
        with patch.object(LocalJournal, "load_pacing", side_effect=hunt.HuntError("pacing unavailable")) as load:
            self.vps.assert_paused(self.vps.cycle(NOW + 20), PAUSE - 20)
        load.assert_called_once()
        self.assertEqual(self.vps.state(), (UNTIL, 1))
        client = waiting_for_amd()
        client.responses["amd"] = 429, {}, {"Retry-After": "10"}
        self.vps.cycle(UNTIL, client)
        self.assertEqual(self.vps.state(), (UNTIL + 240, 2))
        slower = self.pacing(UNTIL)
        self.assertEqual((slower.delay, slower.strikes), (self.fast + 15, 2))
        self.assertEqual(slower.freeze, UNTIL + 240 + 6 * 3600)
        self.vps.assert_paused(self.vps.cycle(UNTIL + 239), 1)
        self.assertEqual(self.vps.state(), (UNTIL + 240, 2))
        self.assertEqual(self.pacing(UNTIL + 239).state(), slower.state())

    def test_transient_write_failure_keeps_slow_guard_and_counts_each_new_limit(self):
        for start, final in ((20, 45), (85, 115), (115, 115)):
            with self.subTest(start=start), closing(LocalJournal(self.vps.path)) as journal:
                pace = Pacer(kind=1, delay=start, updated=NOW)
                if start > 60:
                    pace.strikes = 2
                    pace.last_limit = NOW - 120
                    pace.last_until = NOW
                    pace.freeze = NOW + 21600
                journal.save_pacing(pace.state())
                client = SimpleNamespace(retry_after=120, retry_until=0, inventory_ok=True,
                                         holds={}, pending=set(), resize_problem=False,
                                         amd_result="no_capacity", resize_result="no_capacity",
                                         idle_issues={hunt.AMD_SHAPE: 4},
                                         resize_record=SimpleNamespace(state="idle"))
                with (patch.multiple(hunt, LOCAL=SimpleNamespace(journal=journal), DRY_RUN=False),
                      patch.object(hunt.time, "time", return_value=NOW) as clock):
                    cadence = hunt.Cadence(pacer=pace)
                    for n, wait in enumerate((120, 240, 480), 1):
                        trap = (patch.object(journal, "save_pacing", side_effect=hunt.HuntError("offline"))
                                if n == 1 else nullcontext())
                        with trap:
                            self.assertEqual(cadence.local_wait(client, "rate_limited", 3000), wait)
                        clock.return_value += wait
                    self.assertFalse(cadence.pacing_ok)
                    client.retry_after = 0
                    for _ in range(10):
                        self.assertGreaterEqual(cadence.local_wait(client, "no_capacity", 3000),
                                                120 if start > 60 else 60)
                    saved = Pacer.restore(journal.load_pacing(), clock.return_value)
                    self.assertEqual((saved.delay, saved.strikes), (final, 3))
                    self.assertEqual(journal.cooldown(), (0, 0))

    def check_repeated_recovery(self, *, interrupt_create):
        # Start low enough to observe all three retreats before reaching the cap.
        prior = self.pacing(NOW)
        for _ in range(32):
            prior.success("dual", NOW)
        self.assertEqual(prior.delay, 20)
        with closing(LocalJournal(self.vps.path)) as journal:
            journal.save_pacing(prior.state())
        self.throttle("GET")
        previous = self.pacing(NOW)
        self.assertEqual((previous.delay, previous.strikes), (25, 1))
        deadline = UNTIL
        for count, offset, wait, delay, hours, failure in (
                (2, 0.25, 240, 35, 6, hunt.HuntError("pacing unavailable")),
                (3, 0.50, 480, 45, 12, InterruptedError("interrupted before pacing commit"))):
            now = deadline + offset
            deadline = now + wait
            self.assertGreater(previous.freeze, deadline)
            client = waiting_for_amd()
            if count == 3 and not interrupt_create:
                client.list_all = lambda *args, **kwargs: hunt.throttled(client, {})
            else:
                client.responses["amd"] = 429, {}, {}
            trap = self.assertRaises(InterruptedError) if isinstance(failure, InterruptedError) else nullcontext()
            with patch.object(LocalJournal, "save_pacing", side_effect=failure) as save, trap:
                self.vps.cycle(now, client)
            save.assert_called_once()
            self.assertEqual(len(client.launch_bodies), int(count == 2 or interrupt_create))
            self.assertEqual(self.vps.state(), (deadline, count))
            self.assertEqual(self.pacing(now).state(), previous.state())

            self.vps.assert_paused(self.vps.cycle(now + 1.5), wait - 1)
            restored = self.pacing(now + 1.5)
            self.assertEqual((restored.delay, restored.strikes), (delay, count))
            self.assertEqual(restored.last_until, int(deadline))
            self.assertGreaterEqual(restored.freeze, int(deadline) + hours * 3600)
            # The integer marker cannot release the real fractional SQLite deadline early.
            self.vps.assert_paused(self.vps.cycle(int(deadline)), 1)
            self.assertEqual(self.vps.state(), (deadline, count))
            self.assertEqual(self.pacing(int(deadline)).state(), restored.state())
            previous = restored
        recovered = self.vps.cycle(deadline)
        self.assertEqual(self.vps.state(), (0, 0))
        if interrupt_create:
            # The transport commits backoff before the caller can release the AMD hold.
            self.assertEqual(hunt.LAST_STATUS, "pending")
            self.assertIn(hunt.AMD_SHAPE, recovered.holds)
            self.assertFalse(recovered.launch_bodies or recovered.updates)
        else:
            self.assertEqual(len(recovered.launch_bodies), 1)

    def test_recover_second_and_third_pause_once_inside_earlier_freeze(self):
        self.check_repeated_recovery(interrupt_create=True)

    def test_recover_after_interrupted_query_with_no_pending_write(self):
        self.check_repeated_recovery(interrupt_create=False)

    def test_restart_distinguishes_active_freeze_from_recent_pressure(self):
        prior = self.pacing(NOW)
        prior.limited(NOW, 6 * 3600)
        # More than six hours since the 429, so only the freeze and its grace period apply.
        for offset, extra, strikes in ((-1, 10, 2), (0, 5, 2), (3599, 5, 2), (3600, 5, 1)):
            with self.subTest(offset=offset):
                self.vps.path = self.vps.path.with_name(f"offset-{offset}.db")
                LocalJournal.seed(self.vps.path, [self.vps.notice])
                with closing(LocalJournal(self.vps.path)) as journal:
                    journal.save_pacing(prior.state())
                now = prior.freeze + offset
                client = waiting_for_amd()
                client.responses["amd"] = 429, {}, {}
                self.vps.cycle(now, client)
                # This is the first consecutive HTTP limit, even if the pacer remembers earlier pressure.
                self.assertEqual(self.vps.state(), (now + 120, 1))
                pace = self.pacing(now)
                self.assertEqual((pace.delay, pace.strikes), (prior.delay + extra, strikes))
                self.assertEqual(pace.freeze, now + 120 + (6 if strikes == 2 else 2) * 3600)
