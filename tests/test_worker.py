"""Tests use fake clients, not AWS infrastructure."""
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
import json
import unittest
from app import validator

ROOT = Path(__file__).resolve().parents[1]
JID = "a" * 32

class FakeClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code":code}}

def load_worker(db, s3):
    boto = SimpleNamespace(client=lambda _name, *, config: s3, resource=lambda _name, *, config: SimpleNamespace(Table=lambda _table: db))
    exc = ModuleType("botocore.exceptions")
    exc.ClientError = FakeClientError
    config = SimpleNamespace(Config=SimpleNamespace)
    spec = spec_from_file_location("handlers_under_test", ROOT/"app/handlers.py")
    handler = module_from_spec(spec)
    with patch.dict("sys.modules", {"boto3": boto, "botocore.exceptions": exc,
                                    "botocore.config": config, "validator": validator}):
        spec.loader.exec_module(handler)
    return handler

def event():
    notice = {"Records":[{"s3":{"bucket":{"name":"sample-bucket"},"object":{"key":f"jobs/{JID}.json"}}}]}
    return {"Records":[{"body":json.dumps(notice)}]}

class Worker(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict("os.environ", {"UPLOAD_BUCKET":"sample-bucket","JOBS_TABLE":"demo"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.job = {"id":JID,"state":"queued","expires":9999999999}
        self.db = Mock()
        self.db.get_item.side_effect = lambda **_: {"Item":dict(self.job)}
        self.s3 = Mock()
        self.s3.get_object.side_effect = lambda **_: {"Body":BytesIO((ROOT/"samples/errors.json").read_bytes())}
        self.worker = load_worker(self.db, self.s3)

    def test_duplicate_completed_notification_is_skipped(self):
        def update(**kwargs):
            self.assertIn("#s=:start",kwargs["ConditionExpression"])
            self.job["state"] = "completed"
        self.db.update_item.side_effect = update
        self.worker.process(event(),None)
        self.worker.process(event(),None)
        self.db.update_item.assert_called_once()
        self.s3.get_object.assert_called_once()

    def test_concurrent_write_condition_conflict_is_benign(self):
        self.db.update_item.side_effect = FakeClientError("ConditionalCheckFailedException")
        self.worker.process(event(),None)
        self.db.update_item.assert_called_once()

    def test_transient_read_error_is_not_swallowed_and_retry_succeeds(self):
        self.s3.get_object.side_effect = [FakeClientError("ServiceUnavailable"),
                                        {"Body":BytesIO((ROOT/"samples/errors.json").read_bytes())}]
        with self.assertRaisesRegex(RuntimeError, "Worker record failed"):
            self.worker.process(event(),None)
        self.db.update_item.assert_not_called()
        self.worker.process(event(),None)
        self.db.update_item.assert_called_once()
        raw = self.db.update_item.call_args.kwargs["ExpressionAttributeValues"][":report"]
        self.assertEqual(len(json.loads(raw)["errors"]),3)
