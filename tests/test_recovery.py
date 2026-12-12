"""Exercise both possible outcomes of an ambiguous upload, using fakes only."""
from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch

from tests.test_api import FakeClientError, NOW, SAMPLE, get, load_handlers, post


def message(notification):
    """Wrap an S3 notification in the body of a synthetic SQS record."""
    return {"body": json.dumps(notification)}


TEST_NOTICE = message({"Event": "s3:TestEvent", "Bucket": "sample-bucket"})


class Recovery(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "UPLOAD_BUCKET": "sample-bucket", "JOBS_TABLE": "demo",
        }))
        self.db, self.s3 = Mock(), Mock()
        self.handlers = load_handlers(self.db, self.s3)

    def call(self, event):
        response = self.handlers.api(event, None)
        return response["statusCode"], json.loads(response["body"])

    def uncertain_upload(self):
        self.s3.put_object.side_effect = FakeClientError("ServiceUnavailable")
        status, body = self.call(post(SAMPLE.decode()))
        item = dict(self.db.put_item.call_args.kwargs["Item"])
        self.assertEqual(status, 503)
        self.assertEqual(body, {"error": "UPLOAD_UNCERTAIN", "id": item["id"]})
        self.db.get_item.return_value = {"Item": item}
        return item

    def test_no_notification_after_503_leaves_job_queued_until_expiry(self):
        job = self.uncertain_upload()
        jid = job["id"]
        for elapsed in (0, 86399, 86400):
            with self.subTest(elapsed=elapsed):
                self.handlers.time.time = lambda: NOW + elapsed
                expected = ((200, {"id": jid, "state": "queued"}) if elapsed < 86400
                            else (404, {"error": "NOT_FOUND"}))
                self.assertEqual(self.call(get(jid)), expected)
                self.db.get_item.assert_called_with(Key={"id": jid}, ConsistentRead=True)
        self.s3.put_object.assert_called_once()
        self.db.update_item.assert_not_called()

    def test_notification_after_503_can_complete_the_original_job(self):
        job = self.uncertain_upload()
        jid = job["id"]
        self.assertEqual(self.call(get(jid)), (200, {"id": jid, "state": "queued"}))
        # Simulate a write that succeeded despite the error seen by the API.
        key = f"jobs/{jid}.json"
        self.s3.get_object.return_value = {"Body": BytesIO(SAMPLE)}
        notice = message({"Records": [{"s3": {
            "bucket": {"name": "sample-bucket"}, "object": {"key": key},
        }}]})
        self.handlers.process({"Records": [TEST_NOTICE, notice]}, None)
        self.s3.get_object.assert_called_once_with(Bucket="sample-bucket", Key=key)
        self.db.update_item.assert_called_once()
        update = self.db.update_item.call_args.kwargs
        self.assertEqual(update["Key"], {"id": jid})
        # Reflect the worker's requested update in the fake, without emulating DynamoDB.
        values = update["ExpressionAttributeValues"]
        job.update(state=values[":end"], reportJson=values[":report"])
        status, result = self.call(get(jid))
        self.assertEqual((status, result["id"], result["state"]), (200, jid, "completed"))
        self.assertEqual(result["report"]["count"], 4)
        self.assertEqual(len(result["report"]["errors"]), 3)
        self.db.put_item.assert_called_once()

    def test_s3_test_event_has_no_job_or_object_io(self):
        self.handlers.process({"Records": [TEST_NOTICE]}, None)
        self.assertEqual(self.db.mock_calls, [])
        self.assertEqual(self.s3.mock_calls, [])

    def test_unrecognized_event_without_records_still_fails(self):
        with self.assertRaises(KeyError):
            self.handlers.process({"Records": [message({"Event": "unknown"})]}, None)
        self.assertEqual(self.db.mock_calls, [])
        self.assertEqual(self.s3.mock_calls, [])
