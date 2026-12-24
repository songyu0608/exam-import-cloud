"""Synthetic job state transitions and service errors. No AWS SDK or account required."""
from contextlib import redirect_stdout
from io import StringIO
import json
from unittest import TestCase
from unittest.mock import patch

from tests.test_api import FakeClientError, JID, NOW, get, load_handlers, post
from tests.test_idempotency import Table, Objects, submit

BUCKET = "sample-bucket"


def delivery(*jobs, attempt="3", bucket=BUCKET):
    records = [{"s3": {"bucket": {"name": bucket}, "object": {"key": f"jobs/{jid}.json"}}}
               for jid in jobs]
    msg = {"body": json.dumps({"Records": records})}
    if attempt is not None:
        msg["attributes"] = {"ApproximateReceiveCount": attempt}
    return {"Records": [msg]}


class Failures(TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"JOBS_TABLE": "demo", "UPLOAD_BUCKET": BUCKET}))
        self.logs = self.enterContext(redirect_stdout(StringIO()))
        self.db, self.s3 = Table(), Objects()
        self.h = load_handlers(self.db, self.s3)

    def call(self, event):
        result = self.h.api(event, None)
        return result["statusCode"], json.loads(result["body"])

    def queue(self, key="synthetic-key"):
        status, body = self.call(submit(key, b"{}"))
        self.assertEqual(status, 202)
        return body["id"]

    def fail_delivery(self, *jobs, **options):
        with self.assertRaisesRegex(RuntimeError, "^Worker record failed$") as raised:
            self.h.process(delivery(*jobs, **options), None)
        self.assertIsNone(raised.exception.__context__)

    def test_retry_budget_and_keyed_replay(self):
        jid = self.queue()
        with patch.object(self.s3, "get_object", side_effect=FakeClientError("sensitive-detail")):
            for count in (None, "invalid", "1", "2"):
                self.fail_delivery(jid, attempt=count)
                self.assertEqual(self.call(get(jid)), (200, {"id": jid, "state": "queued"}))
            self.fail_delivery(jid)
        self.h.process(delivery(jid), None)
        expected = (200, {"id": jid, "state": "failed"})
        self.assertEqual(self.call(get(jid)), expected)
        self.assertEqual(self.call(submit("synthetic-key", b"{}")), expected)
        self.assertEqual(self.call(submit("synthetic-key", b"[]"))[0], 409)
        self.assertEqual((self.s3.puts, self.db.writes), (1, 1))
        self.assertNotEqual(self.queue("another-key"), jid)
        lines = [json.loads(line) for line in self.logs.getvalue().splitlines()]
        self.assertEqual(lines[-1], {"event": "job_failed", "job_id": jid, "receives": 3})
        self.assertNotIn("synthetic-key", self.logs.getvalue())
        self.assertNotIn("sensitive-detail", self.logs.getvalue())

    def test_sibling_record_completes_on_final_attempt(self):
        a, b = self.queue(), self.queue("other")
        del self.s3.blobs[f"jobs/{a}.json"]
        self.fail_delivery(a, b)
        self.assertEqual(self.call(get(a))[1]["state"], "failed")
        self.assertEqual(self.call(get(b))[1]["state"], "completed")

    def test_failure_cannot_replace_concurrent_completion(self):
        jid = self.queue()

        def lose_race(**kwargs):
            self.db.rows[jid].update(state="completed", reportJson="{}")
            raise TimeoutError()

        with patch.object(self.s3, "get_object", side_effect=lose_race):
            self.fail_delivery(jid)
        self.assertEqual(self.call(get(jid)), (200, {"id": jid, "state": "completed", "report": {}}))
        self.assertIn("job_unchanged", self.logs.getvalue())

    def test_expiry_during_processing_prevents_failure_update(self):
        jid = self.queue()

        def expire(**kwargs):
            self.h.time.time = lambda: NOW + 86400
            raise TimeoutError()

        with patch.object(self.s3, "get_object", side_effect=expire):
            self.fail_delivery(jid)
        self.assertEqual(self.call(get(jid))[0], 404)
        self.assertEqual(self.db.writes, 0)

    def test_db_outage_does_not_ack_or_claim_a_failure_update(self):
        jid = self.queue()
        with patch.object(self.db, "update_item", side_effect=FakeClientError("ServiceUnavailable")) as update:
            self.fail_delivery(jid)
            self.assertEqual(update.call_count, 2)
        self.assertIn("job_failure_unrecorded", self.logs.getvalue())
        self.assertEqual(self.call(get(jid))[1]["state"], "queued")

    def test_unknown_or_untrusted_record_cannot_mark_a_job(self):
        jid = self.queue()
        self.fail_delivery(jid, bucket="other-bucket")
        self.fail_delivery("invalid")
        self.h.process(delivery(JID), None)
        self.assertEqual(self.db.writes, 0)

    def test_api_maps_only_transient_db_failures(self):
        for method, event in (("get_item", get(JID)), ("put_item", post("{}")),
                              ("put_item", submit("synthetic-key", b"{}"))):
            for fault in (TimeoutError(), FakeClientError("ThrottlingException"),
                          FakeClientError("ProvisionedThroughputExceededException"),
                          FakeClientError("InternalServerError")):
                with self.subTest(method=method, fault=fault), patch.object(self.db, method, side_effect=fault):
                    self.assertEqual(self.call(event), (503, {"error": "JOB_STORE_UNAVAILABLE"}))
            with patch.object(self.db, method, side_effect=FakeClientError("AccessDeniedException")):
                with self.assertRaises(FakeClientError):
                    self.call(event)
        self.assertEqual(self.s3.puts, 0)
