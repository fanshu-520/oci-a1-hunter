"""Read real HTTP headers and bodies from memory, without contacting OCI."""

import http.client
import io
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from hunter import oci, resize
from hunter.local_journal import LocalJournal
from hunter.summary import Summary
from tests import test_cooldown, test_resize
from tests.fakes import make_cfg


def response(status, body, fields=b"", *, undecoded=False):
    wire = f"HTTP/1.1 {status} Result\r\n".encode() + fields + b"\r\n" + body
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(wire)
    result = http.client.HTTPResponse(sock)
    result.begin()
    if undecoded:  # Simulate affected http.client versions even if a later version trims OWS.
        result.chunked = False
    if status >= 400:
        return HTTPError("unused", status, "private", result.headers, result)
    return result


class TransportIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.client = oci.OciClient(make_cfg(), Path("unused"))
        self.client.summary = Summary()
        self.enterContext(patch.object(self.client, "_sign", return_value="unused"))
        self.open = self.enterContext(patch.object(self.client.opener, "open"))
        self.enterContext(patch.object(oci, "RETRY_SECONDS", 120))

    def test_duplicate_json_fields_cannot_release_a_pending_write(self):
        session = test_resize.ResizeTest()
        self.addCleanup(session.doCleanups)
        session.setUp()
        for method in ("POST", "PUT"):
            for status, body in ((500, b'{"code":"QuotaExceeded","code":"OutOfHostCapacity"}'),
                                 (400, b'{"message":"private","mess\\u0061ge":"Out of host capacity"}'),
                                 (200, b'{"id":"abc","other":{"key":1,"key":1}}')):
                with self.subTest(method=method, status=status), patch.dict(session.issues):
                    self.open.side_effect = [response(status, body)]
                    first = test_resize.Cloud()
                    first.existing_amd = method == "PUT"
                    simulated = first.request

                    def route(verb, *args, **kwargs):
                        return (self.client.request if verb == method else simulated)(verb, *args, **kwargs)

                    with patch.object(first, "request", side_effect=route):
                        session.check("pending", first)
                    restarted = test_resize.Cloud()
                    restarted.existing_amd = first.existing_amd
                    session.check("pending", restarted)
                    self.assertFalse(restarted.launch_bodies or restarted.updates)
        self.assertEqual(self.open.call_count, 6)
        self.assertFalse(any(t.capacity for t in self.client.summary.targets.values()))
        self.assertEqual(oci.parse_json(b'{"a":1,"a":2}'), {"a": 2})  # GitHub compatibility

    def test_instance_details_conflict_with_rejection_but_do_not_override_work_headers(self):
        errors = (
            (500, "OutOfHostCapacity", "id"), (400, "QuotaExceeded", "instanceId"),
            (412, "IncorrectState", "lifecycleState"), (403, "NotAuthorized", "workRequestId"),
            (409, "OutOfCapacity", "opcWorkRequestId"), (429, "TooManyRequests", "opc-work-request-id"),
            (503, "OutOfHostCapacity", "id"),
        )
        for method, path in (("POST", "/20160918/instances"), ("PUT", "/20160918/instances/test")):
            for status, code, field in errors:
                with self.subTest(method=method, status=status):
                    value = "PROVISIONING" if field == "lifecycleState" else "resource-id"
                    body = json.dumps({"code": code, field: value}).encode()
                    self.open.side_effect = [
                        response(status, body), response(status, body, b"Opc-Work-Request-Id: work\r\n"),
                    ]
                    with self.assertRaises(oci.HuntError):
                        self.client.request(method, "example.invalid", path)
                    observed, _, headers = self.client.request(method, "example.invalid", path)
                    self.assertEqual((observed, headers["Opc-Work-Request-Id"]), (status, "work"))
            self.open.side_effect = [response(201, b'{"id":"created"}')]
            self.assertEqual(self.client.request(method, "example.invalid", path)[:2], (201, {"id": "created"}))
        self.assertEqual(self.client.summary.throttles, 4)
        self.assertFalse(any(t.capacity for t in self.client.summary.targets.values()))

    def test_contradictory_429_persists_backoff_and_never_releases_the_write(self):
        session = test_cooldown.CooldownTest()
        self.addCleanup(session.doCleanups)
        session.setUp()
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                session.path = session.path.with_name(method + ".db")
                LocalJournal.seed(session.path, [session.notice])
                client = oci.OciClient(make_cfg(), Path("unused"))
                cloud = test_resize.Cloud()
                cloud.existing_amd = method == "PUT"
                send = client.request

                def route(verb, *args, **kwargs):
                    return (send if verb == method else cloud.request)(verb, *args, **kwargs)

                raw = b'{"code":"TooManyRequests","id":"created","lifecycleState":"PROVISIONING"}'
                limited = response(429, raw, b"Retry-After: 721\r\n")
                with (patch.object(client, "_sign", return_value="unused"),
                      patch.object(client, "list_all", side_effect=cloud.list_all),
                      patch.object(client, "request", side_effect=route),
                      patch.object(client.opener, "open", side_effect=limited) as opened):
                    session.cycle(1000, client)
                opened.assert_called_once()
                self.assertEqual(session.state(), (1721, 1))
                session.assert_paused(session.cycle(1720), 1)
                for now in (1721, 1900):
                    fresh = test_resize.Cloud()
                    fresh.existing_amd = cloud.existing_amd
                    session.cycle(now, fresh)
                    self.assertFalse(fresh.launch_bodies or fresh.updates)
                    if method == "PUT":
                        self.assertEqual(fresh.resize_record.work, "unconfirmed")
                    else:
                        self.assertIn(oci.AMD_SHAPE, fresh.holds)

    def test_ambiguous_page_never_truncates_a_work_error_list(self):
        for field in (b"opc-next-page:", b"opc-next-page: \t", b"opc-next-page: next\r\nopc-next-page:",
                      b"opc-next-page:\r\nOpc-Next-Page: next", b"opc-next-page: x\r\nopc-next-page: x"):
            with self.subTest(field=field):
                self.open.side_effect = [response(200, b'[{"id":"work","status":"FAILED"}]'),
                                         response(200, b'[{"code":"OutOfCapacity"}]', field + b"\r\n")]
                with self.assertRaises(oci.HuntError):
                    resize.work_status(self.client, make_cfg(), "original", resize.digest("work"))
        self.open.side_effect = [response(200, b'[{"id":"work","status":"FAILED"}]'),
                                 response(200, b'[{"code":"OutOfCapacity"}]', b"Opc-Next-Page: \tnext \t\r\n"),
                                 response(200, b'[{"code":"QuotaExceeded"}]')]
        self.assertEqual(resize.work_status(self.client, make_cfg(), "original", resize.digest("work")), "QUOTA")
        self.assertTrue(self.open.call_args.args[0].selector.endswith("page=next"))

    def test_non_ascii_or_control_bytes_cannot_supply_a_work_id(self):
        for status in (202, 429, 500):
            for byte in (b"\0", b"\x1b", b"\x7f", b"\x80", b"\xff"):
                with self.subTest(status=status, byte=byte):
                    self.client.retry_after = 0
                    fields = b"Retry-After: 721\r\nopc-work-request-id: a" + byte + b"b\r\n"
                    self.open.side_effect = [response(status, b"{}", fields)]
                    with self.assertRaises(oci.HuntError):
                        self.client.request("PUT", "example.invalid", "/20160918/instances/test")
                    self.assertEqual(self.client.retry_after, 721 if status == 429 else 0)

    def test_undecoded_chunks_preserve_work_or_backoff_like_a_short_read(self):
        path = "/20160918/instances/test"
        chunk = b"2\r\n{}\r\n"
        fields = b"Transfer-Encoding: chunked \t\r\nRetry-After: 721\r\n"
        for status in (200, 429):
            self.open.side_effect = [response(status, chunk, fields, undecoded=True)]
            with self.assertRaises(oci.HuntError):
                self.client.request("PUT", "example.invalid", path)
            self.assertEqual(self.client.retry_after, 721 if status == 429 else 0)
        for broken in (response(500, chunk, fields + b"Opc-Work-Request-Id: work\r\n", undecoded=True),
                       response(500, b'{"a":1,"a":2}', b"Opc-Work-Request-Id: work\r\n")):
            self.open.side_effect = [broken]
            code, data, headers = self.client.request("PUT", "example.invalid", path)
            self.assertEqual((code, data, headers["Opc-Work-Request-Id"]), (500, None, "work"))
        self.open.side_effect = [response(200, b"3\r\n[1]\r\n0\r\n\r\n", b"Transfer-Encoding: chunked\r\n")]
        self.assertEqual(self.client.request("GET", "example.invalid", "/test")[:2], (200, [1]))

    def test_empty_instance_write_requires_one_valid_zero_length_or_chunk_framing(self):
        for method, path in (("POST", "/20160918/instances"), ("PUT", "/20160918/instances/test")):
            for status in (202, 412, 429):
                for length in (b"", b"Content-Length:\r\n", b"Content-Length: x\r\n",
                               b"Content-Length: -1\r\n", b"Content-Length: +0\r\n",
                               b"Content-Length: 0, 0\r\n", b"Content-Length: 0\r\nContent-Length: 0\r\n",
                               b"Content-Length: 0\r\ncOntent-LENGTH: 1\r\n"):
                    with self.subTest(method=method, status=status, length=length):
                        self.client.retry_after = 0
                        self.open.side_effect = [response(status, b"", length + b"Retry-After: 721\r\n")]
                        with self.assertRaises(oci.HuntError):
                            self.client.request(method, "example.invalid", path)
                        self.assertEqual(self.client.retry_after, 721 if status == 429 else 0)
                for fields, body in ((b"Content-Length: 0\r\n", b""), (b"Content-Length: \t000 \t\r\n", b""),
                                     (b"Transfer-Encoding: chunked\r\n", b"0\r\n\r\n"),
                                     (b"opc-work-request-id: work\r\n", b"")):
                    with self.subTest(method=method, status=status, fields=fields):
                        self.open.side_effect = [response(status, body, fields)]
                        self.assertEqual(self.client.request(method, "example.invalid", path)[:2], (status, {}))

    def test_empty_body_guard_leaves_queries_reports_and_capacity_json_unchanged(self):
        for method, path in (("GET", "/20160918/instances"), ("POST", "/20160918/computeCapacityReports")):
            self.open.side_effect = [response(200, b"")]
            self.assertEqual(self.client.request(method, "example.invalid", path)[:2], (200, {}))
        for method, path in (("POST", "/20160918/instances"), ("PUT", "/20160918/instances/test")):
            self.open.side_effect = [response(500, b'{"code":"OutOfHostCapacity"}')]
            status, data, _ = self.client.request(method, "example.invalid", path)
            self.assertTrue(oci.is_capacity_error(status, data))

    def test_impossible_body_lengths_preserve_the_throttle_and_uncertain_write(self):
        for fields, body in ((b"Content-Length: 10000000000000000000000000\r\n", b"{}"),
                             (b"Transfer-Encoding: chunked\r\n", b"ffffffffffffffffffff\r\n{}\r\n")):
            for method in ("GET", "POST", "PUT"):
                with self.subTest(fields=fields, method=method):
                    self.client.retry_after = 0
                    self.open.side_effect = [response(429, body, fields + b"Retry-After: 721\r\n")]
                    with self.assertRaisesRegex(oci.HuntError, "429"):
                        self.client.request(method, "example.invalid", "/20160918/instances/test")
                    self.assertEqual(self.client.retry_after, 721)
            self.open.side_effect = [response(500, body, fields + b"Opc-Work-Request-Id: work\r\n")]
            code, data, headers = self.client.request("PUT", "example.invalid", "/20160918/instances/test")
            self.assertEqual((code, data, headers["Opc-Work-Request-Id"]), (500, None, "work"))
        self.assertEqual(self.client.summary.throttles, 6)
        self.assertEqual(self.open.call_count, 8)

    def test_retry_after_preserves_zero_padded_seconds_and_survives_unrepresentable_delays(self):
        with patch.object(oci.time, "time", return_value=1000.5):
            for raw, expected in ((b"0" * 5000 + b"721", 721),
                                  (b"99, " + b"0" * 5000 + b"5000", 5000),
                                  (b"123456789123", 123456789123),
                                  (b"9" * 312, None), (b"9" * 5000, None)):
                with self.subTest(length=len(raw)):
                    self.client.retry_after = 0
                    self.open.side_effect = [response(429, b"{}", b"Retry-After: " + raw + b"\r\n")]
                    with self.assertRaisesRegex(oci.HuntError, "429"):
                        self.client.list_all("example.invalid", "/20160918/instances")
                    if expected is None:
                        # A durable pause with a representable deadline, never a short retry.
                        deadline = 1000.5 + self.client.retry_after
                        self.assertTrue(10**11 < deadline < 10**12)
                    else:
                        self.assertEqual(self.client.retry_after, expected)
