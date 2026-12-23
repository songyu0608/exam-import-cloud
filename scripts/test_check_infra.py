"""Negative fixtures prove that the security gate rejects regressions."""
from copy import deepcopy
from pathlib import Path
import unittest
from scripts.check_infra import load, violations

ROOT = Path(__file__).resolve().parents[1]


class InfraGate(unittest.TestCase):
    def setUp(self):
        self.original = load(ROOT / "template.yaml")
        self.template = deepcopy(self.original)
        self.resources = self.template["Resources"]

    def test_original(self):
        self.assertEqual(violations(self.original), [])

    def test_public_bucket_rejected(self):
        self.resources["Uploads"]["Properties"]["PublicAccessBlockConfiguration"]["BlockPublicPolicy"] = False
        self.assertTrue(violations(self.template))

    def test_unauthenticated_submit_rejected(self):
        self.resources["ApiFunction"]["Properties"]["Events"]["Submit"]["Properties"]["Auth"]["Authorizer"] = "NONE"
        self.assertTrue(violations(self.template))

    def test_wildcard_resource_rejected(self):
        self.resources["ApiFunction"]["Properties"]["Policies"][0]["Statement"][0]["Resource"] = "*"
        self.assertTrue(violations(self.template))

    def test_unrestricted_s3_notification_rejected(self):
        statement = self.resources["AllowS3Notification"]["Properties"]["PolicyDocument"]["Statement"][0]
        del statement["Condition"]["StringEquals"]
        self.assertTrue(violations(self.template))

    def test_missing_dlq_rejected(self):
        self.resources["WorkQueue"]["Properties"]["RedrivePolicy"] = {}
        self.assertTrue(violations(self.template))


if __name__ == "__main__":
    unittest.main()
