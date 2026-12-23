"""A VPS restart must preserve a 429 deadline and any unconfirmed write."""

import http.client
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import hunt
from hunter.local_journal import LocalJournal
from tests import test_cooldown
from tests.fakes import make_cfg
from tests.test_dual import waiting_for_amd
from tests.test_resize import Cloud, original


def limited(method, *, work=False, seconds=4500):
    cloud = waiting_for_amd()
    headers = {"Retry-After": str(seconds)}
    if work:
        headers["opc-work-request-id"] = "pending-work"
    response = 429, {"code": "TooManyRequests"}, headers
    if method == "POST":
        cloud.responses["amd"] = response
    else:
        cloud.update = response
    return cloud


class EarlyCooldownTest(unittest.TestCase):
    def setUp(self):
        self.session = test_cooldown.CooldownTest()
        self.addCleanup(self.session.doCleanups)
        self.session.setUp()
        self.enterContext(redirect_stdout(io.StringIO()))
        LocalJournal.seed(self.session.path, [self.session.notice])

    def interrupt(self, method, marker=None, *, work=False):
        api = LocalJournal.api
        before_write = []

        def observe(journal, verb, path, body=None):
            if verb == "PATCH" and marker and marker in body.get("body", ""):
                # A separate SQLite connection must see the committed deadline.
                before_write.append(self.session.state())
            return api(journal, verb, path, body)

        with (patch.object(LocalJournal, "api", observe),
              patch.object(hunt, "finish", side_effect=InterruptedError),
              self.assertRaises(InterruptedError)):
            self.session.cycle(1000, limited(method, work=work))
        if marker:
            self.assertEqual(before_write, [(5500, 1)])
        self.assertEqual(self.session.state(), (5500, 1))
        self.session.assert_paused(self.session.cycle(1120), 4380)
        self.session.assert_paused(self.session.cycle(5499), 1)
        self.assertEqual(self.session.state(), (5500, 1))
        return self.session.cycle(5500)

    def test_amd_deadline_precedes_release(self):
        fresh = self.interrupt("POST", hunt.idle_marker(hunt.AMD_SHAPE))
        self.assertEqual(len(fresh.launch_bodies), 1)

    def test_amd_with_work_id_preserves_hold(self):
        fresh = self.interrupt("POST", work=True)
        self.assertIn(hunt.AMD_SHAPE, fresh.holds)
        self.assertFalse(fresh.launch_bodies or fresh.updates)

    def test_a1_deadline_precedes_rejection_and_readback(self):
        fresh = self.interrupt("PUT", ":rejected:")
        self.assertEqual((fresh.reads, fresh.resize_record.state), (1, "idle"))
        self.assertFalse(fresh.updates)
        self.assertEqual(len(self.session.cycle(5620).updates), 1)

    def test_a1_deadline_precedes_work_record(self):
        digest = hunt.resize.digest("pending-work")
        fresh = self.interrupt("PUT", digest, work=True)
        self.assertEqual((fresh.resize_record.state, fresh.resize_record.work), ("pending", digest))
        self.assertFalse(fresh.updates)

    def test_transport_commits_before_reading_response_body(self):
        client = hunt.OciClient(make_cfg(), Path("unused"))
        body = io.BytesIO()
        response = HTTPError("unused", 429, "limited", {"Retry-After": "4500"}, body)
        before_read = []

        def read():
            before_read.append(self.session.state())
            return b"{}"

        with (patch.object(client, "_sign", return_value="unused"),
              patch.object(client, "list_all", side_effect=waiting_for_amd().list_all),
              patch.object(client.opener, "open", side_effect=response) as send,
              patch.object(body, "read", side_effect=read)):
            self.session.cycle(1000, client)
        send.assert_called_once()
        self.assertEqual(before_read, [(5500, 1)])
        self.assertEqual(self.session.state(), (5500, 1))

    def test_scheduler_counts_each_response_once(self):
        self.session.cycle(1000, limited("POST"))
        self.assertEqual(self.session.state(), (5500, 1))
        self.session.cycle(5500, limited("PUT", work=True, seconds=10))
        self.assertEqual(self.session.state(), (5740, 2))
        self.session.assert_paused(self.session.cycle(5739), 1)
        self.assertEqual(self.session.state(), (5740, 2))

    def test_new_and_resumed_deadlines_match_sqlite_across_restarts(self):
        def cycle(now, code, wait=0):
            client = hunt.OciClient(make_cfg(), Path("unused"))
            body = io.BytesIO()
            headers = {"Retry-After": str(wait)} if wait else {}
            error = HTTPError("unused", code, "private", headers, body)
            with (redirect_stdout(io.StringIO()) as log,
                  patch("hunter.summary.time", return_value=now) as wall,
                  patch.object(client, "_sign", return_value="unused"),
                  patch.object(client.opener, "open", side_effect=error) as send,
                  patch.object(body, "read", side_effect=lambda: slow_read(wall))):
                self.session.cycle(now, client)
            self.assertEqual(send.call_count, int(bool(code)))
            return next(json.loads(line) for line in log.getvalue().splitlines() if line.startswith("{"))

        def slow_read(wall):
            wall.return_value += 0.875  # The deadline has already committed before the body arrives.
            return b"{}"

        first = 1000.125125
        hit = cycle(first, 429, 4500)
        deadline, _ = self.session.state()
        self.assertEqual(deadline, first + 4500)
        self.assertEqual(hit["first_request_unix"], first)
        self.assertEqual(hit["retry_until_unix"], deadline)
        self.assertNotIn("checked_until_unix", hit)
        self.assertEqual(hit["backoff"], {"source": "query", "http": 429})
        for now in (first + 2, first + 3000, deadline - .000125):
            paused = cycle(now, 0)
            self.assertIsNone(paused["first_request_unix"])
            self.assertEqual(paused["checked_until_unix"], deadline)
            self.assertEqual(paused["retry_until_unix"], deadline)
            self.assertNotIn("backoff", paused)
        again = cycle(deadline + .000125, 503, 86400)
        self.assertEqual(again["checked_until_unix"], deadline)
        self.assertEqual(again["first_request_unix"], deadline + .000125)
        self.assertEqual(again["retry_until_unix"], self.session.state()[0])
        self.assertEqual(again["backoff"], {"source": "query", "http": 503})
        self.assertEqual(again["requests"]["query"]["http_429"], 0)
        plain = cycle(again["retry_until_unix"], 503)
        self.assertEqual(plain["first_request_unix"], plain["checked_until_unix"])
        self.assertNotIn("retry_until_unix", plain)
        self.assertNotIn("backoff", plain)

    def put_response(self, raw):
        # Real http.client accepts EOF between header lines without reporting a defect.
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(raw)
        response = http.client.HTTPResponse(sock)
        response.begin()
        client = hunt.OciClient(make_cfg(), Path("unused"))
        cloud, put = Cloud(), client.request

        def route(method, *args, **kwargs):
            return (put if method == "PUT" else cloud.request)(method, *args, **kwargs)

        with (patch.object(client, "_sign", return_value="unused"),
              patch.object(client, "list_all", side_effect=cloud.list_all),
              patch.object(client, "request", side_effect=route),
              patch.object(client.opener, "open", return_value=response) as send):
            if response.status == 429:
                send.side_effect = HTTPError("unused", 429, "limited", response.headers, response)
            self.session.cycle(1000, client)
        send.assert_called_once()
        return client.resize_record

    def check_unconfirmed(self, record, resume):
        self.assertEqual((record.state, record.work), ("pending", "unconfirmed"))
        # A mistaken rejection would release the hold on the first 1/6 read and retry on the next.
        for offset, instance in ((0, original()), (120, original()), (240, original(2, 12))):
            fresh = Cloud(instance)
            fresh.work = [{"id": "pending-work", "status": "IN_PROGRESS"}]
            self.session.cycle(resume + offset, fresh)
            self.assertFalse(fresh.updates)
            self.assertEqual(fresh.resize_record, record)
        self.assertEqual(hunt.LAST_STATUS, "resize_review")

    def test_eof_in_429_headers_preserves_deadline_and_prevents_replay(self):
        record = self.put_response(b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 4500\r\n")
        self.assertEqual(self.session.state(), (5500, 1))
        self.session.assert_paused(self.session.cycle(5499), 1)
        self.check_unconfirmed(record, 5500)

    def test_eof_in_200_headers_prevents_early_completion(self):
        record = self.put_response(b"HTTP/1.1 200 OK\r\nConnection: close\r\n")
        self.check_unconfirmed(record, 1120)

    def test_framed_empty_acceptance_can_finish_after_reboot(self):
        record = self.put_response(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual((record.state, record.work), ("pending", "-"))
        fresh = self.session.cycle(1120, Cloud(original(2, 12)))
        self.assertFalse(fresh.updates)
        self.assertEqual(hunt.LAST_STATUS, "resized")
