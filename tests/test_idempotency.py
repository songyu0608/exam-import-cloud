"""Application tests. The fakes implement only the conditional operations below."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, Lock
from unittest.mock import patch
import base64
import json
import unittest

from tests.test_api import FakeClientError, NOW, SAMPLE, get, load_handlers, post


def submit(key, raw=SAMPLE, encoded=False):
    body = base64.b64encode(raw).decode() if encoded else raw.decode()
    event = post(body, encoded)
    if key is not None:
        event["headers"] = {"Idempotency-Key": key}
    return event


class Table:
    """Check the expressions emitted by the app and model them under a lock."""
    def __init__(self):
        self.rows = {}
        self.lock = Lock()
        self.writes = 0
        self.interrupt_job = False

    def put_item(self, *, Item, ConditionExpression=None, **params):
        key = Item["id"]
        with self.lock:
            current = self.rows.get(key)
            if key.startswith("request#"):
                assert ConditionExpression == "attribute_not_exists(id) OR #ttl <= :now"
                assert params["ExpressionAttributeNames"] == {"#ttl": "expires"}
                now = params["ExpressionAttributeValues"][":now"]
                if current and current["expires"] > now:
                    raise FakeClientError("ConditionalCheckFailedException")
            elif ConditionExpression is not None:
                assert ConditionExpression == "attribute_not_exists(id)"
                if self.interrupt_job:
                    self.interrupt_job = False
                    raise FakeClientError("ServiceUnavailable")
                if current:
                    raise FakeClientError("ConditionalCheckFailedException")
            self.rows[key] = dict(Item)

    def get_item(self, *, Key, ConsistentRead):
        assert ConsistentRead is True
        with self.lock:
            current = self.rows.get(Key["id"])
            return {"Item": dict(current)} if current else {}

    def update_item(self, *, Key, ConditionExpression, ExpressionAttributeValues, **params):
        assert ConditionExpression == "attribute_exists(id) AND #s=:start AND expires > :now"
        values = ExpressionAttributeValues
        with self.lock:
            row = self.rows.get(Key["id"])
            if not row or row["state"] != values[":start"] or row["expires"] <= values[":now"]:
                raise FakeClientError("ConditionalCheckFailedException")
            row["state"] = values[":end"]
            if ":report" in values:
                row["reportJson"] = values[":report"]
            self.writes += 1

    def jobs(self):
        return [row for row in self.rows.values() if "state" in row]


class Objects:
    def __init__(self):
        self.blobs = {}
        self.lock = Lock()
        self.fault = None
        self.puts = 0
        self.commits = 0

    def put_object(self, *, Key, Body, IfNoneMatch=None, **params):
        with self.lock:
            self.puts += 1
            fault, self.fault = self.fault, None
            if fault == "before":
                raise FakeClientError("ServiceUnavailable")
            if fault == "concurrent":
                raise FakeClientError("ConditionalRequestConflict")
            if IfNoneMatch == "*" and Key in self.blobs:
                raise FakeClientError("PreconditionFailed")
            self.blobs[Key] = Body
            self.commits += 1
            if fault == "after":
                raise TimeoutError("write committed, response lost")

    def get_object(self, *, Key, **params):
        return {"Body": BytesIO(self.blobs[Key])}


class KeyedUpload(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "UPLOAD_BUCKET": "sample-bucket", "JOBS_TABLE": "demo",
        }))
        self.db, self.s3 = Table(), Objects()
        self.h = load_handlers(self.db, self.s3)

    def call(self, event):
        out = self.h.api(event, None)
        return out["statusCode"], json.loads(out["body"])

    def notify(self, jid):
        notice = {"Records": [{"s3": {
            "bucket": {"name": "sample-bucket"}, "object": {"key": f"jobs/{jid}.json"}
        }}]}
        self.h.process({"Records": [{"body": json.dumps(notice)}]}, None)

    def check_recovery(self, fault, committed):
        self.s3.fault = fault
        code, error = self.call(submit("attempt-1"))
        jid = error["id"]
        self.assertEqual((code, error["error"]), (503, "UPLOAD_UNCERTAIN"))
        self.assertEqual(self.s3.commits, committed)
        self.assertEqual(self.call(get(jid))[1]["state"], "queued")
        self.assertEqual(self.call(submit("attempt-1")), (202, {"id": jid, "state": "queued"}))
        self.assertEqual(len(self.db.jobs()), 1)
        self.assertEqual((self.s3.commits, self.s3.puts), (1, 2))
        self.notify(jid)
        self.notify(jid)
        status, job = self.call(get(jid))
        self.assertEqual((status, job["state"]), (200, "completed"))
        self.assertEqual(job["report"]["count"], 4)
        self.assertEqual(len(job["report"]["errors"]), 3)
        self.assertEqual(self.db.writes, 1)

    def test_retry_repairs_failure_before_put(self):
        self.check_recovery("before", 0)

    def test_retry_after_lost_reply_does_not_rewrite_object(self):
        self.check_recovery("after", 1)

    def test_s3_conditional_conflict_is_retryable_not_a_digest_conflict(self):
        self.check_recovery("concurrent", 0)

    def test_result_completed_before_retry_is_preserved(self):
        self.s3.fault = "after"
        _, error = self.call(submit("attempt"))
        jid = error["id"]
        self.notify(jid)
        before = self.call(get(jid))
        self.assertEqual(self.call(submit("attempt")), (200, {"id": jid, "state": "completed"}))
        self.assertEqual(self.call(submit("attempt", SAMPLE + b" ")),
                         (409, {"error": "IDEMPOTENCY_CONFLICT"}))
        self.assertEqual(self.call(get(jid)), before)
        self.assertEqual((self.s3.puts, self.db.writes), (1, 1))

    def test_concurrent_same_key_one_job_and_one_object(self):
        barrier = Barrier(8, timeout=5)

        def upload(_):
            barrier.wait()
            return self.call(submit("shared"))

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(upload, range(8)))
        self.assertEqual({code for code, _ in results}, {202})
        self.assertEqual(len({body["id"] for _, body in results}), 1)
        self.assertEqual((len(self.db.jobs()), self.s3.commits), (1, 1))

    def test_competing_payloads_only_one_wins(self):
        barrier = Barrier(2, timeout=5)

        def upload(raw):
            barrier.wait()
            return self.call(submit("shared", raw))[0], raw

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(upload, [SAMPLE, b"{}"]))
        self.assertEqual(sorted(status for status, _ in results), [202, 409])
        winner = next(raw for status, raw in results if status == 202)
        self.assertEqual(list(self.s3.blobs.values()), [winner])
        self.assertEqual(len(self.db.jobs()), 1)

    def test_attempts_and_decoded_bytes(self):
        first = self.call(submit("one"))[1]["id"]
        replay = submit("one", encoded=True)
        replay["headers"] = {"idempotency-key": "one"}
        self.assertEqual(self.call(replay)[1]["id"], first)
        others = [self.call(submit(k))[1]["id"] for k in ("two", None, None)]
        self.assertEqual(len(set([first] + others)), 4)
        self.assertEqual(len(self.db.jobs()), 4)
        self.assertNotIn('"one"', json.dumps(self.db.rows))

    def test_expiry_uses_new_id_even_before_physical_deletion(self):
        old = self.call(submit("attempt"))[1]["id"]
        self.h.time.time = lambda: NOW + 86399
        self.assertEqual(self.call(submit("attempt"))[1]["id"], old)
        self.assertEqual(self.call(submit("attempt", b"{}"))[0], 409)
        self.h.time.time = lambda: NOW + 86400
        status, fresh = self.call(submit("attempt", b"{}"))
        self.assertEqual(status, 202)
        self.assertNotEqual(fresh["id"], old)
        self.assertEqual(self.call(get(old))[0], 404)
        self.notify(old)
        self.assertEqual(self.call(get(fresh["id"]))[1]["state"], "queued")
        self.assertEqual(self.db.writes, 0)

    def test_retry_repairs_reservation_without_job(self):
        self.db.interrupt_job = True
        self.assertEqual(self.call(submit("attempt")), (503, {"error": "JOB_STORE_UNAVAILABLE"}))
        self.assertEqual(self.s3.puts, 0)
        reserved = next(iter(self.db.rows.values()))["jobId"]
        self.assertEqual(self.call(submit("attempt"))[1]["id"], reserved)
        self.assertEqual((len(self.db.jobs()), self.s3.commits), (1, 1))

    def test_invalid_key_is_rejected_before_side_effects(self):
        for key in ("", "a b", "a,b", "k" * 129):
            with self.subTest(key=key):
                self.assertEqual(self.call(submit(key)), (400, {"error": "INVALID_IDEMPOTENCY_KEY"}))
        self.assertEqual((self.db.rows, self.s3.puts), ({}, 0))
