"""SAM deployment handlers. The AWS API is IAM-authenticated, not a public upload UI."""
import base64
import binascii
import json
import os
import re
import time
from urllib.parse import unquote_plus
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from validator import LIMIT, validate

try:
    import idempotency  # SAM packages app/ as the module root.
except ModuleNotFoundError:
    from app import idempotency  # Source-tree tests.

JOB = re.compile(r"[0-9a-f]{32}\Z")

# Keep this aligned with WorkQueue.RedrivePolicy.maxReceiveCount.
MAX_RECEIVES = 3
RETRYABLE_DB_ERRORS = {
    "ProvisionedThroughputExceededException", "ThrottlingException", "RequestLimitExceeded",
    "ServiceUnavailable", "InternalServerError", "RequestTimeout", "RequestTimeoutException",
    "TransactionConflictException",
}


# A transport stall should fail this invocation before Lambda's 15s deadline.
# The caller (same key) and SQS own retries. Never multiply them inside the SDK.
SDK_CONFIG = Config(connect_timeout=1, read_timeout=1,
                    retries={"mode": "standard", "total_max_attempts": 1})
REQUEST_MS = 1000 * (SDK_CONFIG.connect_timeout + SDK_CONFIG.read_timeout)
RETURN_MS = 1000

DENIED = {"AccessDenied", "AccessDeniedException", "403"}
LOGGABLE_CODES = RETRYABLE_DB_ERRORS | DENIED | {
    "NoSuchKey", "NoSuchBucket", "ResourceNotFoundException", "ValidationException",
    "SlowDown", "InternalError", "ConditionalRequestConflict", "InvalidObjectState",
    "InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "KMSAccessDeniedException",
}
LOGGABLE_EXCEPTIONS = {
    "TypeError", "KeyError", "AttributeError", "ValueError", "RuntimeError", "OSError",
    "ConnectionError", "TimeoutError", "EndpointConnectionError", "ConnectTimeoutError",
    "ReadTimeoutError", "HTTPClientError", "ConnectionClosedError", "IncompleteReadError",
}


def safe_cause(exc):
    # Neither service error strings nor dynamically named exception types are trusted.
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code")
        return {"exception": "ClientError",
                "aws_code": code if isinstance(code, str) and code in LOGGABLE_CODES else "Unknown"}
    name = type(exc).__name__
    return {"exception": name if name in LOGGABLE_EXCEPTIONS else "Other"}


def io_call(context, operation, *args, reserve_write=False, **params):
    # Use the remaining invocation time across reservation loops and sibling
    # records. Socket inactivity timeouts alone do not bound the whole handler.
    required = RETURN_MS + REQUEST_MS * (2 if reserve_write else 1)
    if context is not None and context.get_remaining_time_in_millis() < required:
        raise TimeoutError("Insufficient invocation budget")
    return operation(*args, **params)


