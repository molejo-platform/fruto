"""Stage-specific M3-M5 preparation and acceptance effects."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import boto3
from botocore.config import Config as SDKConfig
from botocore.exceptions import ClientError

from .model import (
    COMPOSITION,
    ArtifactRef,
    ControlPlaneHostOutput,
    DatabaseOutput,
    DeliveryRecord,
    EnvironmentIdentity,
    EnvironmentOperationError,
    EnvironmentRecord,
    ImageRef,
    RegistryOutput,
)

ROOT = Path(__file__).resolve().parents[4]
RDS_CA_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
IMAGE_SOURCES = {
    "platform_operator": "services/platform-operator/Dockerfile",
    "cluster_agent": "services/cluster-agent/Dockerfile",
    "control_plane_api": "services/control-plane-api/Dockerfile",
    "console_web": "apps/console-web/Dockerfile",
}


class AwsStageActions:
    def __init__(self, profile: str, account_id: str, store):
        self.session = boto3.Session(profile_name=profile)
        self.config = SDKConfig(
            connect_timeout=10,
            read_timeout=60,
            retries={"max_attempts": 5, "mode": "standard"},
        )
        self.profile = profile
        self.region = ""
        self.account_id = account_id
        self.store = store
        self.ecr = None
        self.ec2 = None
        self.ecs = None
        self.elbv2 = None
        self.iam = None
        self.logs = None
        self.rds = None
        self.route53 = None
        self.ssm = None

    def values(
        self,
        stage: str,
        record: EnvironmentRecord,
        stage_proofs: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        self._select_region(record.identity.region)
        config = record.resolved_config
        values: dict[str, Any] = {
            "account_id": record.identity.account_id,
            "region": record.identity.region,
            "environment_id": record.identity.environment_id,
        }
        if stage == "registry":
            return values
        registry = RegistryOutput.from_dict(
            self._contract(stage_proofs, "registry"), record.identity
        )
        repository_arns = [repository.arn for repository in registry.repositories.values()]
        network = config["network"]
        if stage == "database":
            database = config["database"]
            ca = self._database_ca(stage_proofs, record)
            return {
                **values,
                "vpc_id": network["vpc_id"],
                "subnet_ids": [subnet["subnet_id"] for subnet in network["public_subnets"]],
                "postgres_version": database["postgres_version"],
                "instance_class": database["instance_class"],
                "storage_gib": database["storage_gib"],
                "ca_bundle_uri": ca["uri"],
                "ca_bundle_sha256": ca["sha256"],
                "records_bucket": config["backend"]["records_bucket"],
                "ca_bundle_key": ca["key"],
                "registry_repository_arns": repository_arns,
            }
        if stage == "control_plane_host":
            database = self._database_infra(stage_proofs, record.identity)
            domain = config["domain"]
            host = config["control_plane_host"]
            return {
                **values,
                "vpc_id": network["vpc_id"],
                "subnet_ids": [subnet["subnet_id"] for subnet in network["public_subnets"]],
                "hosted_zone_id": domain["hosted_zone_id"],
                "base_domain": domain["base_domain"],
                "certificate_arn": domain["certificate_arn"],
                "log_retention_days": host["log_retention_days"],
                "registry_repository_arns": repository_arns,
                "database_security_group_id": database["database_security_group_id"],
                "database_secret_name": database["secret_name"],
            }
        raise EnvironmentOperationError("stage values are not supported")

    def verify(
        self, stage: str, record: EnvironmentRecord, proof: dict[str, Any]
    ) -> dict[str, Any]:
        self._select_region(record.identity.region)
        if stage == "registry":
            contract = RegistryOutput.from_dict(proof["outputs"]["contract"], record.identity)
            delivery = self._ensure_delivery(record, contract)
            return {
                "stage": stage,
                "repository_count": len(contract.repositories),
                "image_digests": {key: value.digest for key, value in delivery.images.items()},
                "artifact_sha256": {key: value.sha256 for key, value in delivery.artifacts.items()},
                "source_revision": delivery.source_revision,
            }
        if stage == "database":
            DatabaseOutput.from_dict(proof["outputs"]["contract"], record.identity)
            return self._verify_database(record, proof["outputs"]["database"])
        if stage == "control_plane_host":
            contract = ControlPlaneHostOutput.from_dict(
                proof["outputs"]["contract"], record.identity
            )
            return self._verify_host(record, contract, proof)
        raise EnvironmentOperationError("stage verification is not supported")

    def _select_region(self, region: str) -> None:
        if self.region == region:
            return
        self.region = region
        self.ecr = self.session.client("ecr", region_name=region, config=self.config)
        self.ec2 = self.session.client("ec2", region_name=region, config=self.config)
        self.ecs = self.session.client("ecs", region_name=region, config=self.config)
        self.elbv2 = self.session.client("elbv2", region_name=region, config=self.config)
        self.iam = self.session.client("iam", config=self.config)
        self.logs = self.session.client("logs", region_name=region, config=self.config)
        self.rds = self.session.client("rds", region_name=region, config=self.config)
        self.route53 = self.session.client("route53", config=self.config)
        self.ssm = self.session.client("ssm", region_name=region, config=self.config)

    def verify_destroyed(
        self,
        stage: str,
        record: EnvironmentRecord,
        proof: dict[str, Any] | None,
        destroy_proof: dict[str, Any],
    ) -> dict[str, Any]:
        self._select_region(record.identity.region)
        if destroy_proof.get("resource_addresses"):
            raise EnvironmentOperationError("stage teardown state is not empty")
        if stage == "registry":
            repositories = [
                f"molejo-lab/{record.identity.environment_id}/{role.replace('_', '-')}"
                for role in IMAGE_SOURCES
            ]
            for repository in repositories:
                try:
                    self.ecr.describe_repositories(repositoryNames=[repository])
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "RepositoryNotFoundException":
                        raise
                else:
                    raise EnvironmentOperationError("registry teardown left a repository")
            policy_arn = (
                f"arn:aws:iam::{record.identity.account_id}:policy/"
                f"molejo-lab-{record.identity.environment_id}-ecr-pull"
            )
            try:
                self.iam.get_policy(PolicyArn=policy_arn)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "NoSuchEntity":
                    raise
            else:
                raise EnvironmentOperationError("registry teardown left its pull policy")
            self._require_parameter_absent(
                f"/molejo/labs/{record.identity.environment_id}/outputs/registry"
            )
            return {"repositories_absent": True, "pull_policy_absent": True}
        if stage == "database":
            identifier = f"molejo-{record.identity.environment_id}"
            terminated = self._cleanup_probe_instances(record)
            try:
                self.rds.describe_db_instances(DBInstanceIdentifier=identifier)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "DBInstanceNotFound":
                    raise
            else:
                raise EnvironmentOperationError("database teardown left the instance")
            snapshots = self.rds.describe_db_snapshots(DBInstanceIdentifier=identifier)[
                "DBSnapshots"
            ]
            backups = self.rds.describe_db_instance_automated_backups(
                DBInstanceIdentifier=identifier
            )["DBInstanceAutomatedBackups"]
            if snapshots or backups:
                raise EnvironmentOperationError("database teardown left a snapshot or backup")
            self._require_role_absent(f"molejo-lab-{record.identity.environment_id}-db-probe")
            try:
                self.iam.get_instance_profile(
                    InstanceProfileName=f"molejo-lab-{record.identity.environment_id}-db-probe"
                )
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "NoSuchEntity":
                    raise
            else:
                raise EnvironmentOperationError("database teardown left its instance profile")
            try:
                self.rds.describe_db_subnet_groups(DBSubnetGroupName=identifier)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "DBSubnetGroupNotFoundFault":
                    raise
            else:
                raise EnvironmentOperationError("database teardown left its subnet group")
            if proof:
                database = proof.get("outputs", {}).get("database", {})
                for group_id in (
                    database.get("database_security_group_id"),
                    database.get("probe_security_group_id"),
                ):
                    if group_id:
                        self._require_security_group_absent(group_id)
            for name in (
                f"/molejo/labs/{record.identity.environment_id}/outputs/database",
                f"/molejo/labs/{record.identity.environment_id}/secrets/database-url",
            ):
                self._require_parameter_absent(name)
            return {
                "database_absent": True,
                "snapshots_absent": True,
                "automated_backups_absent": True,
                "probe_instances_terminated": terminated,
            }
        if stage == "control_plane_host":
            hostname = f"cp-{record.identity.environment_id}.{record.resolved_config['domain']['base_domain']}"
            record_sets = self.route53.list_resource_record_sets(
                HostedZoneId=record.resolved_config["domain"]["hosted_zone_id"],
                StartRecordName=hostname,
                StartRecordType="A",
                MaxItems="1",
            )["ResourceRecordSets"]
            if record_sets and record_sets[0]["Name"].rstrip(".") == hostname:
                raise EnvironmentOperationError("control plane host teardown left its DNS record")
            cluster = f"molejo-{record.identity.environment_id}-control-plane"
            response = self.ecs.describe_clusters(clusters=[cluster])
            if any(item.get("status") != "INACTIVE" for item in response.get("clusters", [])):
                raise EnvironmentOperationError("control plane host teardown left its ECS cluster")
            self._require_parameter_absent(
                f"/molejo/labs/{record.identity.environment_id}/outputs/control-plane-host"
            )
            if proof:
                outputs = proof.get("outputs", {})
                raw_contract = outputs.get("contract")
                if raw_contract:
                    contract = ControlPlaneHostOutput.from_dict(raw_contract, record.identity)
                    self._require_load_balancer_absent(contract.alb_arn)
                    self._require_target_group_absent(contract.target_group_arn)
                    self._require_role_absent(contract.execution_role_arn.rsplit("/", 1)[-1])
                    self._require_role_absent(contract.task_role_arn.rsplit("/", 1)[-1])
                    self._require_log_group_absent(contract.log_group)
                    self._require_security_group_absent(contract.task_security_group_id)
                teardown = outputs.get("teardown", {})
                if teardown.get("alb_security_group_id"):
                    self._require_security_group_absent(teardown["alb_security_group_id"])
            return {
                "dns_absent": True,
                "ecs_cluster_absent": True,
                "load_balancer_absent": True,
            }
        raise EnvironmentOperationError("stage teardown verification is not supported")

    def _require_parameter_absent(self, name: str) -> None:
        try:
            self.ssm.get_parameter(Name=name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ParameterNotFound":
                raise
        else:
            raise EnvironmentOperationError("stage teardown left an SSM parameter")

    def _require_role_absent(self, name: str) -> None:
        try:
            self.iam.get_role(RoleName=name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
        else:
            raise EnvironmentOperationError("stage teardown left an IAM role")

    def _require_security_group_absent(self, group_id: str) -> None:
        try:
            self.ec2.describe_security_groups(GroupIds=[group_id])
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidGroup.NotFound":
                raise
        else:
            raise EnvironmentOperationError("stage teardown left a security group")

    def _require_load_balancer_absent(self, arn: str) -> None:
        try:
            self.elbv2.describe_load_balancers(LoadBalancerArns=[arn])
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "LoadBalancerNotFound":
                raise
        else:
            raise EnvironmentOperationError("control plane host teardown left its load balancer")

    def _require_target_group_absent(self, arn: str) -> None:
        try:
            self.elbv2.describe_target_groups(TargetGroupArns=[arn])
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TargetGroupNotFound":
                raise
        else:
            raise EnvironmentOperationError("control plane host teardown left its target group")

    def _require_log_group_absent(self, name: str) -> None:
        groups = self.logs.describe_log_groups(logGroupNamePrefix=name, limit=1).get(
            "logGroups", []
        )
        if groups and groups[0].get("logGroupName") == name:
            raise EnvironmentOperationError("control plane host teardown left its log group")

    def _cleanup_probe_instances(self, record: EnvironmentRecord) -> int:
        response = self.ec2.describe_instances(
            Filters=[
                {"Name": "tag:ManagedBy", "Values": ["molejo-test-tools"]},
                {"Name": "tag:EnvironmentId", "Values": [record.identity.environment_id]},
                {
                    "Name": "tag:Name",
                    "Values": [f"molejo-{record.identity.environment_id}-db-probe"],
                },
                {
                    "Name": "instance-state-name",
                    "Values": ["pending", "running", "stopping", "stopped"],
                },
            ]
        )
        instance_ids = [
            instance["InstanceId"]
            for reservation in response["Reservations"]
            for instance in reservation["Instances"]
        ]
        if instance_ids:
            self.ec2.terminate_instances(InstanceIds=instance_ids)
            self.ec2.get_waiter("instance_terminated").wait(
                InstanceIds=instance_ids, WaiterConfig={"Delay": 5, "MaxAttempts": 60}
            )
            for instance_id in instance_ids:
                self._write_probe_status(record, instance_id, "terminated")
        return len(instance_ids)

    @staticmethod
    def _contract(stage_proofs: dict[str, dict[str, Any]], stage: str) -> dict[str, Any]:
        try:
            return stage_proofs[stage]["outputs"]["contract"]
        except (KeyError, TypeError) as exc:
            raise EnvironmentOperationError(f"{stage} proof is missing") from exc

    @staticmethod
    def _database_infra(
        stage_proofs: dict[str, dict[str, Any]], identity: EnvironmentIdentity
    ) -> dict[str, Any]:
        try:
            proof = stage_proofs["database"]
            DatabaseOutput.from_dict(proof["outputs"]["contract"], identity)
            value = proof["outputs"]["database"]
        except (KeyError, TypeError) as exc:
            raise EnvironmentOperationError("database proof is missing") from exc
        if not isinstance(value, dict):
            raise EnvironmentOperationError("database infrastructure output is invalid")
        return value

    def _ensure_rds_ca(self, record: EnvironmentRecord) -> dict[str, str]:
        key = (
            f"tests/molejo/environments/{record.identity.environment_id}/"
            "artifacts/aws-rds/global-bundle.pem"
        )
        contents = self.store.get_bytes(record.resolved_config["backend"]["records_bucket"], key)
        if contents is None:
            try:
                with urllib.request.urlopen(RDS_CA_URL, timeout=30) as response:
                    contents = response.read()
            except OSError as exc:
                raise EnvironmentOperationError("RDS CA bundle download failed") from exc
            if b"BEGIN CERTIFICATE" not in contents:
                raise EnvironmentOperationError("RDS CA bundle is invalid")
            self.store.put_bytes(
                record.resolved_config["backend"]["records_bucket"],
                key,
                contents,
                "application/x-pem-file",
            )
        return {
            "key": key,
            "uri": f"s3://{record.resolved_config['backend']['records_bucket']}/{key}",
            "sha256": hashlib.sha256(contents).hexdigest(),
        }

    def _database_ca(
        self, stage_proofs: dict[str, dict[str, Any]], record: EnvironmentRecord
    ) -> dict[str, str]:
        if "database" not in stage_proofs:
            return self._ensure_rds_ca(record)
        contract = DatabaseOutput.from_dict(
            self._contract(stage_proofs, "database"), record.identity
        )
        prefix = f"s3://{record.resolved_config['backend']['records_bucket']}/"
        if not contract.ca_bundle_ref.uri.startswith(prefix):
            raise EnvironmentOperationError("database CA bundle is outside records bucket")
        return {
            "key": contract.ca_bundle_ref.uri.removeprefix(prefix),
            "uri": contract.ca_bundle_ref.uri,
            "sha256": contract.ca_bundle_ref.sha256,
        }

    def _ensure_delivery(
        self, record: EnvironmentRecord, registry: RegistryOutput
    ) -> DeliveryRecord:
        bucket = record.resolved_config["backend"]["records_bucket"]
        raw = self.store.get_json(bucket, self._locator_delivery_key(record))
        if raw is not None:
            delivery = DeliveryRecord.from_dict(raw, record.identity)
            self._require_delivery_config(record, delivery)
            self._verify_remote_images(delivery)
            self._verify_remote_artifacts(record, delivery)
            return delivery

        artifacts = record.resolved_config["artifacts"]
        revision = artifacts["source_revision"]
        platform = artifacts["image_platform"]
        observed = self._run(["git", "rev-parse", "HEAD"], timeout=30).stdout.strip()
        if observed != revision:
            raise EnvironmentOperationError("source revision differs from configured delivery")
        product_status = self._run(
            [
                "git",
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                "apps",
                "services",
                "packages",
                "contracts",
                "deploy/charts",
                "go.mod",
                "go.sum",
                "package.json",
                "pnpm-lock.yaml",
                "pnpm-workspace.yaml",
                ".dockerignore",
            ],
            timeout=30,
        ).stdout
        if product_status:
            raise EnvironmentOperationError("product sources differ from configured revision")
        self._run(["docker", "buildx", "version"], timeout=30)
        images = self._publish_images(registry, revision, platform)
        packaged = self._publish_files(record, revision, platform)
        delivery = DeliveryRecord(
            1,
            "delivery",
            COMPOSITION,
            record.identity,
            revision,
            platform,
            images,
            packaged,
        )
        self.store.create_json(bucket, self._locator_delivery_key(record), delivery.to_dict())
        return delivery

    @staticmethod
    def _locator_delivery_key(record: EnvironmentRecord) -> str:
        return f"tests/molejo/environments/{record.identity.environment_id}/artifacts/delivery.json"

    @staticmethod
    def _require_delivery_config(record: EnvironmentRecord, delivery: DeliveryRecord) -> None:
        artifacts = record.resolved_config["artifacts"]
        if (
            delivery.source_revision != artifacts["source_revision"]
            or delivery.image_platform != artifacts["image_platform"]
        ):
            raise EnvironmentOperationError("delivery differs from environment configuration")

    def _publish_images(
        self, registry: RegistryOutput, revision: str, platform: str
    ) -> dict[str, ImageRef]:
        token = self.ecr.get_authorization_token()["authorizationData"][0]
        username, password = base64.b64decode(token["authorizationToken"]).decode().split(":", 1)
        docker_config = Path(tempfile.mkdtemp(prefix="molejo-docker-"))
        docker_config.chmod(0o700)
        env = {**os.environ, "DOCKER_CONFIG": str(docker_config)}
        try:
            self._run(
                [
                    "docker",
                    "login",
                    "--username",
                    username,
                    "--password-stdin",
                    token["proxyEndpoint"],
                ],
                env=env,
                input_text=password,
                timeout=60,
            )
            result: dict[str, ImageRef] = {}
            for role, dockerfile in IMAGE_SOURCES.items():
                repository = registry.repositories[role]
                digest = self._image_digest(repository.name, revision)
                if digest is None:
                    self._run(
                        [
                            "docker",
                            "buildx",
                            "build",
                            "--platform",
                            platform,
                            "--file",
                            dockerfile,
                            "--build-arg",
                            f"VERSION=lab-{revision[:12]}",
                            "--build-arg",
                            f"COMMIT={revision}",
                            "--provenance=false",
                            "--push",
                            "--tag",
                            f"{repository.uri}:{revision}",
                            ".",
                        ],
                        env=env,
                        timeout=3600,
                    )
                    digest = self._image_digest(repository.name, revision)
                if digest is None:
                    raise EnvironmentOperationError("published image digest is absent")
                immutable = f"{repository.uri}@{digest}"
                self._run(
                    ["docker", "pull", "--platform", platform, immutable], env=env, timeout=1800
                )
                self._run(["docker", "image", "rm", immutable], env=env, timeout=60)
                result[role] = ImageRef(repository.name, immutable, digest)
            return result
        finally:
            shutil.rmtree(docker_config, ignore_errors=True)

    def _image_digest(self, repository: str, revision: str) -> str | None:
        try:
            response = self.ecr.describe_images(
                repositoryName=repository, imageIds=[{"imageTag": revision}]
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ImageNotFoundException":
                return None
            raise
        details = response.get("imageDetails", [])
        return details[0].get("imageDigest") if details else None

    def _verify_remote_images(self, delivery: DeliveryRecord) -> None:
        for image in delivery.images.values():
            observed = self._image_digest(image.repository, delivery.source_revision)
            if observed != image.digest:
                raise EnvironmentOperationError("recorded image digest differs from ECR")

    def _verify_remote_artifacts(self, record: EnvironmentRecord, delivery: DeliveryRecord) -> None:
        bucket = record.resolved_config["backend"]["records_bucket"]
        prefix = f"s3://{bucket}/"
        for artifact in delivery.artifacts.values():
            if not artifact.uri.startswith(prefix):
                raise EnvironmentOperationError("delivery artifact is outside records bucket")
            contents = self.store.get_bytes(bucket, artifact.uri.removeprefix(prefix))
            if contents is None or hashlib.sha256(contents).hexdigest() != artifact.sha256:
                raise EnvironmentOperationError("recorded delivery artifact differs from S3")

    def _publish_files(
        self, record: EnvironmentRecord, revision: str, platform: str
    ) -> dict[str, ArtifactRef]:
        bucket = record.resolved_config["backend"]["records_bucket"]
        prefix = f"tests/molejo/environments/{record.identity.environment_id}/artifacts/{revision}"
        architecture = platform.removeprefix("linux/")
        with tempfile.TemporaryDirectory(prefix="molejo-artifacts-") as temporary:
            output = Path(temporary) / "molejoctl"
            env = {
                **os.environ,
                "CGO_ENABLED": "0",
                "GOOS": "linux",
                "GOARCH": architecture,
            }
            self._run(
                [
                    "go",
                    "build",
                    "-buildvcs=false",
                    "-trimpath",
                    "-o",
                    str(output),
                    "./apps/molejoctl",
                ],
                env=env,
                timeout=1800,
            )
            payloads = {
                "molejoctl": output.read_bytes(),
                "molejo_cluster_chart": self._archive_chart("deploy/charts/molejo-cluster"),
                "molejo_control_plane_chart": self._archive_chart(
                    "deploy/charts/molejo-control-plane"
                ),
            }
        filenames = {
            "molejoctl": f"molejoctl-linux-{architecture}",
            "molejo_cluster_chart": "molejo-cluster.tgz",
            "molejo_control_plane_chart": "molejo-control-plane.tgz",
        }
        result: dict[str, ArtifactRef] = {}
        for role, contents in payloads.items():
            key = f"{prefix}/{filenames[role]}"
            self.store.put_bytes(bucket, key, contents, "application/octet-stream")
            result[role] = ArtifactRef(f"s3://{bucket}/{key}", hashlib.sha256(contents).hexdigest())
        return result

    @staticmethod
    def _archive_chart(relative: str) -> bytes:
        root = ROOT / relative
        buffer = io.BytesIO()
        with (
            gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as archive,
        ):
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                name = f"{root.name}/{path.relative_to(root)}"
                info = archive.gettarinfo(str(path), arcname=name)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                with path.open("rb") as stream:
                    archive.addfile(info, stream)
        return buffer.getvalue()

    def _verify_database(
        self, record: EnvironmentRecord, database: dict[str, Any]
    ) -> dict[str, Any]:
        observed_database = self.rds.describe_db_instances(
            DBInstanceIdentifier=database["identifier"]
        )["DBInstances"][0]
        if (
            observed_database["PubliclyAccessible"]
            or observed_database["MultiAZ"]
            or observed_database["BackupRetentionPeriod"] != 0
        ):
            raise EnvironmentOperationError("database exposure or retention differs from plan")
        rules = self.ec2.describe_security_group_rules(
            Filters=[
                {
                    "Name": "group-id",
                    "Values": [database["database_security_group_id"]],
                }
            ]
        )["SecurityGroupRules"]
        ingress = [rule for rule in rules if not rule["IsEgress"]]
        if not ingress or any(
            rule.get("ReferencedGroupInfo", {}).get("GroupId") is None
            or rule.get("FromPort") != 5432
            or rule.get("ToPort") != 5432
            for rule in ingress
        ):
            raise EnvironmentOperationError("database ingress is not limited to security groups")
        if not any(
            rule["ReferencedGroupInfo"]["GroupId"] == database["probe_security_group_id"]
            for rule in ingress
        ):
            raise EnvironmentOperationError("database probe security group is not authorized")
        bucket = record.resolved_config["backend"]["records_bucket"]
        raw_delivery = self.store.get_json(bucket, self._locator_delivery_key(record))
        if raw_delivery is None:
            raise EnvironmentOperationError("delivery record is missing")
        delivery = DeliveryRecord.from_dict(raw_delivery, record.identity)
        self._require_delivery_config(record, delivery)
        image = delivery.images["control_plane_api"].reference
        platform = delivery.image_platform
        architecture = platform.removeprefix("linux/")
        ami_parameter = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-" + (
            "arm64" if architecture == "arm64" else "x86_64"
        )
        image_id = self.ssm.get_parameter(Name=ami_parameter)["Parameter"]["Value"]
        instance_type = "t4g.micro" if architecture == "arm64" else "t3.micro"
        subnet_id = record.resolved_config["network"]["public_subnets"][0]["subnet_id"]
        instance_id = self._ensure_probe_instance(
            record,
            database,
            image_id,
            instance_type,
            subnet_id,
        )
        primary_error: BaseException | None = None
        try:
            self.ec2.get_waiter("instance_running").wait(
                InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 60}
            )
            self._wait_ssm_online(instance_id)
            ca_uri = self._database_ca_uri(record)
            registry_host = image.split("/", 1)[0]
            commands = [
                "set -Eeuo pipefail",
                "dnf install -y docker postgresql16",
                "systemctl enable --now docker",
                f"aws s3 cp {ca_uri} /tmp/rds-ca.pem",
                f"echo '{self._database_ca_sha(record)}  /tmp/rds-ca.pem' | sha256sum -c -",
                f"aws ecr get-login-password --region {self.region} | docker login --username AWS --password-stdin {registry_host}",
                f"DB_URL=$(aws ssm get-parameter --name {database['secret_name']} --with-decryption --query Parameter.Value --output text)",
                f'docker run --rm --network host -v /tmp/rds-ca.pem:/rds-ca.pem:ro -e PGSSLROOTCERT=/rds-ca.pem -e MOLEJO_DATABASE_URL="$DB_URL" {image} migrate',
                "PGSSLROOTCERT=/tmp/rds-ca.pem psql \"$DB_URL\" -v ON_ERROR_STOP=1 -c 'CREATE TABLE IF NOT EXISTS molejo_lab_probe (revision text PRIMARY KEY, observed_at timestamptz NOT NULL DEFAULT now())'",
                f'PGSSLROOTCERT=/tmp/rds-ca.pem psql "$DB_URL" -v ON_ERROR_STOP=1 -c "INSERT INTO molejo_lab_probe(revision) VALUES (\'{delivery.source_revision}\') ON CONFLICT (revision) DO NOTHING"',
                f'test "$(PGSSLROOTCERT=/tmp/rds-ca.pem psql "$DB_URL" -Atc "SELECT count(*) FROM molejo_lab_probe WHERE revision = \'{delivery.source_revision}\'")" = 1',
            ]
            command = self.ssm.send_command(
                InstanceIds=[instance_id],
                DocumentName="AWS-RunShellScript",
                Parameters={"commands": commands},
                TimeoutSeconds=1800,
            )["Command"]["CommandId"]
            self._wait_command(command, instance_id)
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            self._terminate_probe(record, instance_id, primary_error)
        return {
            "stage": "database",
            "database_identifier": database["identifier"],
            "postgres_version": observed_database["EngineVersion"],
            "publicly_accessible": observed_database["PubliclyAccessible"],
            "multi_az": observed_database["MultiAZ"],
            "sql_read_write": "passed",
            "migrations": "passed",
            "probe_instance": "terminated",
        }

    def _ensure_probe_instance(
        self,
        record: EnvironmentRecord,
        database: dict[str, Any],
        image_id: str,
        instance_type: str,
        subnet_id: str,
    ) -> str:
        bucket = record.resolved_config["backend"]["records_bucket"]
        key = self._probe_key(record)
        journal = self._read_probe_journal(record)
        if journal and journal.get("status") in {"starting", "running", "cleanup_pending"}:
            instance_id = journal.get("instance_id")
            if instance_id:
                state = self.ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0][
                    "Instances"
                ][0]["State"]["Name"]
                if state not in {"shutting-down", "terminated"}:
                    return instance_id
                journal = None
        if journal and journal.get("status") == "starting":
            token = journal["client_token"]
        else:
            token = uuid4().hex
            journal = {
                "schema_version": 1,
                "record_type": "database_probe",
                "environment_id": record.identity.environment_id,
                "client_token": token,
                "status": "starting",
                "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            }
            self.store.put_json(bucket, key, journal)
        response = self.ec2.run_instances(
            ClientToken=token,
            ImageId=image_id,
            InstanceType=instance_type,
            MinCount=1,
            MaxCount=1,
            IamInstanceProfile={"Name": database["probe_instance_profile"]},
            MetadataOptions={"HttpTokens": "required", "HttpEndpoint": "enabled"},
            NetworkInterfaces=[
                {
                    "DeviceIndex": 0,
                    "SubnetId": subnet_id,
                    "Groups": [database["probe_security_group_id"]],
                    "AssociatePublicIpAddress": True,
                }
            ],
            TagSpecifications=[
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "ManagedBy", "Value": "molejo-test-tools"},
                        {"Key": "EnvironmentId", "Value": record.identity.environment_id},
                        {
                            "Key": "Name",
                            "Value": f"molejo-{record.identity.environment_id}-db-probe",
                        },
                    ],
                }
            ],
        )
        instance_id = response["Instances"][0]["InstanceId"]
        self.store.put_json(
            bucket,
            key,
            {
                **journal,
                "instance_id": instance_id,
                "status": "running",
                "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            },
        )
        return instance_id

    def _terminate_probe(
        self,
        record: EnvironmentRecord,
        instance_id: str,
        primary_error: BaseException | None,
    ) -> None:
        try:
            self.ec2.terminate_instances(InstanceIds=[instance_id])
            self.ec2.get_waiter("instance_terminated").wait(
                InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 60}
            )
        except BaseException:
            self._write_probe_status(record, instance_id, "cleanup_pending")
            if primary_error is None:
                raise
        else:
            self._write_probe_status(record, instance_id, "terminated")

    def _write_probe_status(self, record: EnvironmentRecord, instance_id: str, status: str) -> None:
        bucket = record.resolved_config["backend"]["records_bucket"]
        key = self._probe_key(record)
        journal = self._read_probe_journal(record) or {}
        self.store.put_json(
            bucket,
            key,
            {
                **journal,
                "instance_id": instance_id,
                "status": status,
                "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            },
        )

    @staticmethod
    def _probe_key(record: EnvironmentRecord) -> str:
        return f"tests/molejo/environments/{record.identity.environment_id}/probes/database.json"

    def _read_probe_journal(self, record: EnvironmentRecord) -> dict[str, Any] | None:
        bucket = record.resolved_config["backend"]["records_bucket"]
        journal = self.store.get_json(bucket, self._probe_key(record))
        if journal is None:
            return None
        if not isinstance(journal, dict) or set(journal) - {
            "schema_version",
            "record_type",
            "environment_id",
            "client_token",
            "instance_id",
            "status",
            "updated_at",
        }:
            raise EnvironmentOperationError("database probe journal is invalid")
        instance_id = journal.get("instance_id")
        if (
            journal.get("schema_version") != 1
            or journal.get("record_type") != "database_probe"
            or journal.get("environment_id") != record.identity.environment_id
            or not re.fullmatch(r"[0-9a-f]{32}", str(journal.get("client_token", "")))
            or journal.get("status") not in {"starting", "running", "cleanup_pending", "terminated"}
            or (instance_id is not None and not re.fullmatch(r"i-[0-9a-f]+", str(instance_id)))
        ):
            raise EnvironmentOperationError("database probe journal is invalid")
        return journal

    def _database_ca_uri(self, record: EnvironmentRecord) -> str:
        proof = self._read_database_contract(record)
        return proof.ca_bundle_ref.uri

    def _database_ca_sha(self, record: EnvironmentRecord) -> str:
        proof = self._read_database_contract(record)
        return proof.ca_bundle_ref.sha256

    def _read_database_contract(self, record: EnvironmentRecord) -> DatabaseOutput:
        raw = self.ssm.get_parameter(
            Name=f"/molejo/labs/{record.identity.environment_id}/outputs/database"
        )["Parameter"]["Value"]
        return DatabaseOutput.from_dict(json.loads(raw), record.identity)

    def _wait_ssm_online(self, instance_id: str) -> None:
        for _ in range(60):
            response = self.ssm.describe_instance_information(
                Filters=[{"Key": "InstanceIds", "Values": [instance_id]}]
            )
            if any(
                item.get("PingStatus") == "Online"
                for item in response.get("InstanceInformationList", [])
            ):
                return
            time.sleep(5)
        raise EnvironmentOperationError("database probe did not become available in SSM")

    def _wait_command(self, command_id: str, instance_id: str) -> None:
        terminal = {"Success", "Cancelled", "TimedOut", "Failed", "Cancelling"}
        for _ in range(180):
            try:
                invocation = self.ssm.get_command_invocation(
                    CommandId=command_id, InstanceId=instance_id
                )
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "InvocationDoesNotExist":
                    time.sleep(5)
                    continue
                raise
            if invocation["Status"] in terminal:
                if invocation["Status"] != "Success":
                    raise EnvironmentOperationError("database probe command failed")
                return
            time.sleep(5)
        raise EnvironmentOperationError("database probe command timed out")

    def _verify_host(
        self,
        record: EnvironmentRecord,
        contract: ControlPlaneHostOutput,
        proof: dict[str, Any],
    ) -> dict[str, Any]:
        required_addresses = {
            "aws_ecs_cluster.control_plane",
            "aws_iam_role.execution",
            "aws_iam_role.task",
            "aws_iam_role_policy.execution",
            "aws_security_group.alb",
            "aws_security_group.task",
            "aws_vpc_security_group_ingress_rule.alb_https",
            "aws_vpc_security_group_ingress_rule.alb_to_task",
            "aws_vpc_security_group_egress_rule.alb_to_task",
            "aws_vpc_security_group_egress_rule.task_https",
            "aws_vpc_security_group_egress_rule.task_database",
            "aws_vpc_security_group_ingress_rule.task_to_database",
            "aws_cloudwatch_log_group.control_plane",
            "aws_lb.control_plane",
            "aws_lb_listener.https",
            "aws_lb_target_group.control_plane",
            "aws_route53_record.control_plane",
            "aws_ssm_parameter.output",
        }
        if not required_addresses.issubset(set(proof.get("resource_addresses", []))):
            raise EnvironmentOperationError("control plane host topology proof is incomplete")
        if contract.execution_role_arn == contract.task_role_arn:
            raise EnvironmentOperationError("control plane host roles are not separated")
        load_balancer = self.elbv2.describe_load_balancers(LoadBalancerArns=[contract.alb_arn])[
            "LoadBalancers"
        ][0]
        expected_subnets = {
            subnet["subnet_id"] for subnet in record.resolved_config["network"]["public_subnets"]
        }
        observed_subnets = {zone["SubnetId"] for zone in load_balancer["AvailabilityZones"]}
        if (
            load_balancer["Scheme"] != "internet-facing"
            or load_balancer["DNSName"] != contract.alb_dns_name
            or observed_subnets != expected_subnets
        ):
            raise EnvironmentOperationError("control plane load balancer differs from topology")
        listener = self.elbv2.describe_listeners(ListenerArns=[contract.listener_arn])["Listeners"][
            0
        ]
        certificates = self.elbv2.describe_listener_certificates(ListenerArn=contract.listener_arn)[
            "Certificates"
        ]
        if (
            listener["Protocol"] != "HTTPS"
            or listener["Port"] != 443
            or record.resolved_config["domain"]["certificate_arn"]
            not in {item["CertificateArn"] for item in certificates}
        ):
            raise EnvironmentOperationError("control plane listener differs from topology")
        targets = self.elbv2.describe_target_health(TargetGroupArn=contract.target_group_arn)[
            "TargetHealthDescriptions"
        ]
        if targets:
            raise EnvironmentOperationError("control plane host has an unexpected target")
        record_sets = self.route53.list_resource_record_sets(
            HostedZoneId=record.resolved_config["domain"]["hosted_zone_id"],
            StartRecordName=contract.hostname,
            StartRecordType="A",
            MaxItems="1",
        )["ResourceRecordSets"]
        if (
            not record_sets
            or record_sets[0]["Name"].rstrip(".") != contract.hostname
            or record_sets[0].get("AliasTarget", {}).get("DNSName", "").rstrip(".")
            != contract.alb_dns_name.rstrip(".")
        ):
            raise EnvironmentOperationError("control plane DNS alias differs from load balancer")
        self._verify_public_routes(expected_subnets, record.resolved_config["network"]["vpc_id"])
        deadline = time.monotonic() + 300
        last_error: BaseException | None = None
        while time.monotonic() < deadline:
            try:
                addresses = sorted(
                    {item[4][0] for item in socket.getaddrinfo(contract.hostname, 443)}
                )
                context = ssl.create_default_context()
                with (
                    socket.create_connection((contract.hostname, 443), timeout=30) as raw,
                    context.wrap_socket(raw, server_hostname=contract.hostname) as connection,
                ):
                    certificate = connection.getpeercert()
                    connection.sendall(
                        f"HEAD / HTTP/1.1\r\nHost: {contract.hostname}\r\nConnection: close\r\n\r\n".encode()
                    )
                    status_line = connection.recv(256).splitlines()[0].decode("ascii")
                break
            except (OSError, ssl.SSLError, IndexError, UnicodeError) as exc:
                last_error = exc
                time.sleep(5)
        else:
            raise EnvironmentOperationError("control plane host TLS probe failed") from last_error
        if not certificate or not status_line.startswith("HTTP/"):
            raise EnvironmentOperationError("control plane host response is invalid")
        return {
            "stage": "control_plane_host",
            "hostname": contract.hostname,
            "resolved_addresses": addresses,
            "tls_hostname_valid": True,
            "http_status": status_line,
            "topology_state": "refreshed_no_changes",
            "public_subnets": sorted(expected_subnets),
            "execution_and_task_roles_separate": True,
            "target_count": 0,
            "control_plane_installed": False,
        }

    def _verify_public_routes(self, subnet_ids: set[str], vpc_id: str) -> None:
        main_tables: list[dict[str, Any]] | None = None
        for subnet_id in subnet_ids:
            tables = self.ec2.describe_route_tables(
                Filters=[{"Name": "association.subnet-id", "Values": [subnet_id]}]
            )["RouteTables"]
            if not tables:
                if main_tables is None:
                    main_tables = self.ec2.describe_route_tables(
                        Filters=[
                            {"Name": "vpc-id", "Values": [vpc_id]},
                            {"Name": "association.main", "Values": ["true"]},
                        ]
                    )["RouteTables"]
                tables = main_tables
            if len(tables) != 1 or not any(
                route.get("DestinationCidrBlock") == "0.0.0.0/0"
                and route.get("GatewayId", "").startswith("igw-")
                and route.get("State") == "active"
                for route in tables[0]["Routes"]
            ):
                raise EnvironmentOperationError("control plane subnet lacks a public route")

    @staticmethod
    def _run(
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        timeout: int,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode != 0:
            raise EnvironmentOperationError(f"{command[0]} command failed")
        return result
