"""Offline tests for the PAYG guardrails and public error output."""

import http.client
import io
import os
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

import hunt


class GuardTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "OCI_TENANCY_OCID": "ocid1.tenancy.oc1..demo",
            "OCI_USER_OCID": "ocid1.user.oc1..demo",
            "OCI_FINGERPRINT": ":".join(["00"] * 16),
            "OCI_SSH_PUBLIC_KEY": "ssh-ed25519 demo",
            "OCI_PRIVATE_KEY_PEM": "-----BEGIN PRIVATE KEY-----\nunused\n-----END PRIVATE KEY-----",
            "OCI_COMPARTMENT_OCID": "ocid1.compartment.oc1..demo",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.cfg = hunt.load_config()
        self.client = hunt.OciClient(self.cfg, Path("unused"))
        self.client.request = Mock()

    def test_dedicated_compartment_required(self):
        for value in ("", " ", self.cfg.tenancy_ocid, "ocid1.compartment.", "ocid1.user.oc1..demo"):
            with self.subTest(value=value), self.assertRaisesRegex(hunt.HuntError, "OCI_COMPARTMENT_OCID"):
                os.environ["OCI_COMPARTMENT_OCID"] = value
                hunt.load_config()

    def test_combined_storage_and_external_reserve(self):
        boot = [{"sizeInGBs": 80}, {"lifecycleState": "TERMINATED"}]
        data = [{"sizeInGBs": 20, "lifecycleState": "AVAILABLE"}]
        self.client.request.side_effect = [(200, boot, {}), (200, data, {})] * 3
        hunt.check_storage(self.client, self.cfg, "ad", 2)  # 80 + 20 + 100 = 200
        self.assertEqual([call.args[2] for call in self.client.request.call_args_list],
                         ["/20160918/bootVolumes", "/20160918/volumes"])
        os.environ["HUNT_RESERVED_STORAGE_GBS"] = "1"
        with self.assertRaisesRegex(hunt.HuntError, "200 GB"):
            hunt.check_storage(self.client, self.cfg, "ad", 2)
        os.environ["HUNT_RESERVED_STORAGE_GBS"] = ""
        data.append({"sizeInGBs": 10, "lifecycleState": "TERMINATING"})
        with self.assertRaisesRegex(hunt.HuntError, "200 GB"):
            hunt.check_storage(self.client, self.cfg, "ad", 2)

    def test_invalid_volume_or_reserve_cannot_lower_total(self):
        for size in (None, 0, -1, True, 1.5, "oops"):
            self.client.request.return_value = (200, [{"sizeInGBs": size}], {})
            with self.subTest(size=size), self.assertRaises(hunt.HuntError):
                hunt.check_storage(self.client, self.cfg, "ad", 1)
        self.client.request.return_value = (200, [], {})
        for value in ("-10", "201", "1.5", "none"):
            os.environ["HUNT_RESERVED_STORAGE_GBS"] = value
            with self.subTest(value=value), self.assertRaises(hunt.HuntError):
                hunt.check_storage(self.client, self.cfg, "ad", 1)

    def test_incomplete_storage_query_blocks(self):
        for responses in ([(403, {}, {})], [(200, [], {}), (503, {}, {})], [(200, [None], {})]):
            self.client.request.side_effect = responses
            with self.subTest(responses=responses), self.assertRaises(hunt.HuntError):
                hunt.check_storage(self.client, self.cfg, "ad", 1)

    def test_auto_subnet_rejects_another_domain_even_when_named_public(self):
        wrong = dict(id="other-subnet", availabilityDomain="other-ad", displayName="public",
                     lifecycleState="AVAILABLE", prohibitPublicIpOnVnic=False)
        self.client.request.side_effect = [(200, [{"name": "target-ad"}], {}), (200, [wrong], {})]
        with self.assertRaises(hunt.HuntError):
            hunt.discover_network(self.client, self.cfg)

    def test_auto_subnet_allows_regional_and_matching_domains(self):
        wrong = dict(id="other-subnet", availabilityDomain="other-ad", displayName="public",
                     lifecycleState="AVAILABLE", prohibitPublicIpOnVnic=False)
        pending = dict(id="pending", availabilityDomain="target-ad", lifecycleState="PROVISIONING")
        private = dict(id="private", availabilityDomain=None, prohibitInternetIngress=True)
        for fields in ({"availabilityDomain": None}, {"availabilityDomain": "target-ad"}, {}):
            with self.subTest(fields=fields):
                usable = dict(id="usable", lifecycleState="AVAILABLE", prohibitPublicIpOnVnic=False, **fields)
                self.client.request.side_effect = [
                    (200, [{"name": "target-ad"}], {}), (200, [wrong, pending, private, usable], {}),
                ]
                self.assertEqual(hunt.discover_network(self.client, self.cfg), ("target-ad", "usable"))

    def test_amd_auto_image_mismatch_stops_before_launch(self):
        image = dict(id="image", displayName="Canonical-Ubuntu-24.04-2026.01.01-0",
                     operatingSystem=hunt.OS_NAME, operatingSystemVersion=hunt.OS_VERSION,
                     lifecycleState="AVAILABLE")
        for fields in ({"operatingSystem": "Oracle Linux"}, {"operatingSystemVersion": "22.04"},
                       {"lifecycleState": "DISABLED"}, {"displayName": "Canonical-Ubuntu-24.04-aarch64"}):
            with (self.subTest(fields=fields),
                  patch.multiple(hunt, HUNT_A1=False, HUNT_AMD=True, DRY_RUN=False),
                  patch.object(hunt, "require_live_writer"), patch.object(hunt, "write_record", return_value=True)):
                self.client.request.reset_mock()
                self.client.request.side_effect = [
                    (200, [dict(image, **fields)], {}), (200, [], {}), (500, {"code": "OutOfHostCapacity"}, {}),
                ]
                with self.assertRaises(hunt.HuntError):
                    hunt.attempt_target(self.client, self.cfg, hunt.AMD_SHAPE, "target-ad", "subnet")
                self.assertEqual([(c.args[0], c.args[2]) for c in self.client.request.call_args_list],
                                 [("GET", "/20160918/images")])
                query = self.client.request.call_args.kwargs["query"]
                self.assertEqual(query["shape"], hunt.AMD_SHAPE)
                for key in ("operatingSystem", "operatingSystemVersion", "lifecycleState"):
                    self.assertEqual(query[key], image[key])

    def test_http_errors_keep_status_and_incomplete_reads_fail_safely(self):
        client = hunt.OciClient(self.cfg, Path("unused"))
        client._sign = Mock(return_value="unused")
        client.opener.open = Mock(side_effect=[
            urllib.error.HTTPError(
                "https://example.invalid/", 429, "limited", {"Retry-After": "180"},
                io.BytesIO(b'{"code":"TooManyRequests"}'),
            ),
            http.client.IncompleteRead(b"private details"),
        ])
        status, data, headers = client.request("GET", hunt.IAAS_HOST, "/instances")
        self.assertEqual((status, data["code"], headers["Retry-After"]), (429, "TooManyRequests", "180"))
        with self.assertRaises(hunt.HuntError) as ctx:
            hunt.check_storage(client, self.cfg, "ad", 1)
        self.assertNotIn("private details", str(ctx.exception))

    def test_root_guard(self):
        terminated = {"shape": hunt.SHAPE, "lifecycleState": "TERMINATED"}
        self.client.request.return_value = (200, [terminated, {"shape": hunt.AMD_SHAPE}], {})
        hunt.check_root_a1(self.client, self.cfg)
        query = self.client.request.call_args.kwargs["query"]
        self.assertEqual(query["compartmentId"], self.cfg.tenancy_ocid)
        for response in ((503, {}, {}), (200, [{}], {}), (200, [{"shape": hunt.SHAPE}], {})):
            self.client.request.return_value = response
            with self.subTest(response=response), self.assertRaises(hunt.HuntError):
                hunt.check_root_a1(self.client, self.cfg)

    def test_pagination_detects_case_insensitive_headers_and_fails_on_truncation(self):
        self.client.request.side_effect = [
            (200, [], {"OPC-NEXT-PAGE": "next"}),
            (200, [{"shape": hunt.SHAPE}], {}),
        ]
        with self.assertRaises(hunt.HuntError):
            hunt.check_root_a1(self.client, self.cfg)
        self.assertEqual(self.client.request.call_args.kwargs["query"]["page"], "next")
        self.client.request.side_effect = [
            (200, [], {"opc-next-page": str(i)}) for i in range(20)
        ]
        with self.assertRaises(hunt.HuntError):
            hunt.check_root_a1(self.client, self.cfg)

    def test_only_known_error_codes_reach_public_output(self):
        data = {"code": "NotAuthorizedOrNotFound", "message": "sensitive remote details"}
        self.assertEqual(hunt.describe_error(404, data), "HTTP 404 NotAuthorizedOrNotFound")
        for code in ("unknown", "::error::untrusted", ["unexpected"]):
            data["code"] = code
            self.assertEqual(hunt.describe_error(500, data), "HTTP 500")
        with self.assertRaises(hunt.HuntError) as ctx:
            hunt.choose_subnet([{"displayName": "sensitive-1"}, {"displayName": "sensitive-2"}])
        self.assertNotIn("sensitive", str(ctx.exception))
