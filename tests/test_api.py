"""Tests for handlers.api() with fake AWS clients, not AWS infrastructure."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
import base64
import json
import re
import unittest
from app import validator

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = (ROOT / "samples/errors.json").read_bytes()
NOW = 1_700_000_000
JID = "b" * 32


class FakeClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


def load_handlers(db, s3):
    boto = SimpleNamespace(client=lambda _name, *, config: s3,
                           resource=lambda _name, *, config: SimpleNamespace(Table=lambda _table: db))
    exc = ModuleType("botocore.exceptions")
    exc.ClientError = FakeClientError
    config = SimpleNamespace(Config=SimpleNamespace)
    spec = spec_from_file_location("api_handlers_under_test", ROOT / "app/handlers.py")
    handler = module_from_spec(spec)
    with patch.dict("sys.modules", {"boto3": boto, "botocore.exceptions": exc,
                                    "botocore.config": config, "validator": validator}):
        spec.loader.exec_module(handler)
    handler.time = SimpleNamespace(time=lambda: NOW)
    return handler


def post(body, encoded=False):
    return {"routeKey": "POST /jobs", "body": body, "isBase64Encoded": encoded}


def get(jid):
    return {"routeKey": "GET /jobs/{id}", "pathParameters": {"id": jid}}


class Api(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"UPLOAD_BUCKET": "sample-bucket", "JOBS_TABLE": "demo"})
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        self.db = Mock()
        self.db.put_item.side_effect = lambda **_: self.calls.append("dynamodb.put_item")
        self.s3 = Mock()
        self.s3.put_object.side_effect = lambda **_: self.calls.append("s3.put_object")
        self.api = load_handlers(self.db, self.s3).api

    def call(self, event):
        out = self.api(event, None)
        return out["statusCode"], json.loads(out["body"])

    def assert_no_side_effects(self):
        self.db.put_item.assert_not_called()
        self.s3.put_object.assert_not_called()

    def test_upload_registers_job_before_storing_input(self):
        cases = [("plain", post(SAMPLE.decode())),
                 ("base64", post(base64.b64encode(SAMPLE).decode(), encoded=True))]
        for name, event in cases:
            with self.subTest(body=name):
                self.calls.clear()
                self.db.reset_mock()
                self.s3.reset_mock()
                status, body = self.call(event)
                self.assertEqual(status, 202)
                self.assertRegex(body["id"], r"\A[0-9a-f]{32}\Z")
                self.assertEqual(body, {"id": body["id"], "state": "queued"})
                self.assertEqual(self.calls, ["dynamodb.put_item", "s3.put_object"])
                self.db.put_item.assert_called_once_with(
                    Item={"id": body["id"], "state": "queued", "expires": NOW + 86400})
                self.s3.put_object.assert_called_once_with(
                    Bucket="sample-bucket", Key=f"jobs/{body['id']}.json",
                    Body=SAMPLE, ContentType="application/json")

    def test_invalid_base64_is_rejected_without_side_effects(self):
        # "YWJj@" decodes to b"abc" if invalid characters are silently discarded.
        for payload in ["@@not-base64@@", "abc", "YWJj@"]:
            with self.subTest(payload=payload):
                self.assertEqual(self.call(post(payload, encoded=True)),
                                 (400, {"error": "INVALID_BODY"}))
        self.assert_no_side_effects()

    def test_empty_or_oversize_body_is_rejected_without_side_effects(self):
        cases = {"empty string": post(""), "missing body": {"routeKey": "POST /jobs"},
                 "empty base64": post("", encoded=True),
                 "oversize": post("a" * (validator.LIMIT + 1))}
        for name, event in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.call(event), (413, {"error": "FILE_SIZE"}))
        self.assert_no_side_effects()

    def test_s3_error_returns_upload_uncertain_with_job_id(self):
        def fail(**_):
            self.calls.append("s3.put_object")
            raise FakeClientError("ServiceUnavailable")
        self.s3.put_object.side_effect = fail
        status, body = self.call(post(SAMPLE.decode()))
        self.assertEqual(status, 503)
        registered = self.db.put_item.call_args.kwargs["Item"]["id"]
        self.assertEqual(body, {"error": "UPLOAD_UNCERTAIN", "id": registered})
        self.assertTrue(re.fullmatch(r"[0-9a-f]{32}", registered))
        self.assertEqual(self.calls, ["dynamodb.put_item", "s3.put_object"])
        # The queued job is kept for TTL cleanup, not deleted.
        self.db.delete_item.assert_not_called()

    def test_expired_job_is_not_found(self):
        for expires in [NOW, NOW - 1]:
            with self.subTest(expires=expires):
                self.db.get_item.return_value = {"Item": {"id": JID, "state": "completed",
                    "expires": expires, "reportJson": json.dumps(validator.validate(SAMPLE))}}
                self.assertEqual(self.call(get(JID)), (404, {"error": "NOT_FOUND"}))
                self.db.get_item.assert_called_with(Key={"id": JID}, ConsistentRead=True)

    def test_unexpired_job_returns_state_and_report(self):
        report = validator.validate(SAMPLE)
        self.db.get_item.return_value = {"Item": {"id": JID, "state": "completed",
            "expires": NOW + 1, "reportJson": json.dumps(report)}}
        self.assertEqual(self.call(get(JID)), (200, {"id": JID, "state": "completed", "report": report}))


if __name__ == "__main__":
    unittest.main()
