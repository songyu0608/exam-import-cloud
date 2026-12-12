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
from botocore.exceptions import ClientError
from validator import LIMIT, validate

try:
    import idempotency  # SAM packages app/ as the module root.
except ModuleNotFoundError:
    from app import idempotency  # Source-tree tests.

JOB = re.compile(r"[0-9a-f]{32}\Z")

def response(status, body):
    return {"statusCode": status, "headers": {"content-type": "application/json",
            "cache-control": "no-store"}, "body": json.dumps(body)}

def table():
    return boto3.resource("dynamodb").Table(os.environ["JOBS_TABLE"])

def create_if_absent(db, item, now=None):
    # Only reservations can be replaced at expiry. A job row is never reset.
    args = {"Item": item, "ConditionExpression": "attribute_not_exists(id)"}
    if now is not None:
        args["ConditionExpression"] += " OR #ttl <= :now"
        args["ExpressionAttributeNames"] = {"#ttl": "expires"}
        args["ExpressionAttributeValues"] = {":now": now}
    try:
        db.put_item(**args)
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False


def reserve(db, token, digest):
    """Bind the key to one generation. Repair a missing job after an interrupted POST."""
    for _ in range(3):
        now = int(time.time())
        reservation = {"id": token, "jobId": uuid4().hex, "digest": digest,
                       "expires": now + idempotency.LIFETIME}
        if not create_if_absent(db, reservation, now):
            reservation = db.get_item(Key={"id": token}, ConsistentRead=True).get("Item")
        if not reservation or reservation["expires"] <= int(time.time()):
            continue  # The reservation expired or was removed during the read.
        if reservation["digest"] != digest:
            return None, response(409, {"error": "IDEMPOTENCY_CONFLICT"})

        jid = reservation["jobId"]
        job = {"id": jid, "state": "queued", "expires": reservation["expires"]}
        if not create_if_absent(db, job):
            job = db.get_item(Key={"id": jid}, ConsistentRead=True).get("Item")
        if job and job["expires"] > int(time.time()):
            return job, None
    return None, response(503, {"error": "RESERVATION_BUSY"})


def upload_error(exc):
    if isinstance(exc, (ClientError, TimeoutError, ConnectionError)):
        return True
    # Also handle failed HTTP exchanges where no service response was received.
    from botocore.exceptions import ConnectionError as SDKConnectionError, HTTPClientError
    return isinstance(exc, (SDKConnectionError, HTTPClientError))


def submit(event, raw):
    keys = [value for name, value in (event.get("headers") or {}).items()
            if name.lower() == "idempotency-key"]
    try:
        identity = idempotency.identify(keys, raw)
    except ValueError:
        return response(400, {"error": "INVALID_IDEMPOTENCY_KEY"})

    db = table()
    if identity:
        job, error = reserve(db, *identity)
        if error:
            return error
        jid = job["id"]
        if job["state"] == "completed":
            return response(200, {"id": jid, "state": "completed"})
    else:
        jid = uuid4().hex
        db.put_item(Item={"id": jid, "state": "queued",
                          "expires": int(time.time()) + idempotency.LIFETIME})

    options = {"IfNoneMatch": "*"} if identity else {}
    try:
        boto3.client("s3").put_object(Bucket=os.environ["UPLOAD_BUCKET"],
                                     Key=f"jobs/{jid}.json", Body=raw,
                                     ContentType="application/json", **options)
    except Exception as exc:
        # A collision on the immutable job path means an earlier PUT committed.
        exists = (identity and isinstance(exc, ClientError)
                  and exc.response["Error"]["Code"] in ("PreconditionFailed", "412"))
        if not exists:
            if not upload_error(exc):
                raise
            return response(503, {"error": "UPLOAD_UNCERTAIN", "id": jid})
    return response(202, {"id": jid, "state": "queued"})


def api(event, context):
    route = event["routeKey"]
    if route == "POST /jobs":
        body = event.get("body") or ""
        try:
            raw = base64.b64decode(body, validate=True) if event.get("isBase64Encoded") else body.encode()
        except (ValueError, binascii.Error):
            return response(400, {"error": "INVALID_BODY"})
        if not 0 < len(raw) <= LIMIT:
            return response(413, {"error": "FILE_SIZE"})
        return submit(event, raw)
    if route == "GET /jobs/{id}":
        jid = (event.get("pathParameters") or {}).get("id", "")
        if not JOB.fullmatch(jid):
            return response(404, {"error": "NOT_FOUND"})
        item = table().get_item(Key={"id": jid}, ConsistentRead=True).get("Item")
        if not item or item["expires"] <= int(time.time()):
            return response(404, {"error": "NOT_FOUND"})
        out = {"id": jid, "state": item["state"]}
        if "reportJson" in item:
            out["report"] = json.loads(item["reportJson"])
        return response(200, out)
    return response(404, {"error": "NOT_FOUND"})

def store_once(db, jid, report):
    try:
        db.update_item(Key={"id": jid}, UpdateExpression="SET #s=:end, reportJson=:report",
                       ConditionExpression="attribute_exists(id) AND #s=:start AND expires > :now",
                       ExpressionAttributeNames={"#s": "state"},
                       ExpressionAttributeValues={":end": "completed", ":start": "queued",
                           ":report": json.dumps(report), ":now": int(time.time())})
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise

def process(event, context):
    db, s3 = table(), boto3.client("s3")
    bucket = os.environ["UPLOAD_BUCKET"]
    for msg in event["Records"]:
        notification = json.loads(msg["body"])
        if notification.get("Event") == "s3:TestEvent":
            continue
        for record in notification["Records"]:
            info = record["s3"]
            key = unquote_plus(info["object"]["key"])
            m = re.fullmatch(r"jobs/([0-9a-f]{32})\.json", key)
            if info["bucket"]["name"] != bucket or not m:
                raise ValueError("Unexpected object notification")
            jid = m[1]
            item = db.get_item(Key={"id": jid}, ConsistentRead=True).get("Item")
            if not item or item["state"] != "queued" or item["expires"] <= int(time.time()):
                continue
            # Bound reads independently of the API upload limit.
            body = s3.get_object(Bucket=bucket, Key=key)["Body"]
            try:
                chunks, size = [], 0
                while size <= LIMIT:
                    chunk = body.read(LIMIT + 1 - size)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
            finally:
                body.close()
            store_once(db, jid, validate(b"".join(chunks)))

