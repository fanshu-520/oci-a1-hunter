import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("OCI_DISPLAY_NAME", "kenny-a1-sg")

import hunt


class HuntLogicTest(unittest.TestCase):
    def test_capacity_error_detection(self):
        self.assertTrue(
            hunt.is_capacity_error(
                500,
                {"code": "InternalError", "message": "Out of host capacity for shape VM.Standard.A1.Flex"},
            )
        )
        self.assertFalse(
            hunt.is_capacity_error(404, {"code": "NotAuthorizedOrNotFound", "message": "nope"})
        )

    def test_existing_a1_ignores_terminated(self):
        instances = [
            {"shape": hunt.SHAPE, "displayName": "old", "lifecycleState": "TERMINATED"},
            {"shape": "VM.Standard.E2.1.Micro", "displayName": "amd", "lifecycleState": "RUNNING"},
        ]
        self.assertEqual(hunt.existing_a1(instances), [])

    def test_choose_subnet_requires_single_public(self):
        subnet = hunt.choose_subnet(
            [
                {"id": "ocid1.subnet.private", "displayName": "private", "prohibitPublicIpOnVnic": True},
                {"id": "ocid1.subnet.public", "displayName": "public", "prohibitPublicIpOnVnic": False},
            ]
        )
        self.assertEqual(subnet["id"], "ocid1.subnet.public")
        with self.assertRaises(hunt.HuntError):
            hunt.choose_subnet(
                [
                    {"id": "a", "displayName": "public-a", "prohibitPublicIpOnVnic": False},
                    {"id": "b", "displayName": "public-b", "prohibitPublicIpOnVnic": False},
                ]
            )

    def test_choose_image_prefers_aarch64(self):
        image = hunt.choose_image(
            [
                {"id": "x86", "displayName": "Canonical-Ubuntu-24.04-2026.01.01-0"},
                {"id": "arm", "displayName": "Canonical-Ubuntu-24.04-aarch64-2026.01.01-0"},
            ]
        )
        self.assertEqual(image["id"], "arm")

    def test_normalize_private_key_literal_newlines(self):
        raw = "-----BEGIN PRIVATE KEY-----\\nabc\\n-----END PRIVATE KEY-----"
        self.assertIn("\nabc\n", hunt.normalize_private_key(raw))
        with self.assertRaises(hunt.HuntError):
            hunt.normalize_private_key("not a key")

    def test_openssl_signing_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key.pem"
            pub = Path(tmp) / "pub.pem"
            subprocess.run(
                ["openssl", "genrsa", "-out", str(key), "2048"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            cfg = hunt.Config(
                tenancy_ocid="ocid1.tenancy.oc1..test",
                user_ocid="ocid1.user.oc1..test",
                fingerprint="00:" * 15 + "00",
                private_key_pem=key.read_text(),
                compartment_ocid="ocid1.compartment.oc1..test",
                subnet_ocid="",
                image_ocid="",
                availability_domain="",
                ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest",
            )
            client = hunt.OciClient(cfg, key)
            message = "date: test\n(request-target): get /20160918/instances\nhost: example"
            signature = hunt.base64.b64decode(client._sign(message))
            sig_file = Path(tmp) / "sig.bin"
            sig_file.write_bytes(signature)
            result = subprocess.run(
                [
                    "openssl", "dgst", "-sha256", "-verify", str(pub),
                    "-signature", str(sig_file),
                ],
                input=message.encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode())


def make_cfg():
    return hunt.Config(
        tenancy_ocid="ocid1.tenancy.oc1..test",
        user_ocid="ocid1.user.oc1..test",
        fingerprint="00:" * 15 + "00",
        private_key_pem="unused",
        compartment_ocid="ocid1.compartment.oc1..test",
        subnet_ocid="",
        image_ocid="",
        availability_domain="",
        ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest",
    )


def saved_issue(method, path, payload):
    return (201 if method == "POST" else 200,
            dict({"number": 12, "state": "open", "user": {"login": "github-actions[bot]"}}, **payload))


class FakeClient:
    def __init__(self, capacity="OUT_OF_HOST_CAPACITY", existing=False,
                 amd_capacity=None, existing_amd=False, tier_capacity=None):
        self.capacity = capacity
        self.tier_capacity = tier_capacity or {}
        self.amd_capacity = capacity if amd_capacity is None else amd_capacity
        self.existing = existing
        self.existing_amd = existing_amd
        self.launch_bodies = []
        self.launch_tokens = []
        self.responses = {}
        self.faults = {}
        self.extra = []
        self.inventory_reads = 0
        self.pending = set()
        self.holds = {}
        self.idle_issues = {}
        self.known_ids = {}

    def list_all(self, host, path, query=None):
        if path in self.faults:
            raise hunt.HuntError("HTTP 503")
        if path.endswith("/instances"):
            if query["compartmentId"] == make_cfg().tenancy_ocid:
                if "root" in self.faults:
                    raise hunt.HuntError("HTTP 503")
                return []
            self.inventory_reads += 1
            found = list(self.extra)
            if self.existing:
                found.append({
                    "id": "a1",
                    "shapeConfig": {"ocpus": 2, "memoryInGBs": 12},
                    "shape": hunt.SHAPE,
                    "displayName": "kenny-a1-sg",
                    "lifecycleState": "RUNNING",
                })
            if self.existing_amd:
                found.append({
                    "id": "amd",
                    "shape": hunt.AMD_SHAPE,
                    "displayName": "kenny-amd-sg",
                    "lifecycleState": "RUNNING",
                })
            return found
        if path.endswith("/availabilityDomains"):
            return [{"name": "AbCd:AP-SINGAPORE-1-AD-1"}]
        if path.endswith("/subnets"):
            return [
                {
                    "id": "ocid1.subnet.oc1.ap-singapore-1.test",
                    "displayName": "public-subnet",
                    "prohibitPublicIpOnVnic": False,
                    "lifecycleState": "AVAILABLE",
                }
            ]
        if path.endswith("/images"):
            if query["shape"] in self.faults:
                return []
            if (query or {}).get("shape") == hunt.AMD_SHAPE:
                return [{
                    "id": "ocid1.image.oc1.ap-singapore-1.x86",
                    "displayName": "Canonical-Ubuntu-24.04-2026.01.01-0",
                    "lifecycleState": "AVAILABLE",
                }]
            return [{
                "id": "ocid1.image.oc1.ap-singapore-1.test",
                "displayName": "Canonical-Ubuntu-24.04-aarch64-2026.01.01-0",
                "lifecycleState": "AVAILABLE",
            }]
        if path.endswith(("/bootVolumes", "/volumes")):
            return []
        raise AssertionError(path)

    def request(self, method, host, path, query=None, body=None, extra_headers=None):
        if method == "GET" and "/images/" in path:
            return self.responses[path]
        if path.endswith("/computeCapacityReports"):
            if "precheck" in self.responses:
                return self.responses["precheck"]
            req = body["shapeAvailabilities"][0]
            shape = req["instanceShape"]
            if shape == hunt.AMD_SHAPE:
                cap = self.amd_capacity
            else:
                cap = self.tier_capacity.get(
                    req.get("instanceShapeConfig", {}).get("ocpus"), self.capacity
                )
            return (
                200,
                {
                    "shapeAvailabilities": [
                        {
                            "availabilityStatus": cap,
                            "availableCount": 1 if cap == "AVAILABLE" else 0,
                        }
                    ]
                },
                {},
            )
        if path.endswith("/instances") and method == "POST":
            self.launch_bodies.append(body)
            self.launch_tokens.append(extra_headers["opc-retry-token"])
            size = body.get("shapeConfig", {}).get("ocpus", "amd")
            if size in self.responses:
                result = self.responses[size]
                if isinstance(result, Exception):
                    raise result
                return result
            return 201, {"id": "a1" if size != "amd" else "amd", "lifecycleState": "PROVISIONING"}, {}
        if method == "GET" and "/instances/" in path:
            return self.responses.get(path, (404, {}, {}))
        raise AssertionError(path)


class RunFlowTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.multiple(hunt, HUNT_A1=True, HUNT_AMD=True,
                                         DRY_RUN=False, CAPACITY_PRECHECK=True))
        self.enterContext(patch.object(hunt, "require_live_writer"))
        self.notify = self.enterContext(patch.object(hunt, "notify_ready", return_value=True))
        self.disable = self.enterContext(patch.object(hunt, "disable_workflow", return_value=True))
        self.summary = self.enterContext(patch.object(hunt, "write_summary"))

    def test_no_capacity_does_not_launch(self):
        client = FakeClient(capacity="OUT_OF_HOST_CAPACITY")
        self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertEqual(client.launch_bodies, [])

    def test_existing_both_does_not_launch(self):
        client = FakeClient(existing=True, existing_amd=True)
        self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertEqual(client.launch_bodies, [])

    def test_available_capacity_launches_both_free_shapes(self):
        client = FakeClient(capacity="AVAILABLE")
        self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertEqual(len(client.launch_bodies), 2)
        body = client.launch_bodies[0]
        self.assertEqual(body["shape"], "VM.Standard.A1.Flex")
        self.assertEqual(body["shapeConfig"], {"ocpus": 2, "memoryInGBs": 12})
        self.assertEqual(body["sourceDetails"]["bootVolumeSizeInGBs"], 50)
        self.assertTrue(body["createVnicDetails"]["assignPublicIp"])
        amd = client.launch_bodies[1]
        self.assertEqual(amd["shape"], "VM.Standard.E2.1.Micro")
        self.assertEqual(amd["displayName"], "kenny-amd-sg")
        self.assertNotIn("shapeConfig", amd)
        self.assertEqual(amd["sourceDetails"]["imageId"], "ocid1.image.oc1.ap-singapore-1.x86")

    def test_amd_only_capacity_launches_amd_and_keeps_hunting_a1(self):
        client = FakeClient(capacity="OUT_OF_HOST_CAPACITY", amd_capacity="AVAILABLE")
        self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertEqual(len(client.launch_bodies), 1)
        self.assertEqual(client.launch_bodies[0]["shape"], "VM.Standard.E2.1.Micro")
        self.assertEqual(hunt.LAST_STATUS, "pending")

    def test_a1_falls_back_to_1_ocpu_6gb(self):
        client = FakeClient(
            capacity="OUT_OF_HOST_CAPACITY",
            tier_capacity={1: "AVAILABLE"},
            amd_capacity="OUT_OF_HOST_CAPACITY",
        )
        self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertEqual(len(client.launch_bodies), 1)
        body = client.launch_bodies[0]
        self.assertEqual(body["shape"], "VM.Standard.A1.Flex")
        self.assertEqual(body["shapeConfig"], {"ocpus": 1, "memoryInGBs": 6})

    def test_existing_amd_still_hunts_a1(self):
        client = FakeClient(capacity="AVAILABLE", existing_amd=True)
        self.assertEqual(hunt.run(client, make_cfg()), 0)
        self.assertEqual(len(client.launch_bodies), 1)
        self.assertEqual(client.launch_bodies[0]["shape"], "VM.Standard.A1.Flex")
        self.assertEqual(hunt.LAST_STATUS, "pending")
        self.disable.assert_not_called()


    def test_paused_a1_only_hunts_amd(self):
        with patch.object(hunt, "HUNT_A1", False):
            client = FakeClient(capacity="AVAILABLE", amd_capacity="AVAILABLE", existing=True)
            self.assertEqual(hunt.run(client, make_cfg()), 0)
            self.assertEqual(len(client.launch_bodies), 1)
            self.assertEqual(client.launch_bodies[0]["shape"], "VM.Standard.E2.1.Micro")
            self.disable.assert_not_called()

    def test_paused_a1_amd_ready_finishes(self):
        with patch.object(hunt, "HUNT_A1", False):
            client = FakeClient(existing=True, existing_amd=True)
            self.assertEqual(hunt.run(client, make_cfg()), 0)
            self.assertEqual(client.launch_bodies, [])
            self.disable.assert_called_once()

    def test_only_two_confirmed_distinct_running_instances_finish(self):
        client = FakeClient(capacity="AVAILABLE")
        hunt.run(client, make_cfg())
        self.disable.assert_not_called()
        self.notify.assert_not_called()
        self.assertEqual(hunt.LAST_STATUS, "pending")
        hunt.run(client, make_cfg())  # still absent from the inventory
        self.assertEqual(len(client.launch_bodies), 2)
        client.existing = client.existing_amd = True
        hunt.run(client, make_cfg())
        self.assertEqual(self.notify.call_count, 2)
        self.disable.assert_called_once()
        self.assertEqual(len(client.launch_bodies), 2)

    def test_blockers_are_not_successes(self):
        a1 = dict(id="a1", shape=hunt.SHAPE, displayName=hunt.DISPLAY_NAME,
                  lifecycleState="RUNNING", shapeConfig={"ocpus": 2, "memoryInGBs": 12})
        for variant in ({"id": "amd"}, {"id": ""}, {"lifecycleState": "STOPPED"},
                        {"lifecycleState": "PROVISIONING"}, {"lifecycleState": "TERMINATING"},
                        {"shapeConfig": {"ocpus": 4, "memoryInGBs": 24}},
                        {"displayName": hunt.AMD_DISPLAY_NAME}):
            with self.subTest(variant=variant):
                client = FakeClient(capacity="AVAILABLE", existing_amd=True)
                client.extra = [dict(a1, **variant)]
                hunt.run(client, make_cfg())
                self.assertEqual(client.launch_bodies, [])
                self.disable.assert_not_called()
        client = FakeClient(capacity="AVAILABLE")
        client.extra = [dict(a1, displayName=hunt.AMD_DISPLAY_NAME)]
        hunt.run(client, make_cfg())
        self.assertEqual(client.launch_bodies, [])
        self.disable.assert_not_called()

    def test_storage_or_inventory_failure_blocks_creation(self):
        for endpoint in ("instances", "bootVolumes", "volumes"):
            client = FakeClient(capacity="AVAILABLE")
            client.faults["/20160918/" + endpoint] = True
            hunt.run(client, make_cfg())
            self.assertEqual(client.launch_bodies, [])
            self.assertEqual(hunt.LAST_STATUS, "retry")

    def test_isolated_discovery_or_root_errors(self):
        for fault, expected in ((hunt.AMD_SHAPE, hunt.SHAPE), (hunt.SHAPE, hunt.AMD_SHAPE),
                                ("root", hunt.AMD_SHAPE)):
            with self.subTest(fault=fault):
                client = FakeClient(capacity="AVAILABLE")
                client.faults[fault] = True
                hunt.run(client, make_cfg())
                self.assertEqual([b["shape"] for b in client.launch_bodies], [expected])
                self.summary.assert_called()

    def test_only_explicit_capacity_failure_downgrades(self):
        client = FakeClient(capacity="AVAILABLE", existing_amd=True)
        client.responses[2] = (500, {"message": "Out of host capacity"}, {})
        hunt.run(client, make_cfg())
        self.assertEqual([b["shapeConfig"]["ocpus"] for b in client.launch_bodies], [2, 1])
        self.assertNotEqual(*client.launch_tokens)
        self.assertGreaterEqual(client.inventory_reads, 2)

    def test_permission_denied_never_downgrades(self):
        client = FakeClient(capacity="AVAILABLE")
        client.responses[2] = (403, {"code": "NotAuthorizedOrNotFound"}, {})
        hunt.run(client, make_cfg())
        self.assertEqual([b["shape"] for b in client.launch_bodies], [hunt.SHAPE, hunt.AMD_SHAPE])
        self.assertIn("403", str(self.summary.call_args))

    def test_uncertain_launch_waits_even_if_list_is_empty(self):
        for response in ((500, {}, {}), (201, {}, {}), hunt.HuntError("timeout")):
            with self.subTest(response=response):
                client = FakeClient(capacity="AVAILABLE", existing_amd=True)
                client.responses[2] = response
                hunt.run(client, make_cfg())
                hunt.run(client, make_cfg())
                self.assertEqual(len(client.launch_bodies), 1)
                self.assertEqual(hunt.LAST_STATUS, "pending")
                self.disable.assert_not_called()

    def test_capacity_throttle_blocks_launch_and_incomplete_dry_run_fails(self):
        client = FakeClient(capacity="AVAILABLE")
        client.responses["precheck"] = (429, {}, {"Retry-After": "180"})
        hunt.run(client, make_cfg())
        self.assertEqual(hunt.LAST_STATUS, "rate_limited")
        self.assertEqual(client.launch_bodies, [])
        with patch.object(hunt, "DRY_RUN", True):
            self.assertNotEqual(hunt.run(client, make_cfg()), 0)
            self.assertNotEqual(hunt.LAST_STATUS, "dry_run_ok")
        self.assertEqual(client.launch_bodies, [])
        self.disable.assert_not_called()

    def test_dry_run_never_mutates(self):
        with patch.object(hunt, "DRY_RUN", True):
            for ready in (False, True):
                client = FakeClient(capacity="AVAILABLE", existing=ready, existing_amd=ready)
                self.assertEqual(hunt.run(client, make_cfg()), 0)
                self.assertEqual(hunt.LAST_STATUS, "dry_run_ok")
                self.assertEqual(client.launch_bodies, [])
        self.notify.assert_not_called()
        self.disable.assert_not_called()

    def test_issue_and_disable_failures_retry_without_new_launch(self):
        client = FakeClient(capacity="AVAILABLE", existing=True, existing_amd=True)
        self.notify.side_effect = [False, True, True, True, True, True]
        self.disable.side_effect = [False, True]
        hunt.run(client, make_cfg())
        self.disable.assert_not_called()
        self.assertEqual(hunt.LAST_STATUS, "retry")
        hunt.run(client, make_cfg())
        self.assertEqual(hunt.LAST_STATUS, "retry")
        self.assertNotIn("已停用", str(self.summary.call_args))
        hunt.run(client, make_cfg())
        self.assertEqual(self.disable.call_count, 2)
        self.assertEqual(client.launch_bodies, [])

    def test_no_wrong_arch_fallback(self):
        for arch, name in (("x86", "Ubuntu-aarch64"), ("arm", "Ubuntu-x86")):
            with self.assertRaises(hunt.HuntError):
                hunt.choose_image([{"displayName": name}], arch)

    def test_amd_override_checks_image_before_creating(self):
        os.environ["OCI_AMD_IMAGE_OCID"] = "chosen"
        image = dict(id="chosen", operatingSystem=hunt.OS_NAME, operatingSystemVersion=hunt.OS_VERSION,
                     lifecycleState="AVAILABLE", displayName="Canonical-Ubuntu-24.04-aarch64")
        client = FakeClient(capacity="AVAILABLE", existing=True)
        client.responses["/20160918/images/chosen"] = (200, image, {})
        hunt.run(client, make_cfg())
        self.assertEqual(client.launch_bodies, [])
        self.assertEqual(hunt.LAST_STATUS, "retry")
        image["displayName"] = "Canonical-Ubuntu-24.04"
        hunt.run(client, make_cfg())
        self.assertEqual(client.launch_bodies[0]["sourceDetails"]["imageId"], "chosen")

    def test_observed_provisioning_blocks_relaunch_after_empty_list(self):
        client = FakeClient(capacity="AVAILABLE", existing_amd=True)
        client.extra = [dict(shape=hunt.SHAPE, displayName=hunt.DISPLAY_NAME,
                             id="a1", lifecycleState="PROVISIONING")]
        hunt.run(client, make_cfg())
        client.extra = []
        hunt.run(client, make_cfg())
        self.assertEqual(client.launch_bodies, [])
        self.assertEqual(hunt.LAST_STATUS, "pending")

    def test_recheck_known_id_when_running_instance_disappears_from_listing(self):
        client = FakeClient(existing=True)
        hunt.run(client, make_cfg())
        client.existing = False
        client.capacity = "AVAILABLE"
        hunt.run(client, make_cfg())
        self.assertEqual(client.launch_bodies, [])
        self.assertEqual(hunt.LAST_STATUS, "pending")
        client.responses["/20160918/instances/a1"] = (200, {
            "id": "a1", "displayName": hunt.DISPLAY_NAME, "shape": hunt.SHAPE,
            "shapeConfig": {"ocpus": 1, "memoryInGBs": 6}, "lifecycleState": "RUNNING",
        }, {})
        client.existing_amd = True
        hunt.run(client, make_cfg())
        self.assertEqual(client.launch_bodies, [])
        self.disable.assert_called_once()

    def test_same_name_different_id_does_not_confirm_original_request(self):
        client = FakeClient(capacity="AVAILABLE", existing_amd=True)
        client.responses[2] = (201, {"id": "submitted"}, {})
        hunt.run(client, make_cfg())
        client.existing = True
        hunt.run(client, make_cfg())
        self.disable.assert_not_called()
        self.assertEqual(hunt.LAST_STATUS, "retry")

    def test_available_without_optional_count_allows_attempt_but_not_success(self):
        for fields in ({}, {"availableCount": None}):
            with self.subTest(fields=fields):
                client = FakeClient(existing_amd=True)
                report = {"availabilityStatus": "AVAILABLE", **fields}
                client.responses["precheck"] = (200, {"shapeAvailabilities": [report]}, {})
                with patch.object(hunt, "DRY_RUN", True):
                    self.assertEqual(hunt.run(client, make_cfg()), 0)
                    self.assertEqual(client.launch_bodies, [])
                hunt.run(client, make_cfg())
                self.assertEqual(len(client.launch_bodies), 1)
                self.assertEqual(hunt.LAST_STATUS, "pending")
                self.disable.assert_not_called()

    def test_explicit_zero_count_skips_creation(self):
        client = FakeClient()
        report = {"availabilityStatus": "AVAILABLE", "availableCount": 0}
        client.responses["precheck"] = (200, {"shapeAvailabilities": [report]}, {})
        hunt.run(client, make_cfg())
        self.assertEqual(client.launch_bodies, [])
        self.assertEqual(hunt.LAST_STATUS, "no_capacity")

    def test_ambiguous_capacity_report_blocks_launch(self):
        for response in ((503, {}, {}), (200, {}, {}),
                         (200, {"shapeAvailabilities": [{"availableCount": 1}]}, {}),
                         (200, {"shapeAvailabilities": [{"availabilityStatus": "UNKNOWN"}]}, {}),
                         (200, {"shapeAvailabilities": [
                             {"availabilityStatus": "AVAILABLE", "availableCount": -1}
                         ]}, {})):
            with self.subTest(response=response):
                client = FakeClient(capacity="AVAILABLE")
                client.responses["precheck"] = response
                hunt.run(client, make_cfg())
                self.assertEqual(client.launch_bodies, [])
                self.assertEqual(hunt.LAST_STATUS, "retry")

    def test_throttle_at_launch_stops_remaining_requests(self):
        client = FakeClient(capacity="AVAILABLE")
        client.responses[2] = (429, {}, {"retry-after": "240"})
        hunt.run(client, make_cfg())
        self.assertEqual(client.retry_after, 240)
        self.assertEqual(hunt.LAST_STATUS, "rate_limited")
        self.assertEqual(len(client.launch_bodies), 1)

    def test_stable_retry_token_for_same_body(self):
        clients = [FakeClient(capacity="AVAILABLE") for _ in range(2)]
        for client in clients:
            hunt.run(client, make_cfg())
        self.assertEqual(clients[0].launch_tokens, clients[1].launch_tokens)
        self.assertEqual(len(set(clients[0].launch_tokens)), 2)

    def test_hold_survives_new_runner_and_resolves_after_confirmation(self):
        os.environ.update(GITHUB_ACTIONS="true", GITHUB_REPOSITORY="owner/hunter")
        with patch.object(hunt, "github_api") as api:
            api.side_effect = lambda method, path, *args: (
                (200, []) if method == "GET" else saved_issue(method, path, *args))
            client = FakeClient(capacity="AVAILABLE", existing_amd=True)
            client.responses[2] = (500, {}, {})
            hunt.run(client, make_cfg())
            payload = api.call_args.args[2]
            self.assertNotIn(client.launch_tokens[0], str(payload))
            self.assertIn(hunt.hold_marker(hunt.SHAPE), payload["body"])
            hold = dict(payload, user={"login": "github-actions[bot]"}, number=12)
            api.side_effect = [(200, [hold]), (200, [hold]), (200, {"state": "closed"})]
            fresh = FakeClient(existing_amd=True, tier_capacity={1: "AVAILABLE"})
            hunt.run(fresh, make_cfg())
            self.assertEqual(fresh.launch_bodies, [])
            self.assertEqual(hunt.LAST_STATUS, "pending")
            fresh.existing = True
            hunt.run(fresh, make_cfg())
            api.assert_called_with("PATCH", "/repos/owner/hunter/issues/12", {"state": "closed"})
            self.disable.assert_called_once()

    def test_closed_hold_releases_local_wait_only_after_direct_confirmation(self):
        os.environ.update(GITHUB_ACTIONS="true", GITHUB_REPOSITORY="owner/hunter")
        client = FakeClient(existing_amd=True)
        client.pending.add(hunt.SHAPE)
        client.holds[hunt.SHAPE] = hunt.LaunchRecord(9)
        with patch.object(hunt, "github_api") as api:
            api.side_effect = [(200, []), (503, {}), (200, []), (200, {"state": "closed"})]
            hunt.run(client, make_cfg())
            self.assertEqual(hunt.LAST_STATUS, "pending")
            hunt.run(client, make_cfg())
            self.assertEqual(hunt.LAST_STATUS, "no_capacity")
            self.assertEqual(client.pending, set())
            self.assertTrue(all(call.args[0] == "GET" for call in api.call_args_list))

    def test_failed_hold_write_prevents_automatic_handoff(self):
        os.environ.update(GITHUB_ACTIONS="true", GITHUB_REPOSITORY="owner/hunter")
        client = FakeClient(existing_amd=True)
        client.extra = [dict(id="a1", displayName=hunt.DISPLAY_NAME, shape=hunt.SHAPE,
                             lifecycleState="PROVISIONING")]
        with patch.object(hunt, "github_api", side_effect=[(200, []), (503, {}), (503, {})]), \
                patch.object(hunt, "load_config", return_value=make_cfg()), \
                patch.object(hunt, "OciClient", return_value=client), \
                patch.object(hunt, "LOOP_MINUTES", 0):
            with self.assertRaises(hunt.HuntError):
                hunt.main()
        self.assertEqual(hunt.LAST_STATUS, "hold_failed")
        self.assertEqual(client.launch_bodies, [])

    def test_pending_issue_lookup_failure_blocks_and_fake_author_is_ignored(self):
        os.environ.update(GITHUB_ACTIONS="true", GITHUB_REPOSITORY="owner/hunter")
        forged = {"body": hunt.hold_marker(hunt.SHAPE), "user": {"login": "other"}}
        client = FakeClient(capacity="AVAILABLE", existing_amd=True)
        reads = iter([(503, {}), (200, [forged])])
        with patch.object(hunt, "github_api", side_effect=lambda method, path, *args: (
                next(reads) if method == "GET" else saved_issue(method, path, *args))):
            hunt.run(client, make_cfg())
            self.assertEqual(client.launch_bodies, [])
            hunt.run(client, make_cfg())
            self.assertEqual(len(client.launch_bodies), 1)


if __name__ == "__main__":
    unittest.main()
