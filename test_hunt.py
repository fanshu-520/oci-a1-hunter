import os
import subprocess
import tempfile
import unittest
from pathlib import Path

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
        compartment_ocid="ocid1.tenancy.oc1..test",
        subnet_ocid="",
        image_ocid="",
        availability_domain="",
        ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest",
    )


class FakeClient:
    def __init__(self, capacity="OUT_OF_HOST_CAPACITY", existing=False,
                 amd_capacity=None, existing_amd=False, tier_capacity=None):
        self.capacity = capacity
        self.tier_capacity = tier_capacity or {}
        self.amd_capacity = capacity if amd_capacity is None else amd_capacity
        self.existing = existing
        self.existing_amd = existing_amd
        self.launch_bodies = []

    def list_all(self, host, path, query=None):
        if path.endswith("/instances"):
            found = []
            if self.existing:
                found.append({
                    "shape": hunt.SHAPE,
                    "displayName": "kenny-a1-sg",
                    "lifecycleState": "RUNNING",
                })
            if self.existing_amd:
                found.append({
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
        if path.endswith("/bootVolumes"):
            return []
        if path.endswith("/vnicAttachments"):
            return [{"vnicId": "ocid1.vnic.oc1.ap-singapore-1.test"}]
        raise AssertionError(path)

    def request(self, method, host, path, query=None, body=None, extra_headers=None):
        if path.endswith("/computeCapacityReports"):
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
            return 201, {"id": "ocid1.instance.oc1.ap-singapore-1.test", "lifecycleState": "PROVISIONING"}, {}
        if "/vnics/" in path:
            return 200, {"publicIp": "203.0.113.10"}, {}
        raise AssertionError(path)


class RunFlowTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("GITHUB_REPOSITORY", None)
        os.environ.pop("GITHUB_TOKEN", None)
        hunt.DRY_RUN = False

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
        self.assertEqual(hunt.LAST_STATUS, "no_capacity")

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
        self.assertEqual(hunt.LAST_STATUS, "launched")


if __name__ == "__main__":
    unittest.main()
