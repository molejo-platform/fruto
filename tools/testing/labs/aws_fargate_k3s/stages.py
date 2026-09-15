"""Stage-specific M3-M9 preparation and acceptance effects."""

from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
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
    ClusterOutput,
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
RDS_REGIONAL_CA_URL = "https://truststore.pki.rds.amazonaws.com/{region}/{region}-bundle.pem"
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
        self.service_discovery = None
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
                "registry_repository_arns": [registry.repositories["control_plane_api"].arn],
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
                "registry_repository_arns": [
                    registry.repositories[role].arn for role in ("control_plane_api", "console_web")
                ],
                "database_security_group_id": database["database_security_group_id"],
                "database_secret_name": database["secret_name"],
            }
        if stage == "control_plane":
            database = self._database_infra(stage_proofs, record.identity)
            host = ControlPlaneHostOutput.from_dict(
                self._contract(stage_proofs, "control_plane_host"), record.identity
            )
            delivery = self._delivery(record)
            vpc = self.ec2.describe_vpcs(VpcIds=[network["vpc_id"]])["Vpcs"][0]
            control_plane = config["control_plane"]
            host_config = config["control_plane_host"]
            return {
                **values,
                "subnet_ids": [subnet["subnet_id"] for subnet in network["public_subnets"]],
                "vpc_cidr": vpc["CidrBlock"],
                "cluster_arn": host.cluster_arn,
                "execution_role_arn": host.execution_role_arn,
                "task_role_arn": host.task_role_arn,
                "log_group": host.log_group,
                "target_group_arn": host.target_group_arn,
                "task_security_group_id": host.task_security_group_id,
                "database_secret_name": database["secret_name"],
                "database_ca_pem": self._ensure_regional_rds_ca(record),
                "control_plane_image": delivery.images["control_plane_api"].reference,
                "console_image": delivery.images["console_web"].reference,
                "hostname": host.hostname,
                "architecture": host_config["architecture"],
                "cpu": host_config["cpu"],
                "memory_mib": host_config["memory_mib"],
                "replicas": control_plane["replicas"],
                "owner_hash_parameter_name": self._owner_hash_parameter(record),
            }
        if stage == "cluster":
            cluster = config["cluster"]
            try:
                pull_policy_arn = stage_proofs["registry"]["outputs"]["pull_policy_arn"]
            except (KeyError, TypeError) as exc:
                raise EnvironmentOperationError("registry pull policy proof is missing") from exc
            provider_key = self._credential_provider_key(record)
            return {
                **values,
                "vpc_id": network["vpc_id"],
                "subnet_id": network["public_subnets"][0]["subnet_id"],
                "ami_id": cluster["ami_id"],
                "instance_type": cluster["instance_type"],
                "root_disk_gib": cluster["root_disk_gib"],
                "registry_pull_policy_arn": pull_policy_arn,
                "records_bucket": config["backend"]["records_bucket"],
                "credential_provider_key": provider_key,
            }
        if stage == "runtime":
            host = ControlPlaneHostOutput.from_dict(
                self._contract(stage_proofs, "control_plane_host"), record.identity
            )
            cluster = stage_proofs.get("cluster", {}).get("outputs", {}).get("cluster", {})
            if not isinstance(cluster, dict):
                raise EnvironmentOperationError("cluster proof is missing")
            delivery = self._delivery(record)
            artifact_keys = [
                self._artifact_key(record, delivery.artifacts[role])
                for role in ("molejoctl", "molejo_cluster_chart")
            ]
            return {
                **values,
                "vpc_id": network["vpc_id"],
                "https_listener_arn": host.listener_arn,
                "control_plane_hostname": host.hostname,
                "alb_security_group_id": self.elbv2.describe_load_balancers(
                    LoadBalancerArns=[host.alb_arn]
                )["LoadBalancers"][0]["SecurityGroups"][0],
                "task_security_group_id": host.task_security_group_id,
                "cluster_security_group_id": cluster["security_group_id"],
                "execution_role_name": host.execution_role_arn.rsplit("/", 1)[-1],
                "node_role_name": cluster["role_name"],
                "records_bucket": config["backend"]["records_bucket"],
                "artifact_keys": artifact_keys,
            }
        if stage == "stateless_application":
            host = ControlPlaneHostOutput.from_dict(
                self._contract(stage_proofs, "control_plane_host"), record.identity
            )
            cluster = stage_proofs.get("cluster", {}).get("outputs", {}).get("cluster", {})
            if not isinstance(cluster, dict):
                raise EnvironmentOperationError("cluster proof is missing")
            domain = config["domain"]
            return {
                **values,
                "vpc_id": network["vpc_id"],
                "hosted_zone_id": domain["hosted_zone_id"],
                "base_domain": domain["base_domain"],
                "load_balancer_arn": host.alb_arn,
                "https_listener_arn": host.listener_arn,
                "cluster_instance_id": cluster["instance_id"],
                "cluster_security_group_id": cluster["security_group_id"],
                "node_role_name": cluster["role_name"],
            }
        if stage == "stateful_application":
            host = ControlPlaneHostOutput.from_dict(
                self._contract(stage_proofs, "control_plane_host"), record.identity
            )
            cluster = stage_proofs.get("cluster", {}).get("outputs", {}).get("cluster", {})
            stateless = (
                stage_proofs.get("stateless_application", {}).get("outputs", {}).get("edge", {})
            )
            instance = self.ec2.describe_instances(InstanceIds=[cluster["instance_id"]])[
                "Reservations"
            ][0]["Instances"][0]
            return {
                **values,
                "hosted_zone_id": config["domain"]["hosted_zone_id"],
                "base_domain": config["domain"]["base_domain"],
                "cluster_public_ip": instance["PublicIpAddress"],
                "cluster_security_group_id": cluster["security_group_id"],
                "authorized_cidr": config["stateful_application"]["authorized_cidr"],
                "task_role_name": host.task_role_arn.rsplit("/", 1)[-1],
                "execution_role_name": host.execution_role_arn.rsplit("/", 1)[-1],
                "testkit_repository": stateless["testkit_repository"],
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
        if stage == "control_plane":
            return self._verify_control_plane(record, proof)
        if stage == "cluster":
            return self._verify_cluster(record, proof)
        if stage == "runtime":
            return self._verify_runtime(record, proof)
        if stage == "stateless_application":
            return self._verify_stateless_application(record, proof)
        if stage == "stateful_application":
            return self._verify_stateful_application(record, proof)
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
        self.service_discovery = self.session.client(
            "servicediscovery", region_name=region, config=self.config
        )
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
            try:
                backups = self.rds.describe_db_instance_automated_backups(
                    DBInstanceIdentifier=identifier
                )["DBInstanceAutomatedBackups"]
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "DBInstanceAutomatedBackupNotFound":
                    raise
                backups = []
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
        if stage == "control_plane":
            self._delete_task_definition_family(
                f"molejo-{record.identity.environment_id}-control-plane-jobs"
            )
            self._delete_task_definition_family(
                f"molejo-{record.identity.environment_id}-control-plane"
            )
            for name in (
                self._owner_password_parameter(record),
                self._owner_hash_parameter(record),
            ):
                try:
                    self.ssm.delete_parameter(Name=name)
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "ParameterNotFound":
                        raise
                self._require_parameter_absent(name)
            self._require_parameter_absent(
                f"/molejo/labs/{record.identity.environment_id}/outputs/control-plane"
            )
            return {"service_absent": True, "bootstrap_secrets_absent": True}
        if stage == "cluster":
            if proof:
                cluster = proof.get("outputs", {}).get("cluster", {})
                instance_id = cluster.get("instance_id")
                if instance_id:
                    try:
                        reservations = self.ec2.describe_instances(InstanceIds=[instance_id])[
                            "Reservations"
                        ]
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                            raise
                        reservations = []
                    states = {
                        instance["State"]["Name"]
                        for reservation in reservations
                        for instance in reservation["Instances"]
                    }
                    if states - {"terminated"}:
                        raise EnvironmentOperationError("cluster teardown left its instance")
                for group_id in (cluster.get("security_group_id"),):
                    if group_id:
                        self._require_security_group_absent(group_id)
                volume_id = cluster.get("root_volume_id")
                if volume_id:
                    try:
                        volumes = self.ec2.describe_volumes(VolumeIds=[volume_id])["Volumes"]
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] != "InvalidVolume.NotFound":
                            raise
                        volumes = []
                    if volumes:
                        raise EnvironmentOperationError("cluster teardown left its root volume")
                role_name = cluster.get("role_name")
                if role_name:
                    self._require_role_absent(role_name)
                profile_name = cluster.get("instance_profile_name")
                if profile_name:
                    try:
                        self.iam.get_instance_profile(InstanceProfileName=profile_name)
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] != "NoSuchEntity":
                            raise
                    else:
                        raise EnvironmentOperationError(
                            "cluster teardown left its instance profile"
                        )
            cluster_output = f"/molejo/labs/{record.identity.environment_id}/outputs/cluster"
            try:
                self.ssm.delete_parameter(Name=cluster_output)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ParameterNotFound":
                    raise
            self._require_parameter_absent(cluster_output)
            return {"instance_absent": True, "volume_absent": True, "role_absent": True}
        if stage == "runtime":
            if proof:
                runtime = proof.get("outputs", {}).get("runtime", {})
                for operation, resource_id in (
                    (self.service_discovery.get_service, runtime.get("service_id")),
                    (self.service_discovery.get_namespace, runtime.get("namespace_id")),
                ):
                    if not resource_id:
                        continue
                    try:
                        operation(Id=resource_id)
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] not in {
                            "ResourceNotFoundException",
                            "ServiceNotFound",
                            "NamespaceNotFound",
                        }:
                            raise
                    else:
                        raise EnvironmentOperationError(
                            "runtime teardown left a service-discovery resource"
                        )
            for name in self._agent_secret_parameters(record):
                try:
                    self.ssm.delete_parameter(Name=name)
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "ParameterNotFound":
                        raise
                self._require_parameter_absent(name)
            return {"service_discovery_absent": True, "agent_secrets_absent": True}
        if stage == "stateless_application":
            repository = f"molejo-lab/{record.identity.environment_id}/testkit"
            try:
                self.ecr.describe_repositories(repositoryNames=[repository])
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "RepositoryNotFoundException":
                    raise
            else:
                raise EnvironmentOperationError("stateless teardown left the Testkit repository")
            if proof:
                edge = proof.get("outputs", {}).get("edge", {})
                if edge.get("load_balancer_arn"):
                    try:
                        self.elbv2.describe_load_balancers(
                            LoadBalancerArns=[edge["load_balancer_arn"]]
                        )
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] == "LoadBalancerNotFound":
                            raise EnvironmentOperationError(
                                "stateless teardown removed the shared load balancer"
                            ) from exc
                        raise
                if edge.get("listener_rule_arn"):
                    self._require_listener_rule_absent(edge["listener_rule_arn"])
                if edge.get("target_group_arn"):
                    self._require_target_group_absent(edge["target_group_arn"])
                for key in ("alb_to_k3s_rule_id", "k3s_from_alb_rule_id"):
                    if edge.get(key):
                        self._require_security_group_rule_absent(edge[key])
            for hostname in (
                f"testkit-{record.identity.environment_id}.",
                f"pool-{record.identity.environment_id}.",
            ):
                fqdn = hostname + record.resolved_config["domain"]["base_domain"]
                record_sets = self.route53.list_resource_record_sets(
                    HostedZoneId=record.resolved_config["domain"]["hosted_zone_id"],
                    StartRecordName=fqdn,
                    StartRecordType="A",
                    MaxItems="1",
                )["ResourceRecordSets"]
                if record_sets and record_sets[0]["Name"].rstrip(".") == fqdn:
                    raise EnvironmentOperationError("stateless teardown left a DNS record")
            return {
                "edge_routing_absent": True,
                "shared_load_balancer_preserved": bool(proof),
                "testkit_repository_absent": True,
            }
        if stage == "stateful_application":
            if proof:
                stateful = proof.get("outputs", {}).get("stateful", {})
                if stateful.get("ingress_rule_id"):
                    self._require_security_group_rule_absent(stateful["ingress_rule_id"])
                table = stateful.get("secret_table_name")
                if table:
                    try:
                        self.session.client("dynamodb", region_name=self.region).describe_table(
                            TableName=table
                        )
                    except ClientError as exc:
                        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                            raise
                    else:
                        raise EnvironmentOperationError("stateful teardown left its secret table")
            hostname = f"pg-{record.identity.environment_id}.{record.resolved_config['domain']['base_domain']}"
            records = self.route53.list_resource_record_sets(
                HostedZoneId=record.resolved_config["domain"]["hosted_zone_id"],
                StartRecordName=hostname,
                StartRecordType="A",
                MaxItems="1",
            )["ResourceRecordSets"]
            if records and records[0]["Name"].rstrip(".") == hostname:
                raise EnvironmentOperationError("stateful teardown left its DNS record")
            self._require_parameter_absent(self._parameter_fingerprint_name(record))
            return {"dns_absent": True, "ingress_absent": True, "secret_table_absent": True}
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

    def before_destroy(
        self, stage: str, record: EnvironmentRecord, proof: dict[str, Any] | None
    ) -> None:
        if stage == "stateful_application":
            try:
                cluster = self._cluster_contract(record)
                command = self.ssm.send_command(
                    InstanceIds=[cluster.instance_id],
                    DocumentName="AWS-RunShellScript",
                    Parameters={
                        "commands": [
                            "k3s kubectl -n molejo-system delete gateway molejo --ignore-not-found --wait=true"
                        ]
                    },
                    TimeoutSeconds=300,
                )["Command"]["CommandId"]
                self._wait_command(command, cluster.instance_id)
            finally:
                try:
                    self.ssm.delete_parameter(Name=self._parameter_fingerprint_name(record))
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "ParameterNotFound":
                        raise
            return
        if stage == "stateless_application":
            try:
                cluster = ClusterOutput.from_dict(
                    json.loads(
                        self.ssm.get_parameter(
                            Name=f"/molejo/labs/{record.identity.environment_id}/outputs/cluster"
                        )["Parameter"]["Value"]
                    ),
                    record.identity,
                )
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ParameterNotFound":
                    return
                raise
            command = self.ssm.send_command(
                InstanceIds=[cluster.instance_id],
                DocumentName="AWS-RunShellScript",
                Parameters={
                    "commands": [
                        (
                            "k3s kubectl -n kube-system delete helmchart traefik "
                            "--ignore-not-found; k3s kubectl delete namespace "
                            "publication-edge traefik --ignore-not-found --wait=true"
                        )
                    ]
                },
                TimeoutSeconds=600,
            )["Command"]["CommandId"]
            self._wait_command(command, cluster.instance_id)
            return
        if stage != "runtime":
            return
        control = self._control_plane_infra(record)
        host = ControlPlaneHostOutput.from_dict(
            self._control_plane_host_contract(record), record.identity
        )
        self.ecs.update_service(
            cluster=control["cluster_arn"],
            service=control["service_name"],
            taskDefinition=control["task_definition_arn"],
            serviceRegistries=[],
            loadBalancers=[
                {
                    "targetGroupArn": host.target_group_arn,
                    "containerName": "console-web",
                    "containerPort": 8080,
                }
            ],
            forceNewDeployment=True,
        )
        self.ecs.get_waiter("services_stable").wait(
            cluster=control["cluster_arn"],
            services=[control["service_name"]],
            WaiterConfig={"Delay": 10, "MaxAttempts": 120},
        )
        self._delete_task_definition_family(
            f"molejo-{record.identity.environment_id}-control-plane-runtime"
        )

    def _delete_task_definition_family(self, family: str) -> None:
        for status in ("ACTIVE", "INACTIVE"):
            paginator = self.ecs.get_paginator("list_task_definitions")
            arns = [
                arn
                for page in paginator.paginate(familyPrefix=family, status=status, sort="DESC")
                for arn in page.get("taskDefinitionArns", [])
                if arn.rsplit("/", 1)[-1].split(":", 1)[0] == family
            ]
            if status == "ACTIVE":
                for arn in arns:
                    self.ecs.deregister_task_definition(taskDefinition=arn)
            elif arns:
                for offset in range(0, len(arns), 10):
                    self.ecs.delete_task_definitions(taskDefinitions=arns[offset : offset + 10])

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
            raise EnvironmentOperationError("stage teardown left a target group")

    def _require_listener_rule_absent(self, arn: str) -> None:
        try:
            self.elbv2.describe_rules(RuleArns=[arn])
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "RuleNotFound":
                raise
        else:
            raise EnvironmentOperationError("stage teardown left a listener rule")

    def _require_security_group_rule_absent(self, rule_id: str) -> None:
        try:
            self.ec2.describe_security_group_rules(SecurityGroupRuleIds=[rule_id])
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidSecurityGroupRuleId.NotFound":
                raise
        else:
            raise EnvironmentOperationError("stage teardown left a security group rule")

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

    def _ensure_regional_rds_ca(self, record: EnvironmentRecord) -> str:
        region = record.identity.region
        key = (
            f"tests/molejo/environments/{record.identity.environment_id}/"
            f"artifacts/rds/{region}-bundle.pem"
        )
        bucket = record.resolved_config["backend"]["records_bucket"]
        contents = self.store.get_bytes(bucket, key)
        if contents is None:
            try:
                with urllib.request.urlopen(
                    RDS_REGIONAL_CA_URL.format(region=region), timeout=30
                ) as response:
                    contents = response.read()
            except OSError as exc:
                raise EnvironmentOperationError("regional RDS CA download failed") from exc
            self.store.put_bytes(bucket, key, contents, "application/x-pem-file")
        if not contents or len(contents) > 8192 or contents.count(b"BEGIN CERTIFICATE") < 1:
            raise EnvironmentOperationError("regional RDS CA bundle is invalid")
        try:
            return contents.decode("ascii")
        except UnicodeDecodeError as exc:
            raise EnvironmentOperationError("regional RDS CA bundle is invalid") from exc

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
        packaged = self._publish_files(record, revision, platform, images)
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

    def _delivery(self, record: EnvironmentRecord) -> DeliveryRecord:
        raw = self.store.get_json(
            record.resolved_config["backend"]["records_bucket"],
            self._locator_delivery_key(record),
        )
        if raw is None:
            raise EnvironmentOperationError("delivery record is missing")
        delivery = DeliveryRecord.from_dict(raw, record.identity)
        self._require_delivery_config(record, delivery)
        return delivery

    @staticmethod
    def _artifact_key(record: EnvironmentRecord, artifact: ArtifactRef) -> str:
        prefix = f"s3://{record.resolved_config['backend']['records_bucket']}/"
        if not artifact.uri.startswith(prefix):
            raise EnvironmentOperationError("delivery artifact is outside records bucket")
        return artifact.uri.removeprefix(prefix)

    def _control_plane_infra(self, record: EnvironmentRecord) -> dict[str, Any]:
        value = self.ssm.get_parameter(
            Name=f"/molejo/labs/{record.identity.environment_id}/outputs/control-plane"
        )["Parameter"]["Value"]
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise EnvironmentOperationError("control plane output is invalid") from exc
        if not isinstance(parsed, dict):
            raise EnvironmentOperationError("control plane output is invalid")
        return parsed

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
        self._link_buildx_plugin(docker_config)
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

    @staticmethod
    def _link_buildx_plugin(docker_config: Path) -> None:
        configured = Path(os.environ.get("DOCKER_CONFIG", Path.home() / ".docker"))
        candidates = (
            configured / "cli-plugins/docker-buildx",
            Path("/Applications/Docker.app/Contents/Resources/cli-plugins/docker-buildx"),
            Path("/usr/local/libexec/docker/cli-plugins/docker-buildx"),
            Path("/usr/libexec/docker/cli-plugins/docker-buildx"),
        )
        source = next((candidate for candidate in candidates if candidate.is_file()), None)
        if source is None:
            raise EnvironmentOperationError("Docker Buildx plugin path is unavailable")
        destination = docker_config / "cli-plugins/docker-buildx"
        destination.parent.mkdir(mode=0o700)
        destination.symlink_to(source.resolve())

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
        self,
        record: EnvironmentRecord,
        revision: str,
        platform: str,
        images: dict[str, ImageRef],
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
            charts = Path(temporary) / "charts"
            bundle_command = [
                "go",
                "-C",
                "tools",
                "run",
                "./cmd/conformance-bundle",
                "--output",
                str(charts),
                "--version",
                f"0.0.0-lab.{revision[:12]}",
            ]
            for role in sorted(images):
                bundle_command.extend(
                    ["--image", f"{role.replace('_', '-')}={images[role].reference}"]
                )
            bundle_env = {**os.environ, "GOCACHE": str(ROOT / ".local/go-cache")}
            self._run(bundle_command, env=bundle_env, timeout=1800)
            cluster_chart = next(charts.glob("molejo-cluster-*.tgz"), None)
            control_plane_chart = next(charts.glob("molejo-control-plane-*.tgz"), None)
            if cluster_chart is None or control_plane_chart is None:
                raise EnvironmentOperationError("conformance chart bundle is incomplete")
            payloads = {
                "molejoctl": output.read_bytes(),
                "molejo_cluster_chart": cluster_chart.read_bytes(),
                "molejo_control_plane_chart": control_plane_chart.read_bytes(),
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
    def _owner_password_parameter(record: EnvironmentRecord) -> str:
        return f"/molejo/labs/{record.identity.environment_id}/secrets/owner-password"

    @staticmethod
    def _owner_hash_parameter(record: EnvironmentRecord) -> str:
        return f"/molejo/labs/{record.identity.environment_id}/secrets/owner-password-hash"

    @staticmethod
    def _credential_provider_key(record: EnvironmentRecord) -> str:
        return (
            f"tests/molejo/environments/{record.identity.environment_id}/"
            "artifacts/k3s/ecr-credential-provider"
        )

    def _ensure_owner_credentials(self, record: EnvironmentRecord) -> str:
        password_name = self._owner_password_parameter(record)
        hash_name = self._owner_hash_parameter(record)
        try:
            password = self.ssm.get_parameter(Name=password_name, WithDecryption=True)["Parameter"][
                "Value"
            ]
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ParameterNotFound":
                raise
            password = secrets.token_urlsafe(32)
            self.ssm.put_parameter(
                Name=password_name,
                Description="Molejo lab owner password",
                Type="SecureString",
                Value=password,
                Tags=[
                    {"Key": "ManagedBy", "Value": "molejo-test-tools"},
                    {"Key": "EnvironmentId", "Value": record.identity.environment_id},
                ],
            )
        try:
            self.ssm.get_parameter(Name=hash_name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ParameterNotFound":
                raise
            env = {
                **os.environ,
                "GOCACHE": str(ROOT / ".local/go-cache"),
            }
            password_hash = self._run(
                [
                    "go",
                    "run",
                    "./services/control-plane-api/cmd/control-plane-api",
                    "hash-password",
                ],
                env=env,
                input_text=password,
                timeout=300,
            ).stdout.strip()
            if not password_hash.startswith("$argon2id$"):
                raise EnvironmentOperationError("owner password hash is invalid") from None
            self.ssm.put_parameter(
                Name=hash_name,
                Description="Molejo lab owner password hash",
                Type="SecureString",
                Value=password_hash,
                Tags=[
                    {"Key": "ManagedBy", "Value": "molejo-test-tools"},
                    {"Key": "EnvironmentId", "Value": record.identity.environment_id},
                ],
            )
        return password

    def _verify_control_plane(
        self, record: EnvironmentRecord, proof: dict[str, Any]
    ) -> dict[str, Any]:
        details = proof.get("outputs", {}).get("control_plane", {})
        required = {
            "cluster_arn",
            "service_name",
            "task_definition_arn",
            "hostname",
            "workspace_id",
            "owner_password_ref",
            "owner_hash_ref",
        }
        if not isinstance(details, dict) or not required.issubset(details):
            raise EnvironmentOperationError("control plane infrastructure output is incomplete")
        password = self._ensure_owner_credentials(record)
        job_definition = self._register_control_plane_job(record, details)
        try:
            self._run_control_plane_job(record, details, job_definition, "migrate")
            self._run_control_plane_job(record, details, job_definition, "bootstrap")
        finally:
            self.ecs.deregister_task_definition(taskDefinition=job_definition)

        self.ecs.update_service(
            cluster=details["cluster_arn"],
            service=details["service_name"],
            desiredCount=record.resolved_config["control_plane"]["replicas"],
        )
        self.ecs.get_waiter("services_stable").wait(
            cluster=details["cluster_arn"],
            services=[details["service_name"]],
            WaiterConfig={"Delay": 10, "MaxAttempts": 120},
        )
        first_tasks = self.ecs.list_tasks(
            cluster=details["cluster_arn"], serviceName=details["service_name"]
        )["taskArns"]
        if len(first_tasks) != 1:
            raise EnvironmentOperationError("control plane service does not have exactly one task")
        session = self._verify_control_plane_http(
            details["hostname"], password, details["workspace_id"]
        )

        self.ecs.update_service(
            cluster=details["cluster_arn"],
            service=details["service_name"],
            forceNewDeployment=True,
        )
        self.ecs.get_waiter("services_stable").wait(
            cluster=details["cluster_arn"],
            services=[details["service_name"]],
            WaiterConfig={"Delay": 10, "MaxAttempts": 120},
        )
        replacement_tasks = self.ecs.list_tasks(
            cluster=details["cluster_arn"], serviceName=details["service_name"]
        )["taskArns"]
        if len(replacement_tasks) != 1 or replacement_tasks == first_tasks:
            raise EnvironmentOperationError("control plane task replacement was not observed")
        self._verify_control_plane_http(details["hostname"], password, details["workspace_id"])
        return {
            "stage": "control_plane",
            "https_ready": True,
            "unauthenticated_request_rejected": True,
            "authenticated_identity": session["user"]["username"],
            "workspace_id": details["workspace_id"],
            "replicas": 1,
            "migration_and_bootstrap_repeated": True,
            "task_replacement_observed": True,
            "data_preserved_after_replacement": True,
            "workload_destination_ready": False,
            "owner_password_ref": details["owner_password_ref"],
        }

    def _register_control_plane_job(
        self, record: EnvironmentRecord, details: dict[str, Any]
    ) -> str:
        service_definition = self.ecs.describe_task_definition(
            taskDefinition=details["task_definition_arn"]
        )["taskDefinition"]
        service_container = next(
            item
            for item in service_definition["containerDefinitions"]
            if item["name"] == "control-plane-api"
        )
        container = {
            "name": "control-plane-api",
            "image": service_container["image"],
            "essential": True,
            "environment": [
                *service_container.get("environment", []),
                {"name": "MOLEJO_WORKSPACE_ID", "value": details["workspace_id"]},
            ],
            "secrets": [
                *service_container.get("secrets", []),
                {
                    "name": "MOLEJO_OWNER_PASSWORD_HASH",
                    "valueFrom": (
                        f"arn:aws:ssm:{record.identity.region}:{record.identity.account_id}:"
                        f"parameter{self._owner_hash_parameter(record)}"
                    ),
                },
            ],
            "logConfiguration": service_container["logConfiguration"],
        }
        response = self.ecs.register_task_definition(
            family=f"molejo-{record.identity.environment_id}-control-plane-jobs",
            taskRoleArn=service_definition["taskRoleArn"],
            executionRoleArn=service_definition["executionRoleArn"],
            networkMode="awsvpc",
            containerDefinitions=[container],
            requiresCompatibilities=["FARGATE"],
            cpu=service_definition["cpu"],
            memory=service_definition["memory"],
            runtimePlatform=service_definition["runtimePlatform"],
            tags=[
                {"key": "ManagedBy", "value": "molejo-test-tools"},
                {"key": "EnvironmentId", "value": record.identity.environment_id},
            ],
        )
        return response["taskDefinition"]["taskDefinitionArn"]

    def _run_control_plane_job(
        self,
        record: EnvironmentRecord,
        details: dict[str, Any],
        task_definition: str,
        command: str,
    ) -> None:
        subnets = [
            item["subnet_id"] for item in record.resolved_config["network"]["public_subnets"]
        ]
        host = ControlPlaneHostOutput.from_dict(
            self._control_plane_host_contract(record),
            record.identity,
        )
        response = self.ecs.run_task(
            cluster=details["cluster_arn"],
            taskDefinition=task_definition,
            launchType="FARGATE",
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": subnets,
                    "securityGroups": [host.task_security_group_id],
                    "assignPublicIp": "ENABLED",
                }
            },
            overrides={"containerOverrides": [{"name": "control-plane-api", "command": [command]}]},
            tags=[
                {"key": "ManagedBy", "value": "molejo-test-tools"},
                {"key": "EnvironmentId", "value": record.identity.environment_id},
            ],
        )
        if response.get("failures") or len(response.get("tasks", [])) != 1:
            raise EnvironmentOperationError(f"control plane {command} task did not start")
        task_arn = response["tasks"][0]["taskArn"]
        self.ecs.get_waiter("tasks_stopped").wait(
            cluster=details["cluster_arn"],
            tasks=[task_arn],
            WaiterConfig={"Delay": 5, "MaxAttempts": 240},
        )
        task = self.ecs.describe_tasks(cluster=details["cluster_arn"], tasks=[task_arn])["tasks"][0]
        container = task.get("containers", [{}])[0]
        if container.get("exitCode") != 0:
            raise EnvironmentOperationError(f"control plane {command} task failed")

    def _control_plane_host_contract(self, record: EnvironmentRecord) -> dict[str, Any]:
        value = self.ssm.get_parameter(
            Name=f"/molejo/labs/{record.identity.environment_id}/outputs/control-plane-host"
        )["Parameter"]["Value"]
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise EnvironmentOperationError("control plane host output is invalid") from exc

    def _verify_control_plane_http(
        self, hostname: str, password: str, workspace_id: str
    ) -> dict[str, Any]:
        origin = f"https://{hostname}"
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        deadline = time.monotonic() + 600
        last_error: BaseException | None = None
        while time.monotonic() < deadline:
            try:
                with opener.open(origin + "/readyz", timeout=30) as response:
                    if response.status != 200:
                        raise EnvironmentOperationError("control plane console is not ready")
                try:
                    opener.open(origin + "/api/v1/workspaces", timeout=30)
                except urllib.error.HTTPError as exc:
                    if exc.code != 401:
                        raise
                else:
                    raise EnvironmentOperationError("protected API accepted an anonymous request")
                request = urllib.request.Request(
                    origin + "/api/v1/session",
                    data=json.dumps({"username": "owner", "password": password}).encode(),
                    headers={"Content-Type": "application/json", "Origin": origin},
                    method="POST",
                )
                with opener.open(request, timeout=30) as response:
                    session = json.load(response)
                with opener.open(origin + "/api/v1/workspaces", timeout=30) as response:
                    workspaces = json.load(response)["items"]
                if workspace_id not in {item["id"] for item in workspaces}:
                    raise EnvironmentOperationError("bootstrap workspace is not visible")
                return session
            except (OSError, KeyError, ValueError, urllib.error.HTTPError) as exc:
                last_error = exc
                time.sleep(5)
        raise EnvironmentOperationError(
            "control plane authenticated probe timed out"
        ) from last_error

    def _verify_cluster(self, record: EnvironmentRecord, proof: dict[str, Any]) -> dict[str, Any]:
        cluster = proof.get("outputs", {}).get("cluster", {})
        required = {
            "instance_id",
            "private_ip",
            "security_group_id",
            "role_name",
            "instance_profile_name",
            "root_volume_id",
        }
        if not isinstance(cluster, dict) or not required.issubset(cluster):
            raise EnvironmentOperationError("cluster infrastructure output is incomplete")
        instance = self.ec2.describe_instances(InstanceIds=[cluster["instance_id"]])[
            "Reservations"
        ][0]["Instances"][0]
        if (
            instance["State"]["Name"] != "running"
            or instance.get("PublicIpAddress") is None
            or instance["MetadataOptions"]["HttpTokens"] != "required"
            or instance["MetadataOptions"]["HttpPutResponseHopLimit"] != 1
        ):
            raise EnvironmentOperationError("cluster instance differs from the isolated topology")
        rules = self.ec2.describe_security_group_rules(
            Filters=[{"Name": "group-id", "Values": [cluster["security_group_id"]]}]
        )["SecurityGroupRules"]
        if any(not rule["IsEgress"] for rule in rules):
            raise EnvironmentOperationError("cluster security group exposes inbound traffic")

        provider = self._publish_credential_provider(record)
        installer = self._publish_k3s_installer(record)
        self._wait_ssm_online(cluster["instance_id"])
        delivery = self._delivery(record)
        image = delivery.images["console_web"].reference
        config = record.resolved_config["cluster"]
        bucket = record.resolved_config["backend"]["records_bucket"]
        provider_key = self._credential_provider_key(record)
        installer_key = (
            f"tests/molejo/environments/{record.identity.environment_id}/artifacts/k3s/install.sh"
        )
        script = f"""set -Eeuo pipefail
install -d -m 0755 /etc/rancher/k3s /usr/local/libexec/kubelet-credential-providers
aws s3 cp 's3://{bucket}/{provider_key}' /usr/local/libexec/kubelet-credential-providers/ecr-credential-provider
echo '{provider["sha256"]}  /usr/local/libexec/kubelet-credential-providers/ecr-credential-provider' | sha256sum -c -
chmod 0755 /usr/local/libexec/kubelet-credential-providers/ecr-credential-provider
cat >/etc/rancher/k3s/credential-provider-config.yaml <<'EOF'
apiVersion: kubelet.config.k8s.io/v1
kind: CredentialProviderConfig
providers:
  - name: ecr-credential-provider
    matchImages:
      - '*.dkr.ecr.*.amazonaws.com'
      - '*.dkr.ecr.*.amazonaws.com.cn'
      - '*.dkr.ecr-fips.*.amazonaws.com'
    defaultCacheDuration: 12h
    apiVersion: credentialprovider.kubelet.k8s.io/v1
EOF
aws s3 cp 's3://{bucket}/{installer_key}' /tmp/k3s-install.sh
echo '{installer["sha256"]}  /tmp/k3s-install.sh' | sha256sum -c -
chmod 0700 /tmp/k3s-install.sh
INSTALL_K3S_VERSION='{config["k3s_version"]}' INSTALL_K3S_EXEC='server --disable=traefik --disable=servicelb --write-kubeconfig-mode=0600 --kubelet-arg=image-credential-provider-config=/etc/rancher/k3s/credential-provider-config.yaml --kubelet-arg=image-credential-provider-bin-dir=/usr/local/libexec/kubelet-credential-providers' /tmp/k3s-install.sh
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
for attempt in $(seq 1 60); do test -n "$(k3s kubectl get node -o name 2>/dev/null)" && break; sleep 5; done
test -n "$(k3s kubectl get node -o name)"
k3s kubectl wait node --all --for=condition=Ready --timeout=300s
for attempt in $(seq 1 60); do k3s kubectl -n default get serviceaccount default >/dev/null 2>&1 && break; sleep 5; done
k3s kubectl -n default get serviceaccount default >/dev/null
k3s kubectl delete pod molejo-ecr-pull --ignore-not-found --wait=true
k3s ctr images rm '{image}' || true
k3s kubectl run molejo-ecr-pull --image='{image}' --env=MOLEJO_CONSOLE_API_MODE=local-http --restart=Never
k3s kubectl wait pod/molejo-ecr-pull --for=condition=Ready --timeout=300s
k3s kubectl delete pod molejo-ecr-pull --wait=true
systemctl restart k3s
for attempt in $(seq 1 60); do k3s kubectl get --raw=/readyz >/dev/null 2>&1 && break; sleep 5; done
k3s kubectl get --raw=/readyz >/dev/null
k3s ctr images rm '{image}' || true
k3s kubectl run molejo-ecr-pull --image='{image}' --env=MOLEJO_CONSOLE_API_MODE=local-http --restart=Never
k3s kubectl wait pod/molejo-ecr-pull --for=condition=Ready --timeout=300s
k3s kubectl delete pod molejo-ecr-pull --wait=true
printf 'cluster_uid=%s\n' "$(k3s kubectl get namespace kube-system -o jsonpath='{{.metadata.uid}}')"
"""
        command_id = self.ssm.send_command(
            InstanceIds=[cluster["instance_id"]],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script]},
            TimeoutSeconds=1800,
        )["Command"]["CommandId"]
        invocation = self._wait_command(command_id, cluster["instance_id"])
        match = re.search(
            r"^cluster_uid=([^\s]+)$",
            invocation.get("StandardOutputContent", ""),
            re.MULTILINE,
        )
        if not match:
            raise EnvironmentOperationError("cluster identity was not observed")
        contract = ClusterOutput(
            1,
            COMPOSITION,
            "cluster",
            record.identity.environment_id,
            record.identity.account_id,
            record.identity.region,
            cluster["instance_id"],
            match.group(1),
            config["k3s_version"],
            config["architecture"],
        )
        parameter = f"/molejo/labs/{record.identity.environment_id}/outputs/cluster"
        parameter_request = {
            "Name": parameter,
            "Description": "Molejo lab K3s output",
            "Type": "String",
            "Value": json.dumps(contract.to_dict(), separators=(",", ":"), sort_keys=True),
        }
        if self._parameter_exists(parameter):
            parameter_request["Overwrite"] = True
        else:
            parameter_request["Tags"] = [
                {"Key": "ManagedBy", "Value": "molejo-test-tools"},
                {"Key": "EnvironmentId", "Value": record.identity.environment_id},
            ]
        self.ssm.put_parameter(
            **parameter_request,
        )
        return {
            "stage": "cluster",
            "node_ready": True,
            "architecture": config["architecture"],
            "k3s_version": config["k3s_version"],
            "credential_provider_version": config["credential_provider_version"],
            "credential_provider_sha256": provider["sha256"],
            "k3s_installer_sha256": installer["sha256"],
            "ecr_pull_by_digest": True,
            "pull_repeated_after_k3s_restart": True,
            "credential_cache_duration": "12h",
            "natural_credential_expiration_observed": False,
            "administration": "ssm",
            "inbound_rule_count": 0,
            "kubeconfig_exported": False,
        }

    def _parameter_exists(self, name: str) -> bool:
        try:
            self.ssm.get_parameter(Name=name)
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ParameterNotFound":
                return False
            raise

    def _publish_credential_provider(self, record: EnvironmentRecord) -> dict[str, str]:
        config = record.resolved_config["cluster"]
        key = self._credential_provider_key(record)
        bucket = record.resolved_config["backend"]["records_bucket"]
        contents = self.store.get_bytes(bucket, key)
        if contents is None:
            with tempfile.TemporaryDirectory(prefix="molejo-ecr-provider-") as temporary:
                env = {
                    **os.environ,
                    "CGO_ENABLED": "0",
                    "GOOS": "linux",
                    "GOARCH": config["architecture"],
                    "GOPATH": temporary,
                    "GOCACHE": str(ROOT / ".local/go-cache"),
                    "GOMODCACHE": str(ROOT / ".local/go-mod-cache"),
                }
                self._run(
                    [
                        "go",
                        "install",
                        "k8s.io/cloud-provider-aws/cmd/ecr-credential-provider@"
                        + config["credential_provider_version"],
                    ],
                    env=env,
                    timeout=1800,
                )
                outputs = list(Path(temporary).glob("bin/**/ecr-credential-provider"))
                if len(outputs) != 1:
                    raise EnvironmentOperationError(
                        "ECR credential provider build output is invalid"
                    )
                contents = outputs[0].read_bytes()
            self.store.put_bytes(bucket, key, contents, "application/octet-stream")
        return {"key": key, "sha256": hashlib.sha256(contents).hexdigest()}

    def _publish_k3s_installer(self, record: EnvironmentRecord) -> dict[str, str]:
        key = f"tests/molejo/environments/{record.identity.environment_id}/artifacts/k3s/install.sh"
        bucket = record.resolved_config["backend"]["records_bucket"]
        contents = self.store.get_bytes(bucket, key)
        if contents is None:
            try:
                request = urllib.request.Request(
                    "https://get.k3s.io", headers={"User-Agent": "molejo-lab/1"}
                )
                with urllib.request.urlopen(request, timeout=30) as response:
                    contents = response.read()
            except OSError as exc:
                raise EnvironmentOperationError("K3s installer download failed") from exc
            if not contents.startswith(b"#!/bin/sh"):
                raise EnvironmentOperationError("K3s installer is invalid")
            self.store.put_bytes(bucket, key, contents, "text/x-shellscript")
        return {"key": key, "sha256": hashlib.sha256(contents).hexdigest()}

    @staticmethod
    def _agent_secret_parameters(record: EnvironmentRecord) -> tuple[str, ...]:
        prefix = f"/molejo/labs/{record.identity.environment_id}/secrets"
        return (
            f"{prefix}/agent-ca-cert",
            f"{prefix}/agent-ca-key",
            f"{prefix}/agent-server-cert",
            f"{prefix}/agent-server-key",
            f"{prefix}/agent-enrollment-token",
        )

    def _ensure_agent_tls(self, record: EnvironmentRecord, server_name: str) -> dict[str, str]:
        names = self._agent_secret_parameters(record)[:4]
        present = [self._parameter_exists(name) for name in names]
        if all(present):
            return dict(zip(("ca_cert", "ca_key", "server_cert", "server_key"), names, strict=True))
        if any(present):
            for name, exists in zip(names, present, strict=True):
                if exists:
                    self.ssm.delete_parameter(Name=name)
        with tempfile.TemporaryDirectory(prefix="molejo-agent-tls-") as temporary:
            directory = Path(temporary)
            ca_key, ca_cert = directory / "ca.key", directory / "ca.crt"
            server_key, server_request = directory / "server.key", directory / "server.csr"
            server_cert, extensions = directory / "server.crt", directory / "server.ext"
            extensions.write_text(
                f"subjectAltName=DNS:{server_name}\nextendedKeyUsage=serverAuth\n"
            )
            self._run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "ec",
                    "-pkeyopt",
                    "ec_paramgen_curve:P-256",
                    "-nodes",
                    "-days",
                    "30",
                    "-sha256",
                    "-subj",
                    "/CN=Molejo Lab Agent CA",
                    "-keyout",
                    str(ca_key),
                    "-out",
                    str(ca_cert),
                ],
                timeout=60,
            )
            self._run(
                [
                    "openssl",
                    "req",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-sha256",
                    "-subj",
                    f"/CN={server_name}",
                    "-keyout",
                    str(server_key),
                    "-out",
                    str(server_request),
                ],
                timeout=60,
            )
            self._run(
                [
                    "openssl",
                    "x509",
                    "-req",
                    "-in",
                    str(server_request),
                    "-CA",
                    str(ca_cert),
                    "-CAkey",
                    str(ca_key),
                    "-CAcreateserial",
                    "-days",
                    "7",
                    "-sha256",
                    "-extfile",
                    str(extensions),
                    "-out",
                    str(server_cert),
                ],
                timeout=60,
            )
            values = (
                ca_cert.read_text(),
                ca_key.read_text(),
                server_cert.read_text(),
                server_key.read_text(),
            )
        for name, value in zip(names, values, strict=True):
            self.ssm.put_parameter(
                Name=name,
                Description="Molejo lab Agent TLS material",
                Type="SecureString",
                Value=value,
                Tags=[
                    {"Key": "ManagedBy", "Value": "molejo-test-tools"},
                    {"Key": "EnvironmentId", "Value": record.identity.environment_id},
                ],
            )
        return dict(zip(("ca_cert", "ca_key", "server_cert", "server_key"), names, strict=True))

    def _api_session(
        self, record: EnvironmentRecord
    ) -> tuple[urllib.request.OpenerDirector, str, dict[str, Any]]:
        control = self._control_plane_infra(record)
        origin = f"https://{control['hostname']}"
        password = self.ssm.get_parameter(
            Name=self._owner_password_parameter(record), WithDecryption=True
        )["Parameter"]["Value"]
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        request = urllib.request.Request(
            origin + "/api/v1/session",
            data=json.dumps({"username": "owner", "password": password}).encode(),
            headers={"Content-Type": "application/json", "Origin": origin},
            method="POST",
        )
        try:
            with opener.open(request, timeout=30) as response:
                session = json.load(response)
        except urllib.error.HTTPError as exc:
            raise EnvironmentOperationError(
                f"control plane API POST /api/v1/session returned {exc.code}"
            ) from exc
        return opener, origin, session

    @staticmethod
    def _api_json(
        opener: urllib.request.OpenerDirector,
        origin: str,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        csrf: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "Origin": origin}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        if csrf:
            headers["X-CSRF-Token"] = csrf
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(origin + path, data=data, headers=headers, method=method)
        try:
            with opener.open(request, timeout=30) as response:
                if response.status == 204:
                    return {}
                return json.load(response)
        except urllib.error.HTTPError as exc:
            raise EnvironmentOperationError(
                f"control plane API {method} {path} returned {exc.code}"
            ) from exc

    def _ensure_cluster_invitation(self, record: EnvironmentRecord) -> str:
        opener, origin, session = self._api_session(record)
        clusters = self._api_json(opener, origin, "GET", "/api/v1/admin/clusters")["items"]
        name = f"molejo-{record.identity.environment_id}-k3s"
        matches = [item for item in clusters if item["name"] == name]
        if len(matches) > 1:
            raise EnvironmentOperationError("runtime cluster registration is ambiguous")
        token_name = self._agent_secret_parameters(record)[4]
        if matches and matches[0].get("status") == "Active" and self._parameter_exists(token_name):
            return matches[0]["id"]
        if matches:
            cluster_id = matches[0]["id"]
            invitation = self._api_json(
                opener,
                origin,
                "POST",
                f"/api/v1/admin/clusters/{cluster_id}/enrollment-invitations",
                body={},
                csrf=session["csrfToken"],
            )
        else:
            invitation = self._api_json(
                opener,
                origin,
                "POST",
                "/api/v1/admin/clusters",
                body={"name": name},
                csrf=session["csrfToken"],
            )
            cluster_id = invitation["clusterId"]
        token = invitation["enrollmentToken"]
        if len(token) != 64:
            raise EnvironmentOperationError("cluster enrollment token is invalid")
        if self._parameter_exists(token_name):
            self.ssm.put_parameter(
                Name=token_name,
                Description="Molejo lab Agent enrollment token",
                Type="SecureString",
                Value=token,
                Overwrite=True,
            )
        else:
            self.ssm.put_parameter(
                Name=token_name,
                Description="Molejo lab Agent enrollment token",
                Type="SecureString",
                Value=token,
                Tags=[
                    {"Key": "ManagedBy", "Value": "molejo-test-tools"},
                    {"Key": "EnvironmentId", "Value": record.identity.environment_id},
                ],
            )
        return cluster_id

    def _runtime_task_definition(
        self, record: EnvironmentRecord, control: dict[str, Any], tls_names: dict[str, str]
    ) -> str:
        current = self.ecs.describe_task_definition(taskDefinition=control["task_definition_arn"])[
            "taskDefinition"
        ]
        containers = current["containerDefinitions"]
        control_container = next(item for item in containers if item["name"] == "control-plane-api")
        environment = {
            item["name"]: item["value"] for item in control_container.get("environment", [])
        }
        environment.update(
            {
                "MOLEJO_HTTP_ADDR": ":8081",
                "MOLEJO_AGENT_GRPC_ADDR": ":8443",
                "MOLEJO_AGENT_CERTIFICATE_TTL": "168h",
            }
        )
        control_container["environment"] = [
            {"name": name, "value": value} for name, value in sorted(environment.items())
        ]
        secret_variables = {
            "MOLEJO_AGENT_CA_CERT_PEM": tls_names["ca_cert"],
            "MOLEJO_AGENT_CA_KEY_PEM": tls_names["ca_key"],
            "MOLEJO_AGENT_SERVER_CERT_PEM": tls_names["server_cert"],
            "MOLEJO_AGENT_SERVER_KEY_PEM": tls_names["server_key"],
        }
        existing = {
            item["name"]: item["valueFrom"] for item in control_container.get("secrets", [])
        }
        for name, parameter in secret_variables.items():
            existing[name] = (
                f"arn:aws:ssm:{record.identity.region}:{record.identity.account_id}:"
                f"parameter{parameter}"
            )
        control_container["secrets"] = [
            {"name": name, "valueFrom": value} for name, value in sorted(existing.items())
        ]
        response = self.ecs.register_task_definition(
            family=f"molejo-{record.identity.environment_id}-control-plane-runtime",
            taskRoleArn=current["taskRoleArn"],
            executionRoleArn=current["executionRoleArn"],
            networkMode=current["networkMode"],
            containerDefinitions=containers,
            requiresCompatibilities=["FARGATE"],
            cpu=current["cpu"],
            memory=current["memory"],
            runtimePlatform=current["runtimePlatform"],
            tags=[
                {"key": "ManagedBy", "value": "molejo-test-tools"},
                {"key": "EnvironmentId", "value": record.identity.environment_id},
            ],
        )
        return response["taskDefinition"]["taskDefinitionArn"]

    def _install_runtime(
        self,
        record: EnvironmentRecord,
        instance_id: str,
        cluster_id: str,
        private_name: str,
    ) -> None:
        delivery = self._delivery(record)
        bucket = record.resolved_config["backend"]["records_bucket"]
        cli = delivery.artifacts["molejoctl"]
        chart = delivery.artifacts["molejo_cluster_chart"]
        cli_key = self._artifact_key(record, cli)
        chart_key = self._artifact_key(record, chart)
        token_name = self._agent_secret_parameters(record)[4]
        chart_version = f"0.0.0-lab.{delivery.source_revision[:12]}"
        enrollment_url = f"https://{self._control_plane_infra(record)['hostname']}/agent/v1/enroll"
        script = f"""set -Eeuo pipefail
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
aws s3 cp 's3://{bucket}/{cli_key}' /usr/local/bin/molejoctl
echo '{cli.sha256}  /usr/local/bin/molejoctl' | sha256sum -c -
chmod 0755 /usr/local/bin/molejoctl
aws s3 cp 's3://{bucket}/{chart_key}' /tmp/molejo-cluster.tgz
echo '{chart.sha256}  /tmp/molejo-cluster.tgz' | sha256sum -c -
molejoctl platform runtime install --kube-context default --version '{chart_version}' --chart-path /tmp/molejo-cluster.tgz
TOKEN=$(aws ssm get-parameter --name '{token_name}' --with-decryption --query Parameter.Value --output text)
k3s kubectl -n molejo-system create configmap cluster-agent-connection --from-literal=MOLEJO_AGENT_ENROLLMENT_URL='{enrollment_url}' --from-literal=MOLEJO_AGENT_GRPC_ADDRESS='{private_name}:8443' --from-literal=MOLEJO_AGENT_GRPC_SERVER_NAME='{private_name}' --dry-run=client -o yaml | k3s kubectl apply -f -
k3s kubectl -n molejo-system create secret generic molejo-agent-enrollment --from-literal=token="$TOKEN" --dry-run=client -o yaml | k3s kubectl apply -f -
unset TOKEN
k3s kubectl -n molejo-system rollout restart deployment/cluster-agent
k3s kubectl -n molejo-system rollout status deployment/cluster-agent --timeout=300s
k3s kubectl -n molejo-system rollout status deployment/platform-operator --timeout=300s
molejoctl platform runtime install --kube-context default --version '{chart_version}' --chart-path /tmp/molejo-cluster.tgz
for attempt in $(seq 1 60); do test -z "$(k3s kubectl -n molejo-system get secret molejo-agent-enrollment -o jsonpath='{{.data.token}}')" && break; sleep 5; done
test -z "$(k3s kubectl -n molejo-system get secret molejo-agent-enrollment -o jsonpath='{{.data.token}}')"
test -n "$(k3s kubectl -n molejo-system get secret molejo-agent-identity -o jsonpath='{{.data.tls\\.crt}}')"
getent hosts '{private_name}' >/dev/null
if echo | timeout 15 openssl s_client -connect '{private_name}:8443' -servername '{private_name}' -quiet >/dev/null 2>&1; then exit 42; fi
printf 'cluster_id=%s\n' '{cluster_id}'
"""
        command_id = self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script]},
            TimeoutSeconds=1800,
        )["Command"]["CommandId"]
        self._wait_command(command_id, instance_id)

    def _wait_cluster_active(
        self, record: EnvironmentRecord, cluster_id: str, previous_seen: str = ""
    ) -> dict[str, Any]:
        deadline = time.monotonic() + 600
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            opener, origin, _ = self._api_session(record)
            last = self._api_json(opener, origin, "GET", f"/api/v1/admin/clusters/{cluster_id}")
            if (
                last.get("status") == "Active"
                and last.get("lastSeenAt")
                and last.get("lastSeenAt") != previous_seen
            ):
                return last
            time.sleep(5)
        raise EnvironmentOperationError("cluster Agent did not become active")

    def _ensure_workspace_cluster(self, record: EnvironmentRecord, cluster_id: str) -> None:
        workspace_id = self._control_plane_infra(record)["workspace_id"]
        opener, origin, session = self._api_session(record)
        path = f"/api/v1/workspaces/{workspace_id}/clusters"
        items = self._api_json(opener, origin, "GET", path)["items"]
        if cluster_id not in {item["clusterId"] for item in items}:
            self._api_json(
                opener,
                origin,
                "POST",
                path,
                body={"clusterId": cluster_id},
                csrf=session["csrfToken"],
                idempotency_key=f"runtime-{record.identity.environment_id}",
            )
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            items = self._api_json(opener, origin, "GET", path)["items"]
            match = next((item for item in items if item["clusterId"] == cluster_id), None)
            if match and match.get("state") == "Ready":
                return
            time.sleep(5)
        raise EnvironmentOperationError("workspace cluster did not become ready")

    def _verify_runtime(self, record: EnvironmentRecord, proof: dict[str, Any]) -> dict[str, Any]:
        runtime = proof.get("outputs", {}).get("runtime", {})
        if not isinstance(runtime, dict) or not {
            "namespace_id",
            "service_id",
            "service_arn",
            "agent_grpc_hostname",
            "agent_enrollment_target_group_arn",
        }.issubset(runtime):
            raise EnvironmentOperationError("runtime infrastructure output is incomplete")
        tls_names = self._ensure_agent_tls(record, runtime["agent_grpc_hostname"])
        control = self._control_plane_infra(record)
        host = ControlPlaneHostOutput.from_dict(
            self._control_plane_host_contract(record), record.identity
        )
        runtime_definition = self._runtime_task_definition(record, control, tls_names)
        self.ecs.update_service(
            cluster=control["cluster_arn"],
            service=control["service_name"],
            taskDefinition=runtime_definition,
            serviceRegistries=[{"registryArn": runtime["service_arn"]}],
            loadBalancers=[
                {
                    "targetGroupArn": host.target_group_arn,
                    "containerName": "console-web",
                    "containerPort": 8080,
                },
                {
                    "targetGroupArn": runtime["agent_enrollment_target_group_arn"],
                    "containerName": "control-plane-api",
                    "containerPort": 8081,
                },
            ],
            forceNewDeployment=True,
        )
        self.ecs.get_waiter("services_stable").wait(
            cluster=control["cluster_arn"],
            services=[control["service_name"]],
            WaiterConfig={"Delay": 10, "MaxAttempts": 120},
        )
        cluster_id = self._ensure_cluster_invitation(record)
        cluster_output = json.loads(
            self.ssm.get_parameter(
                Name=f"/molejo/labs/{record.identity.environment_id}/outputs/cluster"
            )["Parameter"]["Value"]
        )
        instance_id = cluster_output["data"]["instance_id"]
        self._install_runtime(record, instance_id, cluster_id, runtime["agent_grpc_hostname"])
        observed = self._wait_cluster_active(record, cluster_id)
        self._ensure_workspace_cluster(record, cluster_id)
        first_tasks = self.ecs.list_tasks(
            cluster=control["cluster_arn"], serviceName=control["service_name"]
        )["taskArns"]
        self.ecs.update_service(
            cluster=control["cluster_arn"],
            service=control["service_name"],
            forceNewDeployment=True,
        )
        self.ecs.get_waiter("services_stable").wait(
            cluster=control["cluster_arn"],
            services=[control["service_name"]],
            WaiterConfig={"Delay": 10, "MaxAttempts": 120},
        )
        replacement_tasks = self.ecs.list_tasks(
            cluster=control["cluster_arn"], serviceName=control["service_name"]
        )["taskArns"]
        if replacement_tasks == first_tasks:
            raise EnvironmentOperationError("runtime control plane replacement was not observed")
        reconnected = self._wait_cluster_active(record, cluster_id, observed["lastSeenAt"])
        self._ensure_workspace_cluster(record, cluster_id)
        return {
            "stage": "runtime",
            "cluster_id": cluster_id,
            "agent_status": reconnected["status"],
            "workspace_cluster_ready": True,
            "mtls_private_discovery": True,
            "identity_without_certificate_rejected": True,
            "runtime_install_repeated": True,
            "task_replacement_observed": True,
            "agent_reconnected": True,
        }

    def _resolve_testkit_release(self) -> dict[str, str]:
        try:
            request = urllib.request.Request(
                "https://api.github.com/repos/molejo-platform/testkit/releases/latest",
                headers={"User-Agent": "molejo-lab/1"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                release = json.load(response)
        except (OSError, ValueError) as exc:
            raise EnvironmentOperationError("latest Testkit release resolution failed") from exc
        tag = release.get("tag_name", "")
        body = release.get("body", "")
        match = re.search(r"Immutable multi-platform digest: `?(sha256:[a-f0-9]{64})", body)
        if not re.fullmatch(r"v\d+\.\d+\.\d+", tag) or match is None:
            raise EnvironmentOperationError("latest Testkit release lacks immutable provenance")
        return {
            "release": tag,
            "source": f"ghcr.io/molejo-platform/testkit@{match.group(1)}",
            "source_digest": match.group(1),
            "published_at": release.get("published_at", ""),
        }

    def _publish_testkit(self, record: EnvironmentRecord, repository: str) -> dict[str, str]:
        release = self._resolve_testkit_release()
        repository_name = repository.split("/", 1)[1]
        tag = release["release"].removeprefix("v")
        try:
            image = self.ecr.describe_images(
                repositoryName=repository_name,
                imageIds=[{"imageTag": tag}],
            )["imageDetails"][0]
            return {
                **release,
                "destination": f"{repository}@{image['imageDigest']}",
                "destination_digest": image["imageDigest"],
            }
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ImageNotFoundException":
                raise
        token = self.ecr.get_authorization_token()["authorizationData"][0]
        username, password = base64.b64decode(token["authorizationToken"]).decode().split(":", 1)
        docker_config = Path(tempfile.mkdtemp(prefix="molejo-testkit-docker-"))
        docker_config.chmod(0o700)
        self._link_buildx_plugin(docker_config)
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
            self._run(
                [
                    "docker",
                    "buildx",
                    "imagetools",
                    "create",
                    "--tag",
                    f"{repository}:{tag}",
                    release["source"],
                ],
                env=env,
                timeout=1800,
            )
        finally:
            shutil.rmtree(docker_config, ignore_errors=True)
        for _ in range(60):
            try:
                image = self.ecr.describe_images(
                    repositoryName=repository_name,
                    imageIds=[{"imageTag": release["release"].removeprefix("v")}],
                )["imageDetails"][0]
                break
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ImageNotFoundException":
                    raise
                time.sleep(5)
        else:
            raise EnvironmentOperationError("Testkit image did not become available in ECR")
        return {
            **release,
            "destination": f"{repository}@{image['imageDigest']}",
            "destination_digest": image["imageDigest"],
        }

    def _prepare_http_edge(
        self, record: EnvironmentRecord, instance_id: str, edge: dict[str, Any]
    ) -> None:
        exact = edge["exact_hostname"]
        wildcard = f"*.{record.resolved_config['domain']['base_domain']}"
        script = f"""set -Eeuo pipefail
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
cat >/tmp/traefik-chart.yaml <<'EOF'
apiVersion: helm.cattle.io/v1
kind: HelmChart
metadata:
  name: traefik
  namespace: kube-system
spec:
  chart: https://traefik.github.io/charts/traefik/traefik-41.2.0.tgz
  version: 41.2.0
  targetNamespace: traefik
  createNamespace: true
  valuesContent: |-
    deployment:
      replicas: 1
    providers:
      kubernetesGateway:
        enabled: true
        experimentalChannel: false
      kubernetesIngress:
        enabled: false
      kubernetesCRD:
        enabled: false
    gateway:
      enabled: false
    gatewayClass:
      enabled: true
      name: traefik
    ingressClass:
      enabled: false
    ingressRoute:
      dashboard:
        enabled: false
    api:
      dashboard: false
    service:
      spec:
        type: NodePort
        externalTrafficPolicy: Local
    ports:
      websecure:
        port: 8443
        exposedPort: 443
        nodePort: {edge["node_port"]}
        expose:
          default: true
    resources:
      requests:
        cpu: 25m
        memory: 64Mi
      limits:
        cpu: 250m
        memory: 256Mi
EOF
k3s kubectl apply -f /tmp/traefik-chart.yaml
for attempt in $(seq 1 60); do k3s kubectl get namespace traefik >/dev/null 2>&1 && break; sleep 2; done
k3s kubectl get namespace traefik >/dev/null
for attempt in $(seq 1 150); do k3s kubectl -n traefik get deployment traefik >/dev/null 2>&1 && break; sleep 2; done
k3s kubectl -n traefik get deployment traefik >/dev/null
k3s kubectl -n traefik rollout status deployment/traefik --timeout=300s
k3s kubectl create namespace publication-edge --dry-run=client -o yaml | k3s kubectl apply -f -
trap 'rm -f /tmp/edge.key /tmp/edge.crt' EXIT
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -sha256 -subj '/CN={exact}' -addext 'subjectAltName=DNS:{exact},DNS:{wildcard}' -keyout /tmp/edge.key -out /tmp/edge.crt >/dev/null 2>&1
k3s kubectl -n publication-edge create secret tls edge-tls --cert=/tmp/edge.crt --key=/tmp/edge.key --dry-run=client -o yaml | k3s kubectl apply -f -
rm -f /tmp/edge.key /tmp/edge.crt
trap - EXIT
cat >/tmp/molejo-edge.yaml <<'EOF'
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: external
  namespace: publication-edge
spec:
  gatewayClassName: traefik
  listeners:
    - name: apex
      protocol: HTTPS
      port: 8443
      hostname: "{exact}"
      tls:
        mode: Terminate
        certificateRefs: [{{kind: Secret, name: edge-tls}}]
      allowedRoutes:
        kinds:
          - group: gateway.networking.k8s.io
            kind: HTTPRoute
        namespaces:
          from: Selector
          selector:
            matchLabels:
              platform.molejo.dev/http-publication: enabled
    - name: pool
      protocol: HTTPS
      port: 8443
      hostname: "{wildcard}"
      tls:
        mode: Terminate
        certificateRefs: [{{kind: Secret, name: edge-tls}}]
      allowedRoutes:
        kinds:
          - group: gateway.networking.k8s.io
            kind: HTTPRoute
        namespaces:
          from: Selector
          selector:
            matchLabels:
              platform.molejo.dev/http-publication: enabled
EOF
k3s kubectl apply -f /tmp/molejo-edge.yaml
k3s kubectl -n publication-edge wait gateway/external --for=condition=Programmed --timeout=300s
"""
        command_id = self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script]},
            TimeoutSeconds=900,
        )["Command"]["CommandId"]
        self._wait_command(command_id, instance_id)

    def _wait_edge_healthy(self, target_group_arn: str) -> None:
        for _ in range(80):
            targets = self.elbv2.describe_target_health(TargetGroupArn=target_group_arn)[
                "TargetHealthDescriptions"
            ]
            if targets and all(item["TargetHealth"]["State"] == "healthy" for item in targets):
                return
            time.sleep(5)
        raise EnvironmentOperationError("HTTP edge target did not become healthy")

    def _start_private_probe(self, instance_id: str) -> str:
        script = """set -Eeuo pipefail
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
rm -f /tmp/molejo-private-probe-ok /tmp/molejo-private-probe-until
k3s kubectl get services -A -l app.kubernetes.io/managed-by=molejo-platform-operator -o jsonpath='{range .items[*]}{.metadata.uid}{"\\n"}{end}' > /tmp/molejo-private-probe-baseline
for attempt in $(seq 1 300); do
  k3s kubectl get services -A -l app.kubernetes.io/managed-by=molejo-platform-operator -o jsonpath='{range .items[*]}{.metadata.uid}{" "}{.spec.clusterIP}{" "}{.spec.ports[0].port}{"\\n"}{end}' |
    while read -r SERVICE_UID IP PORT; do
      grep -qxF "$SERVICE_UID" /tmp/molejo-private-probe-baseline && continue
      test -n "$IP" || continue
      if BODY=$(curl -fsS --max-time 10 "http://$IP:$PORT/api/status") && test -n "$BODY"; then
        touch /tmp/molejo-private-probe-ok
        test -f /tmp/molejo-private-probe-until || expr $(date +%s) + 90 > /tmp/molejo-private-probe-until
      fi
    done
  if test -f /tmp/molejo-private-probe-until && test $(date +%s) -ge $(cat /tmp/molejo-private-probe-until); then
    break
  fi
  sleep 2
done
test -f /tmp/molejo-private-probe-ok
rm -f /tmp/molejo-private-probe-baseline /tmp/molejo-private-probe-ok /tmp/molejo-private-probe-until
"""
        return self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script]},
            TimeoutSeconds=900,
        )["Command"]["CommandId"]

    def _run_conformance(
        self,
        record: EnvironmentRecord,
        edge: dict[str, Any],
        image: str,
        cluster_id: str,
        cluster_uid: str,
        profile: str,
    ) -> dict[str, Any]:
        local = ROOT / ".local/aws-fargate-k3s" / record.identity.environment_id
        local.mkdir(parents=True, exist_ok=True, mode=0o700)
        binary = local / "molejo-conformance"
        env = {**os.environ, "GOCACHE": str(ROOT / ".local/go-cache")}
        self._run(
            [
                "go",
                "-C",
                "tools",
                "build",
                "-trimpath",
                "-o",
                str(binary),
                "./cmd/molejo-conformance",
            ],
            env=env,
            timeout=600,
        )
        password_file = local / "owner-password"
        output = local / f"{profile}-{uuid4().hex}"
        control = self._control_plane_infra(record)
        ca_file = ssl.get_default_verify_paths().cafile
        if not ca_file or not Path(ca_file).is_file():
            raise EnvironmentOperationError("system CA bundle is unavailable")
        password_file.unlink(missing_ok=True)
        descriptor = os.open(password_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(
                self.ssm.get_parameter(
                    Name=self._owner_password_parameter(record), WithDecryption=True
                )["Parameter"]["Value"]
            )
        arguments = [
            str(binary),
            "run",
            "--profile",
            profile,
            "--endpoint",
            f"https://{control['hostname']}",
            "--server-name",
            control["hostname"],
            "--host",
            control["hostname"],
            "--origin",
            f"https://{control['hostname']}",
            "--ca-file",
            ca_file,
            "--password-file",
            str(password_file),
            "--image",
            image,
            "--output",
            str(output),
            "--cluster-id",
            cluster_id,
            "--cluster-uid",
            cluster_uid,
            "--kube-context",
            "default",
            "--disposable-target",
            "--timeout",
            "15m",
        ]
        if profile == "http-publication":
            arguments.extend(
                [
                    "--publication-manage-binding",
                    "--publication-gateway-namespace",
                    "publication-edge",
                    "--publication-gateway-name",
                    "external",
                    "--publication-exact-host",
                    edge["exact_hostname"],
                    "--publication-pool-domain",
                    record.resolved_config["domain"]["base_domain"],
                    "--publication-pool-label",
                    f"pool-{record.identity.environment_id}",
                    "--publication-exact-listener",
                    "apex",
                    "--publication-pool-listener",
                    "pool",
                    "--publication-exact-listener-hostname",
                    edge["exact_hostname"],
                    "--publication-pool-listener-hostname",
                    f"*.{record.resolved_config['domain']['base_domain']}",
                    "--publication-probe-address",
                    f"{edge['load_balancer_dns']}:443",
                    "--publication-ca-file",
                    ca_file,
                ]
            )
        try:
            self._run(arguments, timeout=1200)
        finally:
            password_file.unlink(missing_ok=True)
        report_path = output / "report.json"
        report = json.loads(report_path.read_text())
        if report.get("status") != "PASS" or report.get("cleanup", {}).get("status") != "PASS":
            raise EnvironmentOperationError(f"{profile} conformance did not pass with cleanup")
        bucket = record.resolved_config["backend"]["records_bucket"]
        prefix = (
            f"tests/molejo/environments/{record.identity.environment_id}/"
            f"conformance/{profile}/{report['runId']}"
        )
        for filename, content_type in (
            ("report.json", "application/json"),
            ("junit.xml", "application/xml"),
        ):
            self.store.put_bytes(
                bucket, f"{prefix}/{filename}", (output / filename).read_bytes(), content_type
            )
        return {
            "profile": report["profile"]["id"],
            "status": report["status"],
            "cleanup": report["cleanup"]["status"],
            "run_id": report["runId"],
            "evidence_prefix": f"s3://{bucket}/{prefix}/",
        }

    def _verify_stateless_application(
        self, record: EnvironmentRecord, proof: dict[str, Any]
    ) -> dict[str, Any]:
        required_addresses = {
            "data.aws_lb.control_plane",
            "aws_ecr_repository.testkit",
            "aws_iam_role_policy.testkit_pull",
            "aws_vpc_security_group_egress_rule.to_k3s",
            "aws_vpc_security_group_ingress_rule.from_alb",
            "aws_lb_target_group.edge",
            "aws_lb_target_group_attachment.edge",
            "aws_lb_listener_rule.edge",
            "aws_route53_record.exact",
            "aws_route53_record.pool",
        }
        if not required_addresses.issubset(set(proof.get("resource_addresses", []))):
            raise EnvironmentOperationError("stateless edge topology proof is incomplete")
        edge = proof.get("outputs", {}).get("edge", {})
        if not isinstance(edge, dict) or not {
            "load_balancer_arn",
            "load_balancer_dns",
            "listener_rule_arn",
            "target_group_arn",
            "alb_to_k3s_rule_id",
            "k3s_from_alb_rule_id",
            "exact_hostname",
            "pool_hostname",
            "node_port",
            "testkit_repository",
        }.issubset(edge):
            raise EnvironmentOperationError("stateless edge output is incomplete")
        host = ControlPlaneHostOutput.from_dict(
            self._control_plane_host_contract(record), record.identity
        )
        if (
            edge["load_balancer_arn"] != host.alb_arn
            or edge["load_balancer_dns"] != host.alb_dns_name
        ):
            raise EnvironmentOperationError("stateless edge does not reuse the control plane ALB")
        listener_rule = self.elbv2.describe_rules(RuleArns=[edge["listener_rule_arn"]])["Rules"][0]
        forwarded = [
            action.get("TargetGroupArn")
            for action in listener_rule.get("Actions", [])
            if action.get("Type") == "forward"
        ]
        host_values = {
            value
            for condition in listener_rule.get("Conditions", [])
            if condition.get("Field") == "host-header"
            for value in condition.get("Values", [])
        }
        if forwarded != [edge["target_group_arn"]] or host_values != {
            edge["exact_hostname"],
            edge["pool_hostname"],
        }:
            raise EnvironmentOperationError("stateless edge listener rule differs from topology")
        cluster_contract = ClusterOutput.from_dict(
            json.loads(
                self.ssm.get_parameter(
                    Name=f"/molejo/labs/{record.identity.environment_id}/outputs/cluster"
                )["Parameter"]["Value"]
            ),
            record.identity,
        )
        testkit = self._publish_testkit(record, edge["testkit_repository"])
        self._prepare_http_edge(record, cluster_contract.instance_id, edge)
        self._wait_edge_healthy(edge["target_group_arn"])
        opener, origin, _ = self._api_session(record)
        clusters = self._api_json(opener, origin, "GET", "/api/v1/admin/clusters")["items"]
        matches = [
            item
            for item in clusters
            if item["name"] == f"molejo-{record.identity.environment_id}-k3s"
        ]
        if len(matches) != 1:
            raise EnvironmentOperationError("runtime cluster registration is missing")
        cluster_id = matches[0]["id"]
        private_command = self._start_private_probe(cluster_contract.instance_id)
        alpha = self._run_conformance(
            record,
            edge,
            testkit["destination"],
            cluster_id,
            cluster_contract.cluster_uid,
            "alpha-core",
        )
        self._wait_command(private_command, cluster_contract.instance_id)
        publication = self._run_conformance(
            record,
            edge,
            testkit["destination"],
            cluster_id,
            cluster_contract.cluster_uid,
            "http-publication",
        )
        return {
            "stage": "stateless_application",
            "testkit_release": testkit["release"],
            "testkit_source_digest": testkit["source_digest"],
            "testkit_destination_digest": testkit["destination_digest"],
            "private_workload_probe": "passed",
            "public_tls_probe": "passed",
            "alpha_core": alpha,
            "http_publication": publication,
            "withdrawal_and_fixture_cleanup": True,
            "edge_lifecycle": {
                "load_balancer": "control_plane_host",
                "routing": "stateless_application",
            },
        }

    def _verify_stateful_application(
        self, record: EnvironmentRecord, proof: dict[str, Any]
    ) -> dict[str, Any]:
        required = {
            "aws_dynamodb_table.secrets",
            "aws_iam_role_policy.secret_store",
            "aws_iam_role_policy.fingerprint_key",
            "aws_vpc_security_group_ingress_rule.postgres",
            "aws_route53_record.postgres",
        }
        if not required.issubset(set(proof.get("resource_addresses", []))):
            raise EnvironmentOperationError("stateful topology proof is incomplete")
        stateful = proof.get("outputs", {}).get("stateful", {})
        if not isinstance(stateful, dict) or not {
            "hostname",
            "node_port",
            "authorized_cidr",
            "ingress_rule_id",
            "secret_table_name",
            "fingerprint_parameter_name",
        }.issubset(stateful):
            raise EnvironmentOperationError("stateful output is incomplete")
        self._ensure_parameter_fingerprint(record)
        self._enable_stateful_control_plane(record, stateful)
        cluster = self._cluster_contract(record)
        self._prepare_tcp_edge(record, cluster.instance_id, stateful["node_port"])
        image = self._publish_stateful_fixture(record)
        result = self._run_stateful_conformance(record, cluster, stateful, image)
        return {
            "stage": "stateful_application",
            "topology": "ec2-traefik-tcproute",
            "hostname": stateful["hostname"],
            "external_port": stateful["node_port"],
            "authorized_cidr": stateful["authorized_cidr"],
            "image_digest": image.rsplit("@", 1)[1],
            **result,
        }

    @staticmethod
    def _parameter_fingerprint_name(record: EnvironmentRecord) -> str:
        return f"/molejo/labs/{record.identity.environment_id}/secrets/parameter-fingerprint-key"

    def _ensure_parameter_fingerprint(self, record: EnvironmentRecord) -> None:
        name = self._parameter_fingerprint_name(record)
        if self._parameter_exists(name):
            return
        self.ssm.put_parameter(
            Name=name,
            Description="Molejo lab application parameter fingerprint key",
            Type="SecureString",
            Value=secrets.token_hex(32),
            Tags=[
                {"Key": "ManagedBy", "Value": "molejo-test-tools"},
                {"Key": "EnvironmentId", "Value": record.identity.environment_id},
            ],
        )

    def _cluster_contract(self, record: EnvironmentRecord) -> ClusterOutput:
        return ClusterOutput.from_dict(
            json.loads(
                self.ssm.get_parameter(
                    Name=f"/molejo/labs/{record.identity.environment_id}/outputs/cluster"
                )["Parameter"]["Value"]
            ),
            record.identity,
        )

    def _enable_stateful_control_plane(
        self, record: EnvironmentRecord, stateful: dict[str, Any]
    ) -> None:
        control = self._control_plane_infra(record)
        service = self.ecs.describe_services(
            cluster=control["cluster_arn"], services=[control["service_name"]]
        )["services"][0]
        task_definition = service["taskDefinition"]
        for deployment in service.get("deployments", []):
            if deployment.get("rolloutState") == "COMPLETED":
                task_definition = deployment["taskDefinition"]
                if deployment.get("status") == "PRIMARY":
                    break
        current = self.ecs.describe_task_definition(taskDefinition=task_definition)[
            "taskDefinition"
        ]
        containers = current["containerDefinitions"]
        container = next(item for item in containers if item["name"] == "control-plane-api")
        environment = {item["name"]: item["value"] for item in container.get("environment", [])}
        environment.update(
            {
                "MOLEJO_PARAMETER_DYNAMODB_TABLE": stateful["secret_table_name"],
                "MOLEJO_PUBLIC_DOMAIN": record.resolved_config["domain"]["base_domain"],
                "MOLEJO_PUBLIC_STATEFUL_DOMAIN": record.resolved_config["domain"]["base_domain"],
                "MOLEJO_PUBLIC_TCP_ENABLED": "true",
                "MOLEJO_PUBLIC_TCP_ADDRESS": stateful["hostname"],
                "MOLEJO_PUBLIC_TCP_MIN_PORT": str(stateful["node_port"]),
                "MOLEJO_PUBLIC_TCP_MAX_PORT": str(stateful["node_port"]),
            }
        )
        container["environment"] = [
            {"name": name, "value": value} for name, value in sorted(environment.items())
        ]
        secret_values = {item["name"]: item["valueFrom"] for item in container.get("secrets", [])}
        secret_values["MOLEJO_PARAMETER_FINGERPRINT_KEY"] = (
            f"arn:aws:ssm:{record.identity.region}:{record.identity.account_id}:"
            f"parameter{stateful['fingerprint_parameter_name']}"
        )
        container["secrets"] = [
            {"name": name, "valueFrom": value} for name, value in sorted(secret_values.items())
        ]
        response = self.ecs.register_task_definition(
            family=f"molejo-{record.identity.environment_id}-control-plane-stateful",
            taskRoleArn=current["taskRoleArn"],
            executionRoleArn=current["executionRoleArn"],
            networkMode=current["networkMode"],
            containerDefinitions=containers,
            requiresCompatibilities=["FARGATE"],
            cpu=current["cpu"],
            memory=current["memory"],
            runtimePlatform=current["runtimePlatform"],
            tags=[
                {"key": "ManagedBy", "value": "molejo-test-tools"},
                {"key": "EnvironmentId", "value": record.identity.environment_id},
            ],
        )
        self.ecs.update_service(
            cluster=control["cluster_arn"],
            service=control["service_name"],
            taskDefinition=response["taskDefinition"]["taskDefinitionArn"],
            forceNewDeployment=True,
        )
        self.ecs.get_waiter("services_stable").wait(
            cluster=control["cluster_arn"],
            services=[control["service_name"]],
            WaiterConfig={"Delay": 10, "MaxAttempts": 120},
        )

    def _prepare_tcp_edge(
        self, record: EnvironmentRecord, instance_id: str, node_port: int
    ) -> None:
        script = f"""set -Eeuo pipefail
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
python3 - <<'PY'
from pathlib import Path
p = Path('/var/lib/rancher/k3s/server/manifests/traefik.yaml')
if p.exists(): p.unlink()
PY
cat >/tmp/traefik-chart.yaml <<'EOF'
apiVersion: helm.cattle.io/v1
kind: HelmChart
metadata: {{name: traefik, namespace: kube-system}}
spec:
  chart: https://traefik.github.io/charts/traefik/traefik-41.2.0.tgz
  version: 41.2.0
  targetNamespace: traefik
  createNamespace: true
  valuesContent: |-
    deployment: {{replicas: 1}}
    providers:
      kubernetesGateway: {{enabled: true, experimentalChannel: true}}
      kubernetesIngress: {{enabled: false}}
      kubernetesCRD: {{enabled: false}}
    gateway: {{enabled: false}}
    gatewayClass: {{enabled: true, name: traefik}}
    ingressClass: {{enabled: false}}
    ingressRoute: {{dashboard: {{enabled: false}}}}
    api: {{dashboard: false}}
    service:
      spec: {{type: NodePort, externalTrafficPolicy: Local}}
    ports:
      websecure:
        port: 8443
        exposedPort: 443
        nodePort: 32443
        expose: {{default: true}}
      postgres:
        port: {node_port}
        exposedPort: {node_port}
        nodePort: {node_port}
        expose: {{default: true}}
    resources:
      requests: {{cpu: 25m, memory: 64Mi}}
      limits: {{cpu: 250m, memory: 256Mi}}
EOF
k3s kubectl apply -f /tmp/traefik-chart.yaml
k3s kubectl -n traefik rollout status deployment/traefik --timeout=300s
cat >/tmp/molejo-tcp-gateway.yaml <<'EOF'
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata: {{name: molejo, namespace: molejo-system}}
spec:
  gatewayClassName: traefik
  listeners:
    - name: tcp-{node_port}
      protocol: TCP
      port: {node_port}
      allowedRoutes:
        kinds:
          - group: gateway.networking.k8s.io
            kind: TCPRoute
        namespaces:
          from: Selector
          selector:
            matchLabels:
              platform.molejo.dev/http-publication: enabled
EOF
k3s kubectl apply -f /tmp/molejo-tcp-gateway.yaml
k3s kubectl -n molejo-system wait gateway/molejo --for=condition=Programmed --timeout=300s
"""
        command = self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script]},
            TimeoutSeconds=900,
        )["Command"]["CommandId"]
        self._wait_command(command, instance_id)

    def _publish_stateful_fixture(self, record: EnvironmentRecord) -> str:
        proof = self.store.get_json(
            record.resolved_config["backend"]["records_bucket"],
            f"tests/molejo/environments/{record.identity.environment_id}/checks/stateless_application.json",
        )
        if not proof:
            raise EnvironmentOperationError("stateless application evidence is missing")
        if proof.get("http_publication", {}).get("status") != "PASS":
            raise EnvironmentOperationError("stateless application evidence is not accepted")
        repository_name = f"molejo-lab/{record.identity.environment_id}/testkit"
        repository_uri = self.ecr.describe_repositories(repositoryNames=[repository_name])[
            "repositories"
        ][0]["repositoryUri"]
        tag = "postgres-" + record.resolved_config["artifacts"]["source_revision"][:12]
        try:
            detail = self.ecr.describe_images(
                repositoryName=repository_name, imageIds=[{"imageTag": tag}]
            )["imageDetails"][0]
            return f"{repository_uri}@{detail['imageDigest']}"
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ImageNotFoundException":
                raise
        token = self.ecr.get_authorization_token()["authorizationData"][0]
        username, password = base64.b64decode(token["authorizationToken"]).decode().split(":", 1)
        docker_config = Path(tempfile.mkdtemp(prefix="molejo-postgres-docker-"))
        docker_config.chmod(0o700)
        self._link_buildx_plugin(docker_config)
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
            self._run(
                [
                    "docker",
                    "buildx",
                    "build",
                    "--platform",
                    "linux/arm64",
                    "--push",
                    "--tag",
                    f"{repository_uri}:{tag}",
                    str(ROOT / "test/fixtures/conformance-postgres"),
                ],
                env=env,
                timeout=1800,
            )
        finally:
            shutil.rmtree(docker_config, ignore_errors=True)
        detail = self.ecr.describe_images(
            repositoryName=repository_name, imageIds=[{"imageTag": tag}]
        )["imageDetails"][0]
        return f"{repository_uri}@{detail['imageDigest']}"

    def _run_stateful_conformance(
        self,
        record: EnvironmentRecord,
        cluster: ClusterOutput,
        stateful: dict[str, Any],
        image: str,
    ) -> dict[str, Any]:
        local = ROOT / ".local/aws-fargate-k3s" / record.identity.environment_id
        local.mkdir(parents=True, exist_ok=True, mode=0o700)
        binary = local / "molejo-conformance"
        self._run(
            [
                "go",
                "-C",
                "tools",
                "build",
                "-trimpath",
                "-o",
                str(binary),
                "./cmd/molejo-conformance",
            ],
            env={**os.environ, "GOCACHE": str(ROOT / ".local/go-cache")},
            timeout=600,
        )
        opener, origin, _ = self._api_session(record)
        clusters = self._api_json(opener, origin, "GET", "/api/v1/admin/clusters")["items"]
        matches = [
            item
            for item in clusters
            if item["name"] == f"molejo-{record.identity.environment_id}-k3s"
        ]
        if len(matches) != 1:
            raise EnvironmentOperationError("runtime cluster registration is missing")
        control = self._control_plane_infra(record)
        api_ca = ssl.get_default_verify_paths().cafile
        if not api_ca or not Path(api_ca).is_file():
            raise EnvironmentOperationError("system CA bundle is unavailable")

        with tempfile.TemporaryDirectory(prefix="molejo-stateful-") as directory:
            scratch = Path(directory)
            scratch.chmod(0o700)
            self._generate_postgres_identity(scratch, stateful["hostname"])
            (scratch / "postgres-password").write_text(secrets.token_urlsafe(32))
            (scratch / "postgres-password").chmod(0o600)
            owner_password = scratch / "owner-password"
            owner_password.write_text(
                self.ssm.get_parameter(
                    Name=self._owner_password_parameter(record), WithDecryption=True
                )["Parameter"]["Value"]
            )
            owner_password.chmod(0o600)
            output = scratch / "run"
            arguments = [
                str(binary),
                "run",
                "--profile",
                "stateful-application",
                "--endpoint",
                f"https://{control['hostname']}",
                "--server-name",
                control["hostname"],
                "--host",
                control["hostname"],
                "--origin",
                f"https://{control['hostname']}",
                "--ca-file",
                api_ca,
                "--password-file",
                str(owner_password),
                "--image",
                image,
                "--output",
                str(output),
                "--cluster-id",
                matches[0]["id"],
                "--cluster-uid",
                cluster.cluster_uid,
                "--kube-context",
                "default",
                "--disposable-target",
                "--timeout",
                "20m",
                "--stateful-host",
                stateful["hostname"],
                "--stateful-port",
                str(stateful["node_port"]),
                "--stateful-ca-file",
                str(scratch / "ca.crt"),
                "--stateful-certificate-file",
                str(scratch / "server.crt"),
                "--stateful-private-key-file",
                str(scratch / "server.key"),
                "--stateful-password-file",
                str(scratch / "postgres-password"),
                "--stateful-external-hook-dir",
                str(output),
            ]
            process = subprocess.Popen(
                arguments,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            request_path = output / "external-action.json"
            result_path = output / "external-action-result.json"
            request: dict[str, Any] | None = None
            deadline = time.monotonic() + 1200
            while process.poll() is None and time.monotonic() < deadline:
                if request is None and request_path.is_file():
                    request = json.loads(request_path.read_text())
                    result = {
                        "runId": request.get("runId", ""),
                        "podRecreated": False,
                        "unauthorizedSourceBlocked": False,
                    }
                    try:
                        result["podRecreated"] = self._restart_stateful_pod(
                            cluster.instance_id, request["namespace"], request["runtimeName"]
                        )
                        self._prove_unauthorized_source(
                            stateful,
                            scratch / "ca.crt",
                            (scratch / "postgres-password").read_text(),
                        )
                        result["unauthorizedSourceBlocked"] = True
                    except Exception as exc:  # noqa: BLE001 - report failure so the runner can clean up
                        result["error"] = type(exc).__name__
                    temporary = result_path.with_suffix(".tmp")
                    temporary.write_text(json.dumps(result))
                    temporary.chmod(0o600)
                    temporary.replace(result_path)
                time.sleep(1)
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=30)
                raise EnvironmentOperationError("stateful conformance timed out")
            output_text = process.stdout.read() if process.stdout else ""
            if process.returncode != 0:
                raise EnvironmentOperationError(
                    "stateful conformance failed: " + output_text.strip().splitlines()[-1]
                )
            if request is None:
                raise EnvironmentOperationError(
                    "stateful conformance did not request external checks"
                )
            self._verify_stateful_kubernetes_cleanup(
                cluster.instance_id, request["namespace"], request["runtimeName"]
            )
            report = json.loads((output / "report.json").read_text())
            if report.get("status") != "PASS" or report.get("cleanup", {}).get("status") != "PASS":
                raise EnvironmentOperationError("stateful conformance did not pass with cleanup")
            bucket = record.resolved_config["backend"]["records_bucket"]
            prefix = (
                f"tests/molejo/environments/{record.identity.environment_id}/"
                f"conformance/stateful-application/{report['runId']}"
            )
            for filename, content_type in (
                ("report.json", "application/json"),
                ("junit.xml", "application/xml"),
            ):
                self.store.put_bytes(
                    bucket, f"{prefix}/{filename}", (output / filename).read_bytes(), content_type
                )
        return {
            "profile": report["profile"]["id"],
            "status": report["status"],
            "cleanup": report["cleanup"]["status"],
            "run_id": report["runId"],
            "evidence_prefix": f"s3://{bucket}/{prefix}/",
            "secret_delivery": "materialized-kubernetes-secret",
            "tls": "postgres-pass-through-verify-full",
            "sql_write_read": "passed",
            "pod_recreated": True,
            "invalid_credential_rejected": True,
            "unauthorized_source_rejected": True,
            "volume_retained_then_deleted": True,
            "fixture_cleanup": True,
        }

    def _generate_postgres_identity(self, scratch: Path, hostname: str) -> None:
        extensions = scratch / "extensions.cnf"
        extensions.write_text(
            "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
            f"subjectAltName=DNS:{hostname}\n"
        )
        self._run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "2",
                "-sha256",
                "-subj",
                "/CN=Molejo stateful lab CA",
                "-keyout",
                str(scratch / "ca.key"),
                "-out",
                str(scratch / "ca.crt"),
            ],
            timeout=60,
        )
        self._run(
            [
                "openssl",
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-sha256",
                "-subj",
                f"/CN={hostname}",
                "-keyout",
                str(scratch / "server.key"),
                "-out",
                str(scratch / "server.csr"),
            ],
            timeout=60,
        )
        self._run(
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                str(scratch / "server.csr"),
                "-CA",
                str(scratch / "ca.crt"),
                "-CAkey",
                str(scratch / "ca.key"),
                "-CAcreateserial",
                "-days",
                "2",
                "-sha256",
                "-extfile",
                str(extensions),
                "-out",
                str(scratch / "server.crt"),
            ],
            timeout=60,
        )

    def _psql(
        self,
        ca: Path,
        hostname: str,
        port: int,
        password: str,
        statement: str,
        *,
        tuples: bool = False,
    ) -> str:
        arguments = ["psql", "-X", "-v", "ON_ERROR_STOP=1"]
        if tuples:
            arguments.extend(["-A", "-t"])
        arguments.extend(
            [
                f"host={hostname} port={port} dbname=molejo user=molejo sslmode=verify-full sslrootcert={ca}",
                "-c",
                statement,
            ]
        )
        result = subprocess.run(
            arguments,
            env={**os.environ, "PGPASSWORD": password},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise EnvironmentOperationError("external PostgreSQL command failed")
        return result.stdout

    def _expect_postgres_rejected(self, ca: Path, hostname: str, port: int, password: str) -> None:
        result = subprocess.run(
            [
                "psql",
                "-X",
                f"host={hostname} port={port} dbname=molejo user=molejo sslmode=verify-full sslrootcert={ca}",
                "-c",
                "SELECT 1",
            ],
            env={**os.environ, "PGPASSWORD": password},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode == 0:
            raise EnvironmentOperationError("invalid PostgreSQL credential was accepted")

    def _prove_unauthorized_source(self, stateful: dict[str, Any], ca: Path, password: str) -> None:
        rule = self.ec2.describe_security_group_rules(
            SecurityGroupRuleIds=[stateful["ingress_rule_id"]]
        )["SecurityGroupRules"][0]
        group_id = rule["GroupId"]
        replacement = {
            "SecurityGroupRuleId": stateful["ingress_rule_id"],
            "SecurityGroupRule": {
                "IpProtocol": "tcp",
                "FromPort": stateful["node_port"],
                "ToPort": stateful["node_port"],
                "CidrIpv4": "203.0.113.1/32",
                "Description": "Temporarily deny the authorized stateful test source",
            },
        }
        self.ec2.modify_security_group_rules(GroupId=group_id, SecurityGroupRules=[replacement])
        try:
            try:
                self._psql(ca, stateful["hostname"], stateful["node_port"], password, "SELECT 1")
            except (EnvironmentOperationError, subprocess.TimeoutExpired):
                pass
            else:
                raise EnvironmentOperationError("unauthorized PostgreSQL source was accepted")
        finally:
            replacement["SecurityGroupRule"]["CidrIpv4"] = stateful["authorized_cidr"]
            replacement["SecurityGroupRule"]["Description"] = (
                "Authorized PostgreSQL acceptance through Traefik"
            )
            self.ec2.modify_security_group_rules(GroupId=group_id, SecurityGroupRules=[replacement])

    def _restart_stateful_pod(self, instance_id: str, namespace: str, runtime_name: str) -> bool:
        script = f"""set -Eeuo pipefail
old=$(k3s kubectl -n '{namespace}' get pod '{runtime_name}-0' -o jsonpath='{{.metadata.uid}}')
k3s kubectl -n '{namespace}' delete pod '{runtime_name}-0' --wait=true
k3s kubectl -n '{namespace}' rollout status statefulset/'{runtime_name}' --timeout=300s
new=$(k3s kubectl -n '{namespace}' get pod '{runtime_name}-0' -o jsonpath='{{.metadata.uid}}')
test "$old" != "$new"
"""
        command = self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script]},
            TimeoutSeconds=600,
        )["Command"]["CommandId"]
        self._wait_command(command, instance_id)
        return True

    def _verify_stateful_kubernetes_cleanup(
        self, instance_id: str, namespace: str, runtime_name: str
    ) -> None:
        script = f"""set -Eeuo pipefail
for kind in appdeployment statefulset service tcproute; do
  test -z "$(k3s kubectl -n '{namespace}' get "$kind" '{runtime_name}' --ignore-not-found -o name)"
done
test -z "$(k3s kubectl -n '{namespace}' get pvc -l platform.molejo.dev/app-volume --ignore-not-found -o name)"
"""
        command = self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script]},
            TimeoutSeconds=300,
        )["Command"]["CommandId"]
        self._wait_command(command, instance_id)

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
                try:
                    state = self.ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][
                        0
                    ]["Instances"][0]["State"]["Name"]
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "InvalidInstanceID.NotFound":
                        raise
                    state = "terminated"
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
        cleanup_error: BaseException | None = None
        try:
            self.ec2.terminate_instances(InstanceIds=[instance_id])
            self.ec2.get_waiter("instance_terminated").wait(
                InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 60}
            )
            status = "terminated"
        except BaseException:  # noqa: BLE001 - preserve an active interruption or failure
            cleanup_error = sys.exception()
            status = "cleanup_pending"
        try:
            self._write_probe_status(record, instance_id, status)
        except BaseException:
            if primary_error is None and cleanup_error is None:
                raise
        if primary_error is None and cleanup_error is not None:
            raise cleanup_error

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

    def _wait_command(self, command_id: str, instance_id: str) -> dict[str, Any]:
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
                    raise EnvironmentOperationError(
                        f"remote command {command_id} failed on {instance_id} "
                        f"({invocation['Status']}, response code "
                        f"{invocation.get('ResponseCode', 'unknown')})"
                    )
                return invocation
            time.sleep(5)
        raise EnvironmentOperationError(f"remote command {command_id} timed out on {instance_id}")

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
