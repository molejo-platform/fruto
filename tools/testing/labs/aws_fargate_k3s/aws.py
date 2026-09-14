"""Concrete AWS storage effects for the environment composition."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config as SDKConfig
from botocore.exceptions import ClientError

from .model import EnvironmentOperationError, canonical_json


class AwsEnvironmentStore:
    def __init__(self, profile: str, region: str, expected_account_id: str):
        session = boto3.Session(profile_name=profile, region_name=region)
        config = SDKConfig(
            connect_timeout=10,
            read_timeout=30,
            retries={"max_attempts": 3, "mode": "standard"},
        )
        self.expected_account_id = expected_account_id
        self.sts = session.client("sts", config=config)
        self.s3 = session.client("s3", config=config)
        self.dynamodb = session.client("dynamodb", config=config)
        self._serializer = TypeSerializer()
        self._deserializer = TypeDeserializer()

    def preflight(self, bucket: str, bucket_region: str, lock_table: str) -> None:
        identity = self.sts.get_caller_identity()
        if identity["Account"] != self.expected_account_id:
            raise EnvironmentOperationError("AWS account differs from expected account")
        location = self.s3.get_bucket_location(
            Bucket=bucket, ExpectedBucketOwner=self.expected_account_id
        ).get("LocationConstraint")
        if (location or "us-east-1") != bucket_region:
            raise EnvironmentOperationError("records bucket region differs from configuration")
        if (
            self.s3.get_bucket_versioning(
                Bucket=bucket, ExpectedBucketOwner=self.expected_account_id
            ).get("Status")
            != "Enabled"
        ):
            raise EnvironmentOperationError("records bucket versioning must be enabled")
        access = self.s3.get_public_access_block(
            Bucket=bucket, ExpectedBucketOwner=self.expected_account_id
        )["PublicAccessBlockConfiguration"]
        if not all(access.values()):
            raise EnvironmentOperationError("records bucket must block all public access")
        encryption = self.s3.get_bucket_encryption(
            Bucket=bucket, ExpectedBucketOwner=self.expected_account_id
        )["ServerSideEncryptionConfiguration"]["Rules"]
        if not encryption:
            raise EnvironmentOperationError("records bucket encryption is missing")
        table = self.dynamodb.describe_table(TableName=lock_table)["Table"]
        attributes = {
            item["AttributeName"]: item["AttributeType"] for item in table["AttributeDefinitions"]
        }
        if (
            table["TableStatus"] != "ACTIVE"
            or table["KeySchema"] != [{"AttributeName": "LockID", "KeyType": "HASH"}]
            or attributes.get("LockID") != "S"
        ):
            raise EnvironmentOperationError("lock table is inactive or has an incompatible key")

    def reserve(self, table: str, item: dict[str, Any]) -> bool:
        try:
            self.dynamodb.put_item(
                TableName=table,
                Item=self._serialize(item),
                ConditionExpression="attribute_not_exists(LockID)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def get_control(self, table: str, control_key: str) -> dict[str, Any] | None:
        response = self.dynamodb.get_item(
            TableName=table,
            Key=self._serialize({"LockID": control_key}),
            ConsistentRead=True,
        )
        item = response.get("Item")
        return self._deserialize(item) if item else None

    def replace_control(
        self,
        table: str,
        item: dict[str, Any],
        expected_revision: int,
        expected_operation_id: str | None,
    ) -> None:
        names = {"#revision": "revision", "#operation": "current_operation_id"}
        values: dict[str, Any] = {":revision": expected_revision}
        condition = "#revision = :revision"
        if expected_operation_id is None:
            condition += " AND attribute_not_exists(#operation)"
        else:
            condition += " AND #operation = :operation"
            values[":operation"] = expected_operation_id
        try:
            self.dynamodb.put_item(
                TableName=table,
                Item=self._serialize(item),
                ConditionExpression=condition,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=self._serialize(values),
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise EnvironmentOperationError("environment control changed concurrently") from exc
            raise

    def create_json(self, bucket: str, key: str, value: dict[str, Any]) -> None:
        try:
            self.s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=canonical_json(value),
                ContentType="application/json",
                ServerSideEncryption="AES256",
                IfNoneMatch="*",
                ExpectedBucketOwner=self.expected_account_id,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {
                "PreconditionFailed",
                "ConditionalRequestConflict",
            }:
                raise EnvironmentOperationError("remote record already exists") from exc
            raise

    def put_json(self, bucket: str, key: str, value: dict[str, Any]) -> None:
        self.s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=canonical_json(value),
            ContentType="application/json",
            ServerSideEncryption="AES256",
            ExpectedBucketOwner=self.expected_account_id,
        )

    def put_bytes(self, bucket: str, key: str, value: bytes, content_type: str) -> None:
        self.s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=value,
            ContentType=content_type,
            ServerSideEncryption="AES256",
            ExpectedBucketOwner=self.expected_account_id,
        )

    def get_bytes(self, bucket: str, key: str) -> bytes | None:
        try:
            response = self.s3.get_object(
                Bucket=bucket, Key=key, ExpectedBucketOwner=self.expected_account_id
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                return None
            raise
        return response["Body"].read()

    def object_exists(self, bucket: str, key: str) -> bool:
        try:
            self.s3.head_object(
                Bucket=bucket, Key=key, ExpectedBucketOwner=self.expected_account_id
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                return False
            raise
        return True

    def get_json(self, bucket: str, key: str) -> dict[str, Any] | None:
        try:
            response = self.s3.get_object(
                Bucket=bucket, Key=key, ExpectedBucketOwner=self.expected_account_id
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                return None
            raise
        value = json.loads(response["Body"].read())
        if not isinstance(value, dict):
            raise EnvironmentOperationError("remote JSON record must be an object")
        return value

    def _serialize(self, value: dict[str, Any]) -> dict[str, Any]:
        return {key: self._serializer.serialize(item) for key, item in value.items()}

    def _deserialize(self, value: dict[str, Any]) -> dict[str, Any]:
        return {
            key: self._normalize_number(self._deserializer.deserialize(item))
            for key, item in value.items()
        }

    def _normalize_number(self, value: Any) -> Any:
        if isinstance(value, Decimal) and value == value.to_integral_value():
            return int(value)
        if isinstance(value, dict):
            return {key: self._normalize_number(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._normalize_number(item) for item in value]
        return value
