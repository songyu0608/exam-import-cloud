"""Project-specific, offline regression gate; not a substitute for AWS IAM testing."""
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


def violations(template):
    resources = template["Resources"]
    failures = []

    def require(condition, message):
        if not condition:
            failures.append(message)

    def props(name):
        return resources[name]["Properties"]

    bucket = props("Uploads")
    block = bucket["PublicAccessBlockConfiguration"]
    require(all(block.get(key) is True for key in (
        "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"
    )), "Uploads must block all public access")
    require(bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"] ==
            [{"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}],
            "Uploads must use SSE-S3")
    require(bucket["NotificationConfiguration"]["QueueConfigurations"][0]["Queue"] ==
            {"GetAtt": "WorkQueue.Arn"}, "Upload notification must target WorkQueue")
    for event in ("Submit", "Status"):
        require(props("ApiFunction")["Events"][event]["Properties"]["Auth"]["Authorizer"] ==
                "AWS_IAM", f"{event} must require IAM")
    require(template["Globals"]["HttpApi"]["Auth"]["EnableIamAuthorizer"] is True,
            "IAM authorizer must be enabled")

    expected = {
        "ApiFunction": {
            ("dynamodb:GetItem", "dynamodb:PutItem"): {"GetAtt": "Jobs.Arn"},
            ("s3:PutObject",): {"Sub": "${Uploads.Arn}/jobs/*"},
        },
        "WorkerFunction": {
            ("dynamodb:GetItem", "dynamodb:UpdateItem"): {"GetAtt": "Jobs.Arn"},
            ("s3:GetObject",): {"Sub": "${Uploads.Arn}/jobs/*"},
        },
    }
    for name, allowed in expected.items():
        actual = {}
        pollers = []
        for policy in props(name)["Policies"]:
            if "Statement" not in policy:
                pollers.append(policy)
                continue
            for statement in policy["Statement"]:
                action = statement["Action"]
                actions = tuple(sorted(action if isinstance(action, list) else [action]))
                require(statement["Effect"] == "Allow" and actions not in actual,
                        f"{name}: unexpected or duplicate permission statement")
                actual[actions] = statement["Resource"]
        require(actual == allowed, f"{name}: permissions must match the scoped allowlist")
        require(pollers == ([{"SQSPollerPolicy": {"QueueName": {"GetAtt": "WorkQueue.QueueName"}}}]
                            if name == "WorkerFunction" else []),
                f"{name}: unexpected policy template")
    queue = props("WorkQueue")
    require(queue["RedrivePolicy"] == {
        "deadLetterTargetArn": {"GetAtt": "DeadLetter.Arn"}, "maxReceiveCount": 3
    }, "WorkQueue must have the intended DLQ and retry limit")
    for name in ("WorkQueue", "DeadLetter"):
        require(props(name)["SqsManagedSseEnabled"] is True, f"{name}: encryption required")
    statement = props("AllowS3Notification")["PolicyDocument"]["Statement"]
    require(statement == [{
        "Effect": "Allow", "Principal": {"Service": "s3.amazonaws.com"},
        "Action": "sqs:SendMessage", "Resource": {"GetAtt": "WorkQueue.Arn"},
        "Condition": {
            "StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}},
            "ArnEquals": {"aws:SourceArn": {"Sub": "arn:${AWS::Partition}:s3:::${BucketName}"}},
        }
    }], "S3 notification must restrict source account and bucket")
    return failures


def load(path):
    return yaml.load(Path(path).read_text(encoding="utf-8"), Loader=CloudFormationLoader)


if __name__ == "__main__":
    problems = violations(load(sys.argv[1] if len(sys.argv) > 1 else "template.yaml"))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        sys.exit(1)
    print("Infrastructure security contract passed (offline)")
