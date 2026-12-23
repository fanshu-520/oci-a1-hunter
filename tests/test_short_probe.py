"""Offline tests of the opt-in, memory-only VPS delay experiment."""

import os
import unittest
from dataclasses import replace
from unittest.mock import patch

import hunt
import vps
from hunter import summary
from tests import test_adaptive_round
from tests.test_dual import waiting_for_amd
from tests.test_resize import original


class ShortProbeTest(unittest.TestCase):
    def setUp(self):
        self.round = test_adaptive_round.AdaptiveRoundTest()
        self.addCleanup(self.round.doCleanups)
        self.round.setUp()
        self.enterContext(patch.dict(os.environ, HUNT_PROBE_15="true"))
        self.enterContext(patch.object(hunt, "PROBE_BLOCKED", False))
        self.pacer = self.round.live_writer()
        self.runtime = self.round.runtime
        self.cfg = replace(self.round.cfg, availability_domain="original-ad")
        self.enterContext(patch.multiple(summary, time=lambda: self.round.now,
                                          monotonic=lambda: self.round.now))
        self.enterContext(patch.object(hunt.time, "sleep", new=self.sleep))
        self.events = []

    def sleep(self, seconds):
        p = self.runtime.probe
        if seconds != 5 and p:
            self.events.append((seconds, p.pairs, p.seconds, p.handoffs))
        self.round.now += seconds

    @staticmethod
    def cloud(*_):
        client = waiting_for_amd()
        client.update = 500, {"code": "OutOfHostCapacity"}, {}
        request, listing = client.request, client.list_all

        def read(host, path, *args, **kw):
            client.summary.start_request()
            data = listing(host, path, *args, **kw)
            client.summary.observe("GET", path, 200, data)
            return data

        def trace(method, host, path, **kw):
            client.summary.start_request()
            status, data, headers = request(method, host, path, **kw)
            client.summary.observe(method, path, status, data, shape=(kw.get("body") or {}).get("shape", ""))
            return status, data, headers

        client.request, client.list_all = trace, read
        return client

    def test_four_complete_rounds_keep_original_split_and_last_wait_and_only_save_v1(self):
        with patch.object(hunt, "OciClient", new=self.cloud):
            for number in range(1, 5):
                self.events.clear()
                self.assertEqual(hunt.run_round(self.cfg, None), 0)
                waits = [row[0] for row in self.events]
                self.assertEqual(waits[:2], [60, 60])
                self.assertEqual(waits[-1], 20)
                self.assertIsNotNone(self.runtime.previous_round)
                self.assertIn(15, waits)
                if number == 1:
                    # No credit for the two standard split waits or their extra A1 PUT.
                    self.assertEqual(self.events[waits.index(15)], (15, 16, 400, 0))
                saved = self.runtime.journal.load_pacing()
                self.assertEqual((saved["version"], saved["delay"], saved.keys()), (1, 20, self.pacer.state().keys()))

    def cycle(self):
        client = self.cloud()
        client.hourly = hunt.HourlyProfile("")
        client.summary = summary.Summary(readonly=True)
        client.summary.file = object()  # Collect events without writing telemetry.
        cadence = hunt.Cadence(pacer=self.pacer, amd_misses=8)
        hunt.run(client, self.cfg)
        self.assertEqual(cadence.local_wait(client, hunt.LAST_STATUS, 1000), 20)
        return client, cadence

    def eligible(self):
        p = self.runtime.probe
        self.assertEqual(p.plan(self.cfg, *self.cycle(), None, 9, 20, 1000), 20)
        hunt.sleep_interval(20)
        client, cadence = self.cycle()
        p.started = p.tick = self.round.now - 400
        p.pairs, p.seconds, p.handoffs = 15, 375, 0
        return p, client, cadence

    def test_all_thresholds_and_original_jitter(self):
        original, client, cadence = self.eligible()
        for changes, remaining, normal, expected in (
                ({"pairs": 14}, 100, 20, 20), ({"seconds": 374.99}, 100, 20, 20),
                ({"started": original.started + 1}, 100, 20, 20), ({"tick": original.tick + 1}, 100, 20, 20),
                ({"waited": 15}, 100, 20, 20), ({}, 59, 20, 20),
                *[({}, 100, base, base - 5) for base in range(20, 25)]):
            with self.subTest(changes=changes, remaining=remaining, normal=normal):
                p = replace(original, proof=replace(original.proof), **changes)
                self.runtime.probe = p
                self.assertEqual(p.plan(self.cfg, client, replace(cadence), None, 8, normal, remaining), expected)
                self.assertEqual(self.runtime.journal.load_pacing()["delay"], 20)

    def test_transport_evidence_must_match_real_reads_writes_names_and_spacing(self):
        p, client, cadence = self.eligible()
        rows = client.summary.samples
        self.assertTrue(p.confirmed(client, False))
        for bad in ([], rows[:-1], rows[1:], rows + rows[-1:], rows[:6] + rows[7:],
                    [("query", None, 404, *rows[0][3:])] + rows[1:],
                    rows[:6] + [("amd_create", "A1", *rows[6][2:])] + rows[7:],
                    rows[:6] + [(*rows[6][:-1], 100)] + rows[7:]):
            with patch.object(client.summary, "samples", bad):
                self.assertFalse(p.confirmed(client, False))
        with patch.object(hunt.time, "time", return_value=self.round.now + 8):
            self.assertFalse(p.confirmed(client, False))  # A stalled gap is not service time.
        client.summary.targets["AMD"].capacity = 0
        self.assertEqual(p.plan(self.cfg, client, cadence, None, 8, 20, 1000), 20)
        self.assertIsNone(self.runtime.probe)

    def test_early_wakeup_or_late_verification_rejects_the_trial(self):
        p, client, cadence = self.eligible()
        with patch.object(hunt.time, "sleep", return_value=None):
            hunt.sleep_interval(20)
        self.assertIsNone(self.runtime.probe)
        self.runtime.probe = p
        self.round.now += 40
        self.assertEqual(p.plan(self.cfg, client, cadence, None, 8, 20, 1000), 20)
        self.assertIsNone(self.runtime.probe)

    def test_off_by_default_and_no_inheritance_across_restarts(self):
        self.eligible()
        r = self.runtime
        for switch in ("", "false", "1", "TRUE", "true"):
            with patch.dict(os.environ, HUNT_PROBE_15=switch):
                trial = vps.Runtime(r.journal, r.lock, r.database, r.host_digest).probe
                self.assertEqual(trial, hunt.ShortProbe() if switch == "true" else None)

    def test_429_or_service_pause_keeps_shared_deadline_and_disables_future_trials(self):
        _, client, cadence = self.eligible()
        client.on_throttle = cadence.record_limit
        hunt.note_throttle(client, {"Retry-After": "500"})
        self.assertEqual(cadence.local_wait(client, "rate_limited", 1000), 500)
        r = self.runtime
        self.assertEqual(r.journal.cooldown(), (self.round.now + 500, 1))
        self.assertEqual(r.journal.load_pacing()["delay"], 25)
        self.assertIsNone(r.probe)
        self.assertIsNone(vps.Runtime(r.journal, r.lock, r.database, r.host_digest).probe)

    def test_stale_pressure_blocks_reentry_even_if_restore_forgets_the_tier(self):
        saved = hunt.Pacer()
        saved.limited(self.round.now - 86401, 120)
        self.runtime.journal.save_pacing(saved.state())
        cadence = hunt.Cadence()
        cadence.restore_pacing(0)
        self.assertEqual(cadence.pacer.strikes, 0)
        self.assertTrue(hunt.PROBE_BLOCKED)
        self.assertIsNone(self.runtime.probe)

    def test_proxy_change_clock_drift_and_records_loss_cancel_the_probe(self):
        p, client, cadence = self.eligible()
        with patch.dict(os.environ, HTTPS_PROXY="offline-only"):
            self.assertNotIn(b"offline-only", p.environment())
            self.assertNotIn("offline-only", repr(p))
            self.assertEqual(p.plan(self.cfg, client, cadence, None, 8, 20, 1000), 20)
            self.assertIsNone(self.runtime.probe)
        for obj, name, value in ((self.runtime, "session", object()), (client, "records_ok", False),
                                 (client, "pending", {hunt.AMD_SHAPE}), (p, "tick", p.tick + 1)):
            self.runtime.probe = p
            with self.subTest(name=name), patch.object(obj, name, value):
                self.assertEqual(p.plan(self.cfg, client, cadence, None, 8, 20, 1000), 20)
                self.assertIsNone(self.runtime.probe)

    def test_unusual_initial_inventory_or_network_only_stops_experiment(self):
        for cfg, arm in ((self.cfg, original(2, 12)), (self.cfg, original(state="STOPPED")),
                         (self.cfg, original() | {"compartmentId": "other"}),
                         (self.cfg, original() | {"availabilityDomain": None}),
                         (replace(self.cfg, subnet_ocid="explicit"), original())):
            self.runtime.probe = hunt.ShortProbe()
            hunt.ShortProbe.observe_inventory(cfg, [arm])
            self.assertIsNone(self.runtime.probe)

    def test_local_records_lock_and_diagnostic_delay_are_checked_again_before_sleep(self):
        p, client, cadence = self.eligible()
        self.assertEqual(p.plan(self.cfg, client, cadence, None, 8, 20, 1000), 15)
        p.proof.due = p.proof.tick = self.round.now
        self.assertEqual(p.after_summary(cadence, 15, 20, 900, set()), 15)
        for target, attr, value in ((self.runtime, "session", object()), (self.round, "now", self.round.now + 3)):
            self.runtime.probe = p
            with patch.object(target, attr, value):
                self.assertEqual(p.after_summary(cadence, 15, 20, 900, set()), 20)
                self.assertIsNone(self.runtime.probe)
        db = self.runtime.journal.db
        for sql in ("UPDATE issues SET state='closed' WHERE number=4",
                    "UPDATE issues SET body=replace(body, ':idle:', ':pending:') WHERE number=5"):
            self.runtime.probe = p
            db.execute(sql)
            self.assertEqual(p.after_summary(cadence, 15, 20, 900, set()), 20)
            self.assertIsNone(self.runtime.probe)
            db.rollback()

    def test_hourly_refresh_cannot_mask_an_unexpected_pressure_record(self):
        self.eligible()
        self.round.now += 3600
        saved = hunt.Pacer()
        saved.limited(self.round.now - 180, 120)
        self.runtime.journal.save_pacing(saved.state())
        self.cycle()
        self.assertIsNone(self.runtime.probe)
        self.assertTrue(hunt.PROBE_BLOCKED)
