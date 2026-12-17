"""Shared in-memory OCI client, test configuration, and GitHub issue response."""

import hunt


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
        self.resize_record = None
        self.resize_submitted = False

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
