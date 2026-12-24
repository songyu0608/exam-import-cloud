"""Offline contract for this specific SAM design. Run cfn-lint separately for schema checks."""
from pathlib import Path
import sys
import yaml


class CloudFormationLoader(yaml.SafeLoader):
    pass


def intrinsic(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {suffix: value}


CloudFormationLoader.add_multi_constructor("!", intrinsic)


# A new resource, ingress path or policy requires an explicit review, even when
# all the previously checked logical IDs still have their original properties.
RESOURCES = {
    "ApiLogs": ("AWS::Logs::LogGroup", {"RetentionInDays"}),
    "WorkerLogs": ("AWS::Logs::LogGroup", {"RetentionInDays"}),
    "Jobs": ("AWS::DynamoDB::Table", {
        "BillingMode", "AttributeDefinitions", "KeySchema", "TimeToLiveSpecification"}),
    "DeadLetter": ("AWS::SQS::Queue", {"SqsManagedSseEnabled", "MessageRetentionPeriod"}),
    "WorkQueue": ("AWS::SQS::Queue", {"SqsManagedSseEnabled", "VisibilityTimeout", "RedrivePolicy"}),
    "AllowS3Notification": ("AWS::SQS::QueuePolicy", {"Queues", "PolicyDocument"}),
    "Uploads": ("AWS::S3::Bucket", {
        "BucketName", "PublicAccessBlockConfiguration", "BucketEncryption",
        "LifecycleConfiguration", "NotificationConfiguration"}),
    "ValidatorApi": ("AWS::Serverless::HttpApi", {"DefaultRouteSettings"}),
    "ApiFunction": ("AWS::Serverless::Function", {"Handler", "Events", "Policies", "LoggingConfig"}),
    "WorkerFunction": ("AWS::Serverless::Function", {"Handler", "Events", "Policies", "LoggingConfig"}),
    "DeadLetterAlarm": ("AWS::CloudWatch::Alarm", {
        "AlarmActions", "AlarmDescription", "Namespace", "MetricName", "Dimensions", "Statistic",
        "Period", "EvaluationPeriods", "Threshold", "ComparisonOperator", "TreatMissingData"}),
}


def violations(template):
    failures = []

    def require(condition, message):
        if not condition:
            failures.append(message)

    resources = template.get("Resources", {})
    require(template.get("Transform") == "AWS::Serverless-2016-10-31", "Unexpected transform")
    require(set(resources) == set(RESOURCES),
            f"Unreviewed or missing resources: {sorted(set(resources) ^ set(RESOURCES))}")
    for name, (kind, fields) in RESOURCES.items():
        resource = resources.get(name, {})
        require(resource.get("Type") == kind, f"{name}: expected {kind}")
        # Embedded SAM Connectors generate policies outside Properties.Policies.
        keys = {"Type", "Properties"}
        if name == "Uploads":
            keys.add("DependsOn")
            require(resource.get("DependsOn") == "AllowS3Notification",
                    "Uploads must depend on AllowS3Notification")
        require(set(resource) == keys,
                f"{name}: unreviewed or missing resource keys: {sorted(set(resource) ^ keys)}")
        properties = resource.get("Properties")
        if not isinstance(properties, dict):
            failures.append(f"{name}: missing properties")
            continue
        require(set(properties) == fields,
                f"{name}: unreviewed or missing properties: {sorted(set(properties) ^ fields)}")
    if failures:
        return failures

    def props(name):
        return resources[name]["Properties"]

    globals_ = template.get("Globals", {})
    require(set(globals_) == {"HttpApi", "Function"} and
            globals_.get("HttpApi") == {"Auth": {"EnableIamAuthorizer": True}},
            "Globals must enable IAM and contain no other API settings")
    function = globals_.get("Function", {})
    require(set(function) == {"Runtime", "CodeUri", "Timeout", "Environment"} and
            function.get("Environment") == {"Variables": {
                "JOBS_TABLE": {"Ref": "Jobs"}, "UPLOAD_BUCKET": {"Ref": "Uploads"}}},
            "Check global function settings and resource bindings")
    require(props("Jobs")["TimeToLiveSpecification"] == {"AttributeName": "expires", "Enabled": True},
            "Jobs must expire on the expires attribute")

    bucket = props("Uploads")
    require(bucket["BucketName"] == {"Ref": "BucketName"}, "Uploads must match the queue policy source")
    require(all(bucket["PublicAccessBlockConfiguration"].get(key) is True for key in (
        "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"
    )), "Uploads must block all public access")
    require(bucket["BucketEncryption"].get("ServerSideEncryptionConfiguration") ==
            [{"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}],
            "Uploads must use SSE-S3")
    require(bucket["LifecycleConfiguration"] == {"Rules": [
        {"Id": "ExpireInputs", "Status": "Enabled", "ExpirationInDays": 1}
    ]}, "Uploads must expire after one day")
    require(bucket["NotificationConfiguration"] == {"QueueConfigurations": [{
        "Event": "s3:ObjectCreated:Put", "Queue": {"GetAtt": "WorkQueue.Arn"},
        "Filter": {"S3Key": {"Rules": [
            {"Name": "prefix", "Value": "jobs/"}, {"Name": "suffix", "Value": ".json"}]}}
    }]}, "Only upload PUTs under jobs/*.json may notify WorkQueue")

    routes = {"Submit": ("POST", "/jobs"), "Status": ("GET", "/jobs/{id}")}
    require(props("ApiFunction")["Events"] == {
        name: {"Type": "HttpApi", "Properties": {
            "ApiId": {"Ref": "ValidatorApi"}, "Path": path, "Method": method,
            "Auth": {"Authorizer": "AWS_IAM"}}}
        for name, (method, path) in routes.items()
    }, "Only Submit and Status with IAM are allowed")
    require(props("WorkerFunction")["Events"] == {
        "InputQueue": {"Type": "SQS", "Properties": {
            "Queue": {"GetAtt": "WorkQueue.Arn"}, "BatchSize": 1,
            "ScalingConfig": {"MaximumConcurrency": 2}}}
    }, "Worker must poll only WorkQueue with batch size 1 and concurrency 2")

    jobs = {"GetAtt": "Jobs.Arn"}
    inputs = {"Sub": "${Uploads.Arn}/jobs/*"}
    api = props("ApiFunction")
    worker = props("WorkerFunction")
    require(api["Handler"] == "handlers.api" and worker["Handler"] == "handlers.process",
            "Unexpected Lambda entry point")
    require(api["Policies"] == [{"Statement": [
        {"Effect": "Allow", "Action": ["dynamodb:PutItem", "dynamodb:GetItem"], "Resource": jobs},
        {"Effect": "Allow", "Action": "s3:PutObject", "Resource": inputs}
    ]}], "ApiFunction: permissions must match the scoped allowlist")
    require(worker["Policies"] == [
        {"SQSPollerPolicy": {"QueueName": {"GetAtt": "WorkQueue.QueueName"}}},
        {"Statement": [
            {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:UpdateItem"], "Resource": jobs},
            {"Effect": "Allow", "Action": "s3:GetObject", "Resource": inputs}
        ]}
    ], "WorkerFunction: permissions must match the scoped allowlist")

    queue = props("WorkQueue")
    require(queue["RedrivePolicy"] == {
        "deadLetterTargetArn": {"GetAtt": "DeadLetter.Arn"}, "maxReceiveCount": 3
    }, "WorkQueue must have the intended DLQ and retry limit")
    timeout = function.get("Timeout")
    require(queue["VisibilityTimeout"] == 120 and type(timeout) is int
            and 0 < timeout * 6 <= 120, "WorkQueue visibility must be 120s and >= 6x worker timeout")
    require(props("DeadLetter")["MessageRetentionPeriod"] == 345600, "DLQ must retain messages for four days")
    for name in ("WorkQueue", "DeadLetter"):
        require(props(name)["SqsManagedSseEnabled"] is True, f"{name}: encryption required")
    policy = props("AllowS3Notification")
    require(policy["Queues"] == [{"Ref": "WorkQueue"}] and
            policy["PolicyDocument"].get("Statement") == [{
                "Effect": "Allow", "Principal": {"Service": "s3.amazonaws.com"},
                "Action": "sqs:SendMessage", "Resource": {"GetAtt": "WorkQueue.Arn"},
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}},
                    "ArnEquals": {"aws:SourceArn": {"Sub": "arn:${AWS::Partition}:s3:::${BucketName}"}},
                }
            }], "S3 notification must restrict queue, source account and bucket")
    for name in ("Api", "Worker"):
        require(props(name + "Logs")["RetentionInDays"] == 14 and
                props(name + "Function")["LoggingConfig"] == {"LogGroup": {"Ref": name + "Logs"}},
                f"{name} must use its 14-day log group")
    topic = {"Ref": "DeadLetterTopicArn"}
    require(template.get("Parameters", {}).get("DeadLetterTopicArn", {}).get("Default") == "" and
            template.get("Conditions", {}).get("NotifyOnDeadLetter") == {"Not": [{"Equals": [topic, ""]}]},
            "DLQ notifications must be opt-in")
    alarm = props("DeadLetterAlarm")
    require({k: v for k, v in alarm.items() if k != "AlarmDescription"} == {
        "AlarmActions": {"If": ["NotifyOnDeadLetter", [topic], {"Ref": "AWS::NoValue"}]},
        "Namespace": "AWS/SQS", "MetricName": "ApproximateNumberOfMessagesVisible",
        "Dimensions": [{"Name": "QueueName", "Value": {"GetAtt": "DeadLetter.QueueName"}}],
        "Statistic": "Maximum", "Period": 60, "EvaluationPeriods": 1, "Threshold": 1,
        "ComparisonOperator": "GreaterThanOrEqualToThreshold", "TreatMissingData": "notBreaching"
    }, "DLQ alarm must detect one visible message")
    return failures


def load(path):
    return yaml.load(Path(path).read_text(encoding="utf-8"), Loader=CloudFormationLoader)


if __name__ == "__main__":
    problems = violations(load(sys.argv[1] if len(sys.argv) > 1 else "template.yaml"))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        sys.exit(1)
    print("Infrastructure security contract passed (offline)")