def log_event(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def response(status, body):
    return {"statusCode": status, "headers": {"content-type": "application/json",
            "cache-control": "no-store"}, "body": json.dumps(body)}


def table():
    return boto3.resource("dynamodb", config=SDK_CONFIG).Table(os.environ["JOBS_TABLE"])


def create_if_absent(context, db, item, now=None):
    # Only reservations can be replaced at expiry. A job row is never reset.
    args = {"Item": item, "ConditionExpression": "attribute_not_exists(id)"}
    if now is not None:
        args["ConditionExpression"] += " OR #ttl <= :now"
        args["ExpressionAttributeNames"] = {"#ttl": "expires"}
        args["ExpressionAttributeValues"] = {":now": now}
    try:
        io_call(context, db.put_item, **args)
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False


def reserve(context, db, token, digest):
    """Bind the key to one generation. Repair a missing job after an interrupted POST."""
    for _ in range(3):
        now = int(time.time())
        reservation = {"id": token, "jobId": uuid4().hex, "digest": digest,
                       "expires": now + idempotency.LIFETIME}
        if not create_if_absent(context, db, reservation, now):
            reservation = io_call(context, db.get_item, Key={"id": token}, ConsistentRead=True).get("Item")
        if not reservation or reservation["expires"] <= int(time.time()):
            continue  # The reservation expired or was removed during the read.
        if reservation["digest"] != digest:
            return None, response(409, {"error": "IDEMPOTENCY_CONFLICT"})

        jid = reservation["jobId"]
        job = {"id": jid, "state": "queued", "expires": reservation["expires"]}
        if not create_if_absent(context, db, job):
            job = io_call(context, db.get_item, Key={"id": jid}, ConsistentRead=True).get("Item")
        if job and job["expires"] > int(time.time()):
            return job, None
    return None, response(503, {"error": "RESERVATION_BUSY"})


def transport_error(exc):
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    # Also handle failed HTTP exchanges where no service response was received.
    from botocore.exceptions import ConnectionError as SDKConnectionError, HTTPClientError
    return isinstance(exc, (SDKConnectionError, HTTPClientError))


def submit(event, raw, context):
    keys = [value for name, value in (event.get("headers") or {}).items()
            if name.lower() == "idempotency-key"]
    try:
        identity = idempotency.identify(keys, raw)
    except ValueError:
        return response(400, {"error": "INVALID_IDEMPOTENCY_KEY"})

    db = table()
    if identity:
        job, error = reserve(context, db, *identity)
        if error:
            return error
        jid = job["id"]
        if job["state"] in ("completed", "failed"):
            return response(200, {"id": jid, "state": job["state"]})
    else:
        jid = uuid4().hex
        io_call(context, db.put_item, Item={
            "id": jid, "state": "queued", "expires": int(time.time()) + idempotency.LIFETIME})

    options = {"IfNoneMatch": "*"} if identity else {}
    try:
        s3 = boto3.client("s3", config=SDK_CONFIG)
        io_call(context, s3.put_object, Bucket=os.environ["UPLOAD_BUCKET"],
                Key=f"jobs/{jid}.json", Body=raw, ContentType="application/json", **options)
    except Exception as exc:
        if isinstance(exc, ClientError) and exc.response["Error"]["Code"] in DENIED:
            # This PUT was rejected. An earlier same-key attempt may have succeeded.
            log_event("upload_access_denied", job_id=jid, **safe_cause(exc))
            return response(500, {"error": "UPLOAD_ACCESS_DENIED", "id": jid})
        # A collision on the immutable job path means an earlier PUT committed.
        exists = (identity and isinstance(exc, ClientError)
                  and exc.response["Error"]["Code"] in ("PreconditionFailed", "412"))
        if not exists:
            if not isinstance(exc, ClientError) and not transport_error(exc):
                raise
            log_event("upload_uncertain", job_id=jid, **safe_cause(exc))
            return response(503, {"error": "UPLOAD_UNCERTAIN", "id": jid})
    return response(202, {"id": jid, "state": "queued"})


def api(event, context):
    try:
        return handle_request(event, context)
    except ClientError as exc:
        # S3 uncertainty and expected conditional conflicts are handled at the call sites.
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if exc.response["Error"]["Code"] not in RETRYABLE_DB_ERRORS and not 500 <= status < 600:
            raise
        cause = safe_cause(exc)
    except Exception as exc:
        if not transport_error(exc):
            raise
        cause = safe_cause(exc)
    log_event("job_store_unavailable", **cause)
    return response(503, {"error": "JOB_STORE_UNAVAILABLE"})


def handle_request(event, context):
    route = event["routeKey"]
    if route == "POST /jobs":
        body = event.get("body") or ""
        try:
            raw = base64.b64decode(body, validate=True) if event.get("isBase64Encoded") else body.encode()
        except (ValueError, binascii.Error):
            return response(400, {"error": "INVALID_BODY"})
        if not 0 < len(raw) <= LIMIT:
            return response(413, {"error": "FILE_SIZE"})
        return submit(event, raw, context)
    if route == "GET /jobs/{id}":
        jid = (event.get("pathParameters") or {}).get("id", "")
        if not JOB.fullmatch(jid):
            return response(404, {"error": "NOT_FOUND"})
        item = io_call(context, table().get_item, Key={"id": jid}, ConsistentRead=True).get("Item")
        if not item or item["expires"] <= int(time.time()):
            return response(404, {"error": "NOT_FOUND"})
        out = {"id": jid, "state": item["state"]}
        if "reportJson" in item:
            out["report"] = json.loads(item["reportJson"])
        return response(200, out)
    return response(404, {"error": "NOT_FOUND"})


def finish_once(context, db, jid, state, report=None):
    expression = "SET #s=:end"
    values = {":end": state, ":start": "queued", ":now": int(time.time())}
    if state == "completed":
        expression += ", reportJson=:report"
        values[":report"] = json.dumps(report)
    try:
        io_call(context, db.update_item, Key={"id": jid}, UpdateExpression=expression,
                ConditionExpression="attribute_exists(id) AND #s=:start AND expires > :now",
                ExpressionAttributeNames={"#s": "state"}, ExpressionAttributeValues=values)
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False  # Expired, deleted, or already finalized by a concurrent delivery.


def validate_object(context, s3, bucket, key):
    # Bound reads independently of the API upload limit.
    body = io_call(context, s3.get_object, Bucket=bucket, Key=key, reserve_write=True)["Body"]
    try:
        chunks, size = [], 0
        while size <= LIMIT:
            chunk = io_call(context, body.read, min(65536, LIMIT + 1 - size), reserve_write=True)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    finally:
        body.close()
    return validate(b"".join(chunks))


def process_record(context, db, s3, bucket, record, receives):
    jid = None
    try:
        info = record["s3"]
        key = unquote_plus(info["object"]["key"])
        match = re.fullmatch(r"jobs/([0-9a-f]{32})\.json", key)
        if info["bucket"]["name"] != bucket or not match:
            raise ValueError("Unexpected object notification")
        jid = match[1]
        job = io_call(context, db.get_item, Key={"id": jid},
                      ConsistentRead=True, reserve_write=True).get("Item")
        if not job or job["state"] != "queued" or job["expires"] <= int(time.time()):
            return
        report = validate_object(context, s3, bucket, key)
        if finish_once(context, db, jid, "completed", report):
            log_event("job_completed", job_id=jid, receives=receives)
    except Exception as exc:
        if jid is None:
            log_event("worker_invalid_record", receives=receives, **safe_cause(exc))
            raise
        details = {"job_id": jid, "receives": receives, **safe_cause(exc)}
        if receives < MAX_RECEIVES:
            log_event("worker_retry", **details)
        else:
            # A receive count is a retry budget signal, not proof of DLQ delivery.
            try:
                updated = finish_once(context, db, jid, "failed")
            except Exception as write_error:
                log_event("job_failure_unrecorded", write_error=safe_cause(write_error), **details)
            else:
                log_event("job_failed" if updated else "job_unchanged", **details)
        raise  # Never acknowledge the failed message, even if the marker succeeded.


def process(event, context):
    db, s3 = table(), boto3.client("s3", config=SDK_CONFIG)
    bucket = os.environ["UPLOAD_BUCKET"]
    for msg in event["Records"]:
        notification = json.loads(msg["body"])
        if notification.get("Event") == "s3:TestEvent":
            continue
        count = msg.get("attributes", {}).get("ApproximateReceiveCount", "")
        receives = int(count) if isinstance(count, str) and count.isdecimal() else 0
        # BatchSize is one SQS message, but a notification can have sibling records.
        failed = False
        for record in notification["Records"]:
            try:
                process_record(context, db, s3, bucket, record, receives)
            except Exception:
                failed = True
        if failed:
            # Avoid forwarding SDK response text to the runtime log.
            raise RuntimeError("Worker record failed")
