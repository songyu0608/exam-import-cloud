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


    def test_embedded_sam_connectors_require_review(self):
        for name in ("ApiFunction", "WorkerFunction"):
            with self.subTest(function=name):
                template = deepcopy(self.original)
                template["Resources"][name]["Connectors"] = {"ExtraGrant": {"Properties": {
                    "Destination": {"Id": "Uploads"}, "Permissions": ["Read", "Write"]}}}
                self.assertIn("Connectors", violations(template)[0])

    def test_only_reviewed_resource_attributes_allowed(self):
        self.resources["Uploads"]["DependsOn"] = "Jobs"
        self.assertTrue(violations(self.template))
        self.original["Resources"]["Jobs"]["Condition"] = "OtherCondition"
        self.assertTrue(violations(self.original))

    def test_extra_resources_require_review(self):
        for kind in ("AWS::S3::Bucket", "AWS::S3::BucketPolicy", "AWS::IAM::Role",
                     "AWS::IAM::Policy", "AWS::Lambda::Url", "AWS::Lambda::Permission",
                     "AWS::Serverless::Function", "AWS::CloudFormation::Stack"):
            with self.subTest(resource=kind):
                self.resources["Extra"] = {"Type": kind}
                self.assertIn("Extra", violations(self.template)[0])

    def test_unsupported_function_overrides_and_routes(self):
        for name in ("ApiFunction", "WorkerFunction"):
            for field, value in (
                    ("FunctionUrlConfig", {"AuthType": "NONE"}),
                    ("Role", "external-role"), ("Timeout", 60)):
                with self.subTest(function=name, field=field):
                    template = deepcopy(self.original)
                    template["Resources"][name]["Properties"][field] = value
                    self.assertIn(field, violations(template)[0])
        self.resources["ApiFunction"]["Properties"]["Events"]["Public"] = {
            "Type": "HttpApi", "Properties": {"Path": "/other", "Method": "GET"}}
        self.assertTrue(violations(self.template))

    def test_tampered_existing_resources(self):
        for name, path, value in (
            ("Jobs", "TimeToLiveSpecification.Enabled", False),
            ("Jobs", "TimeToLiveSpecification.AttributeName", "wrong"),
            ("Uploads", "LifecycleConfiguration.Rules.0.ExpirationInDays", 2),
            ("Uploads", "NotificationConfiguration.QueueConfigurations.0.Filter.S3Key.Rules.0.Value", ""),
            ("WorkerFunction", "Policies.1.Statement.0.Action", "*"),
            ("WorkerFunction", "Events.InputQueue.Properties.BatchSize", 10),
            ("WorkQueue", "VisibilityTimeout", 16),
            ("WorkQueue", "RedrivePolicy.maxReceiveCount", 4),
            ("DeadLetter", "MessageRetentionPeriod", 60),
            ("DeadLetterAlarm", "Threshold", 100),
            ("DeadLetterAlarm", "AlarmActions", []),
            ("ApiLogs", "RetentionInDays", 365),
            ("WorkerFunction", "LoggingConfig.LogGroup", {"Ref": "ApiLogs"}),
            ("AllowS3Notification", "Queues", [{"Ref": "DeadLetter"}]),
        ):
            with self.subTest(resource=name, path=path):
                template = deepcopy(self.original)
                obj = template["Resources"][name]["Properties"]
                *parts, key = path.split(".")
                for part in parts:
                    obj = obj[int(part) if part.isdigit() else part]
                obj[key] = value
                self.assertTrue(violations(template))

    def test_notification_is_opt_in(self):
        self.template["Parameters"]["DeadLetterTopicArn"]["Default"] = "unexpected"
        self.assertTrue(violations(self.template))

    def test_visibility_must_cover_worker_timeout(self):
        self.template["Globals"]["Function"]["Timeout"] = 21
        self.assertTrue(violations(self.template))

    def test_missing_alarm_and_wrong_type(self):
        del self.resources["DeadLetterAlarm"]
        self.assertTrue(violations(self.template))
        self.original["Resources"]["Jobs"]["Type"] = "AWS::S3::Bucket"
        self.assertTrue(violations(self.original))


if __name__ == "__main__":
    unittest.main()
