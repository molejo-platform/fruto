from io import BytesIO

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError
from tools.testing.labs.aws_fargate_k3s.aws import AwsEnvironmentStore


class FakeDynamoDB:
    def __init__(self):
        self.calls = []
        self.get_response = {}
        self.collision = False

    def put_item(self, **kwargs):
        self.calls.append(("put_item", kwargs))
        if self.collision:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "collision"}},
                "PutItem",
            )

    def get_item(self, **kwargs):
        self.calls.append(("get_item", kwargs))
        return self.get_response


class FakeS3:
    def __init__(self):
        self.calls = []
        self.body = b'{"ok":true}'

    def put_object(self, **kwargs):
        self.calls.append(("put_object", kwargs))

    def get_object(self, **kwargs):
        self.calls.append(("get_object", kwargs))
        return {"Body": BytesIO(self.body)}

    def head_object(self, **kwargs):
        self.calls.append(("head_object", kwargs))
        return {}


def store():
    value = object.__new__(AwsEnvironmentStore)
    value.expected_account_id = "111122223333"
    value.dynamodb = FakeDynamoDB()
    value.s3 = FakeS3()
    value._serializer = TypeSerializer()
    value._deserializer = TypeDeserializer()
    return value


def test_reservation_is_conditional_and_collision_is_conclusive():
    value = store()
    item = {"LockID": "molejo-env/aaaaa", "revision": 1}

    assert value.reserve("locks", item)
    call = value.dynamodb.calls[-1][1]
    assert call["ConditionExpression"] == "attribute_not_exists(LockID)"
    assert value._deserialize(call["Item"]) == item

    value.dynamodb.collision = True
    assert not value.reserve("locks", item)


def test_control_read_is_consistent_and_normalizes_dynamodb_numbers():
    value = store()
    value.dynamodb.get_response = {
        "Item": value._serialize(
            {
                "LockID": "molejo-env/aaaaa",
                "revision": 2,
                "pending_record": {"evidence_retention_days": 30},
            }
        )
    }

    control = value.get_control("locks", "molejo-env/aaaaa")

    assert type(control["revision"]) is int
    assert type(control["pending_record"]["evidence_retention_days"]) is int
    assert value.dynamodb.calls[-1][1]["ConsistentRead"] is True


def test_control_replacement_compares_revision_and_operation():
    value = store()
    item = {"LockID": "molejo-env/aaaaa", "revision": 3}

    value.replace_control("locks", item, 2, "a" * 32)

    call = value.dynamodb.calls[-1][1]
    assert call["ConditionExpression"] == ("#revision = :revision AND #operation = :operation")
    assert value._deserialize(call["ExpressionAttributeValues"]) == {
        ":revision": 2,
        ":operation": "a" * 32,
    }


def test_s3_records_use_conditional_create_and_expected_owner():
    value = store()

    value.create_json("records", "environment.json", {"b": 2, "a": 1})
    created = value.s3.calls[-1][1]
    assert created["IfNoneMatch"] == "*"
    assert created["ExpectedBucketOwner"] == "111122223333"
    assert created["Body"] == b'{"a":1,"b":2}'

    assert value.get_json("records", "environment.json") == {"ok": True}
    assert value.s3.calls[-1][1]["ExpectedBucketOwner"] == "111122223333"


def test_s3_binary_artifacts_are_encrypted_and_owner_fenced():
    value = store()

    value.put_bytes("records", "artifact.bin", b"artifact", "application/octet-stream")
    written = value.s3.calls[-1][1]
    assert written["ServerSideEncryption"] == "AES256"
    assert written["ExpectedBucketOwner"] == "111122223333"

    value.s3.body = b"artifact"
    assert value.get_bytes("records", "artifact.bin") == b"artifact"
    assert value.object_exists("records", "artifact.bin")
    assert value.s3.calls[-1][1]["ExpectedBucketOwner"] == "111122223333"
