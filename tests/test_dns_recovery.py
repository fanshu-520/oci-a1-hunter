"""Recover only proven first-connection DNS failures. All sockets and signing are fake."""

import http.client
import io
import socket
import ssl
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import hunt
from hunter import oci, resize
from hunter.local_journal import ISSUES, LocalJournal
from tests import test_resize, test_vps
from tests.fakes import make_cfg


INSTANCE = "/20160918/instances"
ADDRESS = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))


def dns_error():
    return socket.gaierror(socket.EAI_AGAIN, "private-diagnostic")


class DirectResolutionTest(unittest.TestCase):
    def setUp(self):
        self.proxies = self.enterContext(patch.object(urllib.request, "getproxies", return_value={}))
        self.enterContext(patch.object(urllib.request, "proxy_bypass", return_value=False))
        self.resolve = self.enterContext(patch.object(socket, "getaddrinfo", side_effect=dns_error()))
        self.sockets = self.enterContext(patch.object(socket, "socket"))
        self.wrap = self.enterContext(patch.object(ssl.SSLContext, "wrap_socket"))
        self.tls = self.wrap.return_value
        self.client = self.transport()

    @staticmethod
    def transport():
        client = oci.OciClient(make_cfg(), Path("unused"))
        client._sign = Mock(return_value="unused")
        client.summary = Mock()
        return client

    def ambiguous(self, method="POST", host=oci.IAAS_HOST, path=INSTANCE):
        self.client.summary.reset_mock()
        with self.assertRaises(oci.HuntError) as error:
            self.client.request(method, host, path, body={})
        self.assertNotIsInstance(error.exception, (oci.ResolutionError, oci.SigningError))
        self.assertNotIn("private", str(error.exception))
        self.client.summary.observe.assert_called_once()

    def test_dns_only_on_direct_initial_instance_writes_and_not_counted_as_attempt(self):
        for method, path in (("POST", INSTANCE), ("PUT", INSTANCE + "/original")):
            with self.subTest(method=method), self.assertRaises(oci.ResolutionError) as error:
                self.client.request(method, oci.IAAS_HOST, path, body={})
            self.assertNotIn("private", str(error.exception))
        self.assertEqual(self.resolve.call_count, 2)
        self.sockets.assert_not_called()
        self.client.summary.observe.assert_not_called()
        self.ambiguous("GET")
        self.ambiguous(path="/20160918/computeCapacityReports")
        self.ambiguous(host="other.invalid")

    def test_proxies_even_with_same_hostname_never_get_direct_classification(self):
        for proxy in ("proxy.invalid", oci.IAAS_HOST):
            self.proxies.return_value = {"https": "http://" + proxy}
            self.client = self.transport()
            self.ambiguous()
            self.assertEqual(self.resolve.call_args.args[0], proxy)
        self.sockets.assert_not_called()

    def test_lookalike_and_reused_error_from_opener_or_replaced_transport_cannot_release(self):
        with self.assertRaises(oci.ResolutionError) as prior:
            self.client.request("POST", oci.IAAS_HOST, INSTANCE)
        for fault in (dns_error(), urllib.error.URLError(dns_error()), TimeoutError(),
                      oci.ResolutionError("private"), oci.SigningError("private"), prior.exception):
            with self.subTest(fault=type(fault)), patch.object(self.client.opener, "open", side_effect=fault):
                self.ambiguous()
        with patch.object(socket, "create_connection", side_effect=dns_error()):
            self.ambiguous()

    def test_non_dns_connect_failure_and_tls_errors_keep_hold(self):
        self.resolve.side_effect = None
        self.resolve.return_value = [ADDRESS]
        for failure in (TimeoutError(), ConnectionRefusedError(), ConnectionResetError()):
            self.sockets.return_value.connect.side_effect = failure
            self.ambiguous()
        self.sockets.return_value.connect.side_effect = None
        self.wrap.side_effect = dns_error()
        self.ambiguous()

    def test_successful_fallback_preserves_address_order_timeout_and_tls_name(self):
        self.resolve.side_effect = [[ADDRESS, ADDRESS]]
        self.sockets.return_value.connect.side_effect = [ConnectionRefusedError(), None]
        self.tls.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        self.assertEqual(self.client.request("POST", oci.IAAS_HOST, INSTANCE)[:2], (200, {}))
        self.resolve.assert_called_once()
        self.assertEqual(self.sockets.return_value.connect.call_count, 2)
        self.sockets.return_value.settimeout.assert_called_with(30)
        self.assertEqual(self.wrap.call_args.kwargs["server_hostname"], oci.IAAS_HOST)
        self.assertTrue(self.tls.sendall.called)

    def test_redirect_and_dns_like_errors_in_send_or_response_keep_hold(self):
        self.resolve.side_effect = None
        self.resolve.return_value = [ADDRESS]
        self.tls.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 307 Redirect\r\nLocation: https://example.invalid/\r\nContent-Length: 0\r\n\r\n")
        self.ambiguous()
        self.resolve.assert_called_once()
        self.tls.sendall.side_effect = dns_error()
        self.ambiguous()
        self.tls.sendall.side_effect = None
        with patch.object(http.client.HTTPResponse, "read", side_effect=dns_error()):
            self.tls.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            self.ambiguous("PUT", path=INSTANCE + "/original")

    def test_reconnect_after_headers_were_sent_cannot_release(self):
        self.resolve.side_effect = [[ADDRESS], dns_error()]
        send = http.client.HTTPSConnection.send

        def reconnect(conn, data):
            send(conn, data)
            conn.close()
            conn.connect()

        with patch.object(http.client.HTTPSConnection, "send", new=reconnect):
            self.ambiguous()
        self.tls.sendall.assert_called_once()
        self.assertEqual(self.resolve.call_count, 2)

    def test_restart_uses_only_proven_unsent_release_and_rechecks_original_before_put(self):
        session = test_vps.VPS()
        self.addCleanup(session.doCleanups)
        session.setUp()
        for method in ("POST", "PUT"):
            for fault in ("dns", "failed_release", "after_send", "synthetic", "unknown_500"):
                with self.subTest(method=method, fault=fault):
                    self.restart(session, method, fault)

    def restart(self, session, method, fault):
        session.db = session.state / f"{method}-{fault}.db"
        LocalJournal.seed(session.db, session.rows)

        def cloud():
            client = test_resize.Cloud()
            client.existing_amd = method == "PUT"
            return client

        first = cloud()
        simulated = first.request
        first.hourly = hunt.HourlyProfile("test/no-seed")
        client = self.transport()
        if fault == "synthetic":
            client.opener.open = Mock(side_effect=urllib.error.URLError(dns_error()))

        def resolve(*args):
            if fault == "failed_release":
                hunt.LOCAL.journal.db.execute("PRAGMA query_only=ON")
            if fault in ("after_send", "unknown_500"):
                return [ADDRESS]
            raise dns_error()

        def route(verb, *args, **kwargs):
            return (client.request if verb == method else simulated)(verb, *args, **kwargs)

        self.resolve.side_effect = resolve
        status = b"500 Server Error" if fault == "unknown_500" else b"200 OK"
        self.tls.makefile.return_value = io.BytesIO(b"HTTP/1.1 " + status + b"\r\nContent-Length: 2\r\n\r\n{}")
        self.tls.sendall.side_effect = dns_error() if fault == "after_send" else None
        with patch.object(first, "request", side_effect=route), patch.object(first.hourly, "record") as sample:
            self.assertFalse(session.mock_cycle(first))
        sample.assert_not_called()
        client._sign.assert_called_once()
        self.assertFalse(first.launch_bodies or first.updates)
        with closing(LocalJournal(session.db, readonly=True)) as journal:
            amd = journal.api("GET", ISSUES + "/4")[1]["body"]
            a1 = resize.read_record([journal.api("GET", ISSUES + "/5")[1]])
        self.assertNotIn(hunt.AMD_MISS, amd)
        if fault != "dns":
            if method == "POST":
                self.assertIn(hunt.hold_marker(oci.AMD_SHAPE), amd)
            else:
                self.assertEqual((a1.state, a1.work), ("pending", "unconfirmed"))
            resumed = cloud()
            self.assertFalse(session.mock_cycle(resumed))
            self.assertFalse(resumed.launch_bodies or resumed.updates)
            return
        self.assertEqual(hunt.LAST_STATUS, "retry")
        if method == "POST":
            self.assertIn(hunt.idle_marker(oci.AMD_SHAPE), amd)
        else:
            self.assertEqual((a1.state, a1.work), ("rejected", "-"))
            check = cloud()
            self.assertFalse(session.mock_cycle(check))
            self.assertEqual((check.reads, check.updates, check.resize_record.state), (1, [], "idle"))
        resumed = cloud()
        resumed.etag = '"fresh-version"'
        self.assertFalse(session.mock_cycle(resumed))
        if method == "POST":
            self.assertEqual([body["shape"] for body in resumed.launch_bodies], [oci.AMD_SHAPE])
        else:
            update, = resumed.updates
            self.assertEqual(update["extra_headers"]["if-match"], resumed.etag)
            self.assertEqual(update["body"]["shapeConfig"], {"ocpus": 2, "memoryInGBs": 12})
