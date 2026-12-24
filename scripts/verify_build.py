"""Exercise only the downloaded SAM candidate, with synthetic input and local moto."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch

import yaml

ENTRY_POINTS = {"ApiFunction": "handlers.api", "WorkerFunction": "handlers.process"}
BUCKET = "synthetic-smoke-uploads"
TABLE = "synthetic-smoke-jobs"


def verify(root):
    root = root.resolve(strict=True)
    template = yaml.safe_load((root / "template.yaml").read_text(encoding="utf-8"))
    for name, entry in ENTRY_POINTS.items():
        resource = template["Resources"][name]
        props = resource["Properties"]
        if (resource["Type"] != "AWS::Serverless::Function" or props["Handler"] != entry
                or props["CodeUri"] != name):
            raise ValueError(f"Unexpected SAM entry point or CodeUri for {name}")
        directory = root / name
        for module in ("handlers.py", "validator.py", "idempotency.py"):
            path = directory / module
            if not path.is_file() or path.resolve() != path:
                raise ValueError(f"Missing or redirected module in {name}: {module}")
    # Each bundle has its own module cache. -I also ignores ambient PYTHONPATH.
    for name in ENTRY_POINTS:
        subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "--invoke"],
                       cwd=root / name, check=True)


def invoke():
    import boto3
    from moto import mock_aws

    os.environ.update(
        AWS_EC2_METADATA_DISABLED="true", AWS_DEFAULT_REGION="us-east-1",
        AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
        AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        JOBS_TABLE=TABLE, UPLOAD_BUCKET=BUCKET,
    )
    # Also block SDK transport if a call ever misses the moto interceptor.
    with patch("botocore.httpsession.URLLib3Session.send", side_effect=AssertionError("network")), mock_aws():
        sys.path.insert(0, str(Path.cwd()))
        import handlers
        import validator
        import idempotency

        for module in (handlers, validator, idempotency):
            if Path(module.__file__).resolve().parent != Path.cwd():
                raise ValueError("Unexpected source import")
        boto3.resource("dynamodb").create_table(
            TableName=TABLE, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET)
        model = s3.meta.service_model.operation_model("PutObject")
        assert "IfNoneMatch" in model.input_shape.members

        rows = [dict(id=key, prompt="_", choices=["x", "y"], answer=1)
                for key in ("x", "x", "z", "w")]
        del rows[2]["answer"]
        rows[3]["answer"] = 3
        raw = json.dumps({"questions": rows})
        post = {"routeKey": "POST /jobs", "body": raw, "headers": {"Idempotency-Key": "synthetic"}}
        created = handlers.api(post, None)
        assert created["statusCode"] == 202
        jid = json.loads(created["body"])["id"]
        assert json.loads(created["body"]) == {"id": jid, "state": "queued"}
        get = {"routeKey": "GET /jobs/{id}", "pathParameters": {"id": jid}}
        queued = handlers.api(get, None)
        assert queued["statusCode"] == 200 and json.loads(queued["body"]) == json.loads(created["body"])
        key = f"jobs/{jid}.json"
        assert s3.get_object(Bucket=BUCKET, Key=key)["Body"].read() == raw.encode()

        notice = {"Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": key}}}]}
        event = {"Records": [{"body": json.dumps(notice), "attributes": {"ApproximateReceiveCount": "1"}}]}
        handlers.process(event, None)
        handlers.process(event, None)
        result = handlers.api(get, None)
        assert result["statusCode"] == 200
        assert json.loads(result["body"]) == {
            "id": jid, "state": "completed",
            "report": {"count": 4, "errors": [
                {"item": 2, "code": "DUPLICATE_ID"},
                {"item": 3, "code": "ANSWER_REQUIRED"},
                {"item": 4, "code": "ANSWER_OUT_OF_RANGE"}]}}
        replay = handlers.api(post, None)
        assert replay["statusCode"] == 200 and json.loads(replay["body"]) == {"id": jid, "state": "completed"}
        print(f"{Path.cwd().name}: packaged POST, duplicate delivery, GET and keyed replay passed")

        # Drive the actual conditional failure write against moto. Derive the
        # receive budget independently from the built queue, not handler code.
        template = yaml.safe_load(Path("../template.yaml").read_text(encoding="utf-8"))
        resources = template["Resources"]
        limit = resources["WorkQueue"]["Properties"]["RedrivePolicy"]["maxReceiveCount"]
        post["headers"]["Idempotency-Key"] = "synthetic-retry"
        jid = json.loads(handlers.api(post, None)["body"])["id"]
        get["pathParameters"]["id"] = jid
        notice["Records"][0]["s3"]["object"]["key"] = f"jobs/{jid}.json"
        event["Records"][0]["body"] = json.dumps(notice)
        with patch.object(handlers, "validate", side_effect=TimeoutError("synthetic")):
            for attempt in range(1, limit + 1):
                event["Records"][0]["attributes"]["ApproximateReceiveCount"] = str(attempt)
                try:
                    handlers.process(event, None)
                except RuntimeError as exc:
                    assert str(exc) == "Worker record failed"
                else:
                    raise AssertionError("Worker acknowledged a failed delivery")
                expected = {"id": jid, "state": "queued" if attempt < limit else "failed"}
                assert json.loads(handlers.api(get, None)["body"]) == expected
        replay = handlers.api(post, None)
        assert replay["statusCode"] == 200 and json.loads(replay["body"]) == {"id": jid, "state": "failed"}
        print(f"{Path.cwd().name}: retry budget, failed state and keyed replay passed")

    verify_sdk_budget(handlers, template, get)


def verify_sdk_budget(handlers, template, get):
    """Inject transport timeouts below botocore's retry loop, outside moto."""
    from botocore.exceptions import ReadTimeoutError

    seconds = template["Globals"]["Function"]["Timeout"]
    cfg = handlers.SDK_CONFIG
    assert cfg.retries["total_max_attempts"] == 1
    assert 2 * (cfg.connect_timeout + cfg.read_timeout) + handlers.RETURN_MS / 1000 < seconds
    context = Mock()
    context.get_remaining_time_in_millis.return_value = seconds * 1000
    timeout = ReadTimeoutError(endpoint_url="https://synthetic.invalid")
    with patch("botocore.httpsession.URLLib3Session.send", side_effect=timeout) as send:
        result = handlers.api(get, context)
        assert result["statusCode"] == 503 and json.loads(result["body"])["error"] == "JOB_STORE_UNAVAILABLE"
        assert send.call_count == 1
        send.reset_mock()
        with patch.object(handlers, "table", return_value=Mock()):
            result = handlers.api({"routeKey": "POST /jobs", "body": "{}"}, context)
        assert result["statusCode"] == 503 and json.loads(result["body"])["error"] == "UPLOAD_UNCERTAIN"
        assert send.call_count == 1
    print(f"{Path.cwd().name}: single SDK attempts on DynamoDB and S3 timeouts passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--invoke"] and sys.flags.isolated:
        invoke()
    else:
        verify(Path(sys.argv[1]))
