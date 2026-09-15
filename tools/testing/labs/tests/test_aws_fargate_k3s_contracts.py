import json
from pathlib import Path

import pytest
from tools.testing.labs.aws_fargate_k3s import (
    ClusterOutput,
    CompositionConfig,
    ContractError,
    ControlPlaneHostOutput,
    ControlPlaneOutput,
    DatabaseOutput,
    DeliveryRecord,
    EnvironmentIdentity,
    EnvironmentLocator,
    RegistryOutput,
    decode_json,
    resolve,
)
from tools.testing.labs.aws_fargate_k3s.model import STAGES

EXAMPLE = Path(__file__).parents[1] / "aws_fargate_k3s" / "config.example.json"
IDENTITY = EnvironmentIdentity("k7m2q", "111122223333", "us-east-1")


def example_dict():
    return json.loads(EXAMPLE.read_text())


def assert_issue(exc_info, path, code):
    assert (path, code) in {(issue.path, issue.code) for issue in exc_info.value.issues}


def envelope(component, data):
    return {
        "schema_version": 1,
        "composition": "aws-fargate-k3s",
        "component": component,
        "environment_id": IDENTITY.environment_id,
        "account_id": IDENTITY.account_id,
        "region": IDENTITY.region,
        "data": data,
    }


def artifact_ref():
    return {"uri": "s3://example.invalid/ca.pem", "sha256": "a" * 64}


def test_example_round_trips_and_resolves_every_stage():
    config = CompositionConfig.from_json(EXAMPLE.read_text())

    assert CompositionConfig.from_dict(config.to_dict()) == config
    previous_stages = ()
    previous_resources = set()
    for stage in STAGES:
        resolved = resolve(config, stage, IDENTITY)
        resources = {entry.logical_resource for entry in resolved.lifecycle}
        assert resolved.stages[: len(previous_stages)] == previous_stages
        assert previous_resources <= resources
        previous_stages = resolved.stages
        previous_resources = resources


def test_json_decoder_rejects_invalid_and_duplicate_fields():
    with pytest.raises(ContractError) as exc_info:
        decode_json("{")
    assert_issue(exc_info, "$", "invalid_json")

    with pytest.raises(ContractError) as exc_info:
        decode_json('{"schema_version": 1, "schema_version": 1}')
    assert_issue(exc_info, "$.schema_version", "duplicate_field")


@pytest.mark.parametrize(
    ("mutate", "path", "code"),
    [
        (
            lambda value: value.update(schema_version=2),
            "$.schema_version",
            "unsupported_schema_version",
        ),
        (lambda value: value.pop("environment"), "$.environment", "missing_field"),
        (lambda value: value.update(extra="x"), "$.extra", "unknown_field"),
        (
            lambda value: value.update(evidence_retention_days=True),
            "$.evidence_retention_days",
            "invalid_type",
        ),
        (
            lambda value: value.update(evidence_retention_days=31),
            "$.evidence_retention_days",
            "invalid_value",
        ),
        (
            lambda value: value["registry"].update(type="docker_hub"),
            "$.registry.type",
            "unsupported_option",
        ),
        (
            lambda value: value["network"].update(
                public_subnets=value["network"]["public_subnets"][:1]
            ),
            "$.network.public_subnets",
            "unsupported_combination",
        ),
        (
            lambda value: value["database"].update(password="cleartext"),
            "$.database.password",
            "secret_material_forbidden",
        ),
    ],
)
def test_config_error_codes_are_stable(mutate, path, code):
    value = example_dict()
    mutate(value)

    with pytest.raises(ContractError) as exc_info:
        CompositionConfig.from_dict(value)

    assert_issue(exc_info, path, code)
    assert "cleartext" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("mutate", "path", "code"),
    [
        (
            lambda value: value["backend"].update(records_bucket="bucket;command"),
            "$.backend.records_bucket",
            "invalid_value",
        ),
        (
            lambda value: value["backend"].update(lock_table="table command"),
            "$.backend.lock_table",
            "invalid_value",
        ),
        (
            lambda value: value["artifacts"].update(image_platform="linux/amd64"),
            "$.artifacts.image_platform",
            "unsupported_option",
        ),
        (
            lambda value: value["control_plane_host"].update(cpu=256),
            "$.control_plane_host.cpu",
            "invalid_value",
        ),
        (
            lambda value: value["control_plane_host"].update(architecture="amd64"),
            "$.control_plane_host.architecture",
            "unsupported_option",
        ),
        (
            lambda value: value["control_plane_host"].update(memory_mib=2048),
            "$.control_plane_host.memory_mib",
            "invalid_value",
        ),
        (
            lambda value: value["cluster"].update(instance_type="m7g.large"),
            "$.cluster.instance_type",
            "unsupported_option",
        ),
        (
            lambda value: value["cluster"].update(architecture="amd64"),
            "$.cluster.architecture",
            "unsupported_option",
        ),
        (
            lambda value: value["cluster"].update(root_disk_gib=32),
            "$.cluster.root_disk_gib",
            "invalid_value",
        ),
    ],
)
def test_config_rejects_unvalidated_topology_choices(mutate, path, code):
    value = example_dict()
    mutate(value)

    with pytest.raises(ContractError) as exc_info:
        CompositionConfig.from_dict(value)

    assert_issue(exc_info, path, code)


def test_present_future_section_is_validated_before_it_is_required():
    value = example_dict()
    value["cluster"]["unexpected"] = "x"

    with pytest.raises(ContractError) as exc_info:
        CompositionConfig.from_dict(value)

    assert_issue(exc_info, "$.cluster.unexpected", "unknown_field")


@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("registry", "$.registry"),
        ("evidence_retention_days", "$.evidence_retention_days"),
    ],
)
def test_null_is_not_treated_as_an_absent_optional_value(field, path):
    value = example_dict()
    value[field] = None

    with pytest.raises(ContractError) as exc_info:
        CompositionConfig.from_dict(value)

    assert_issue(exc_info, path, "invalid_type")


@pytest.mark.parametrize(
    "certificate_arn",
    [
        "arn:aws:acm:sa-east-1:111122223333:certificate/00000000-0000-4000-8000-000000000000",
        "arn:aws:acm:us-east-1:999900001111:certificate/00000000-0000-4000-8000-000000000000",
    ],
)
def test_certificate_must_match_the_declared_account_and_region(certificate_arn):
    value = example_dict()
    value["domain"]["certificate_arn"] = certificate_arn

    with pytest.raises(ContractError) as exc_info:
        CompositionConfig.from_dict(value)

    assert_issue(exc_info, "$.domain.certificate_arn", "reference_mismatch")


def test_resolve_reports_missing_stage_dependency_and_rejects_future_stage():
    value = example_dict()
    value.pop("database")
    config = CompositionConfig.from_dict(value)

    assert resolve(config, "registry", IDENTITY).through == "registry"
    with pytest.raises(ContractError) as exc_info:
        resolve(config, "database", IDENTITY)
    assert_issue(exc_info, "$.database", "dependency_missing")

    with pytest.raises(ContractError) as exc_info:
        resolve(config, "cluster_connection", IDENTITY)
    assert_issue(exc_info, "$.through", "unsupported_option")


def test_resolve_rejects_account_and_region_mismatches():
    config = CompositionConfig.from_dict(example_dict())
    wrong = EnvironmentIdentity("k7m2q", "999900001111", "sa-east-1")

    with pytest.raises(ContractError) as exc_info:
        resolve(config, "environment", wrong)

    assert_issue(exc_info, "$.identity.account_id", "reference_mismatch")
    assert_issue(exc_info, "$.identity.region", "reference_mismatch")


def test_locator_has_a_fixed_record_key_and_rejects_arbitrary_keys():
    value = {
        "schema_version": 2,
        "composition": "aws-fargate-k3s",
        "environment_id": "k7m2q",
        "expected_account_id": "111122223333",
        "records_bucket": "example-records",
        "records_region": "us-east-1",
        "lock_table": "example-locks",
    }
    locator = EnvironmentLocator.from_dict(value)

    assert locator.record_key == "tests/molejo/environments/k7m2q/environment.json"
    assert EnvironmentLocator.from_dict(locator.to_dict()) == locator

    value["record_key"] = "another/key.json"
    with pytest.raises(ContractError) as exc_info:
        EnvironmentLocator.from_dict(value)
    assert_issue(exc_info, "$.record_key", "unknown_field")


def test_locator_v2_requires_the_lock_table():
    value = {
        "schema_version": 2,
        "composition": "aws-fargate-k3s",
        "environment_id": "k7m2q",
        "expected_account_id": "111122223333",
        "records_bucket": "example-records",
        "records_region": "us-east-1",
    }
    with pytest.raises(ContractError) as exc_info:
        EnvironmentLocator.from_dict(value)
    assert_issue(exc_info, "$.lock_table", "missing_field")


def test_registry_output_has_exact_roles_and_round_trips():
    repositories = {
        role: {
            "name": f"molejo-k7m2q-{role}",
            "uri": f"111122223333.dkr.ecr.us-east-1.amazonaws.com/molejo-k7m2q-{role}",
            "arn": f"arn:aws:ecr:us-east-1:111122223333:repository/molejo-k7m2q-{role}",
        }
        for role in ("platform_operator", "cluster_agent", "control_plane_api", "console_web")
    }
    output = RegistryOutput.from_dict(
        envelope("registry", {"repositories": repositories}), IDENTITY
    )

    assert RegistryOutput.from_dict(output.to_dict(), IDENTITY) == output

    invalid = output.to_dict()
    invalid["data"]["repositories"].pop("console_web")
    with pytest.raises(ContractError) as exc_info:
        RegistryOutput.from_dict(invalid, IDENTITY)
    assert_issue(exc_info, "$.data.repositories.console_web", "missing_field")


def test_database_output_uses_versioned_environment_secret_reference():
    data = {
        "database_url_ref": {
            "type": "ssm_secure_string",
            "name": "/molejo/labs/k7m2q/secrets/database-url",
            "version": 3,
        },
        "ca_bundle_ref": artifact_ref(),
    }
    output = DatabaseOutput.from_dict(envelope("database", data), IDENTITY)

    assert DatabaseOutput.from_dict(output.to_dict(), IDENTITY) == output
    assert "postgresql://" not in json.dumps(output.to_dict())

    invalid = output.to_dict()
    invalid["data"]["database_url_ref"]["name"] = "/molejo/labs/other/secrets/database-url"
    with pytest.raises(ContractError) as exc_info:
        DatabaseOutput.from_dict(invalid, IDENTITY)
    assert_issue(exc_info, "$.data.database_url_ref.name", "reference_mismatch")


def test_delivery_record_requires_immutable_images_and_hashed_artifacts():
    digest = "sha256:" + "b" * 64
    images = {
        role: {
            "repository": f"molejo-lab/k7m2q/{role}",
            "reference": f"example.invalid/molejo-lab/k7m2q/{role}@{digest}",
            "digest": digest,
        }
        for role in DeliveryRecord.IMAGE_ROLES
    }
    artifacts = {role: artifact_ref() for role in DeliveryRecord.ARTIFACT_ROLES}
    record = DeliveryRecord.from_dict(
        {
            "schema_version": 1,
            "record_type": "delivery",
            "composition": "aws-fargate-k3s",
            "identity": IDENTITY.to_dict(),
            "source_revision": "a" * 40,
            "image_platform": "linux/arm64",
            "images": images,
            "artifacts": artifacts,
        },
        IDENTITY,
    )

    assert DeliveryRecord.from_dict(record.to_dict(), IDENTITY) == record

    invalid = record.to_dict()
    invalid["images"]["console_web"]["reference"] = "example.invalid/console:latest"
    with pytest.raises(ContractError) as exc_info:
        DeliveryRecord.from_dict(invalid, IDENTITY)
    assert_issue(exc_info, "$.images.console_web.reference", "reference_mismatch")


def test_control_plane_host_output_is_distinct_from_installed_control_plane():
    data = {
        "cluster_arn": "arn:aws:ecs:us-east-1:111122223333:cluster/molejo-k7m2q",
        "execution_role_arn": "arn:aws:iam::111122223333:role/execution",
        "task_role_arn": "arn:aws:iam::111122223333:role/task",
        "log_group": "/molejo/labs/k7m2q/control-plane",
        "alb_arn": "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/cp",
        "alb_dns_name": "internal.example.invalid",
        "listener_arn": "arn:aws:elasticloadbalancing:us-east-1:111122223333:listener/app/cp",
        "target_group_arn": "arn:aws:elasticloadbalancing:us-east-1:111122223333:targetgroup/cp",
        "task_security_group_id": "sg-0123456789abcdef0",
        "hostname": "cp-k7m2q.lab.example.invalid",
        "container_port": 8080,
    }
    output = ControlPlaneHostOutput.from_dict(envelope("control_plane_host", data), IDENTITY)

    assert ControlPlaneHostOutput.from_dict(output.to_dict(), IDENTITY) == output
    assert "service" not in output.to_dict()["data"]


def test_control_plane_and_cluster_outputs_round_trip_with_exact_fields():
    control_plane_data = {
        "api_origin": "https://cp-k7m2q.lab.example.invalid",
        "console_origin": "https://console-k7m2q.lab.example.invalid",
        "agent_enrollment_url": "https://cp-k7m2q.lab.example.invalid/agent-enrollment",
        "agent_ca_bundle_ref": artifact_ref(),
        "agent_grpc_address": "cp-k7m2q.internal:8443",
        "agent_grpc_server_name": "cp-k7m2q.internal",
    }
    control_plane = ControlPlaneOutput.from_dict(
        envelope("control_plane", control_plane_data), IDENTITY
    )
    cluster = ClusterOutput.from_dict(
        envelope(
            "cluster",
            {
                "instance_id": "i-0123456789abcdef0",
                "cluster_uid": "00000000-0000-4000-8000-000000000000",
                "k3s_version": "v1.33.4+k3s1",
                "architecture": "arm64",
            },
        ),
        IDENTITY,
    )

    assert ControlPlaneOutput.from_dict(control_plane.to_dict(), IDENTITY) == control_plane
    assert ClusterOutput.from_dict(cluster.to_dict(), IDENTITY) == cluster


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("environment_id", "m4n6p"),
        ("account_id", "999900001111"),
        ("region", "sa-east-1"),
    ],
)
def test_output_consumer_rejects_each_identity_mismatch(field, value):
    document = envelope(
        "cluster",
        {
            "instance_id": "i-0123456789abcdef0",
            "cluster_uid": "00000000-0000-4000-8000-000000000000",
            "k3s_version": "v1.33.4+k3s1",
            "architecture": "arm64",
        },
    )
    document[field] = value

    with pytest.raises(ContractError) as exc_info:
        ClusterOutput.from_dict(document, IDENTITY)

    assert_issue(exc_info, f"$.{field}", "reference_mismatch")


@pytest.mark.parametrize(
    ("field", "value"),
    [("composition", "another-composition"), ("component", "database")],
)
def test_output_rejects_composition_and_component_mismatches(field, value):
    document = envelope(
        "cluster",
        {
            "instance_id": "i-0123456789abcdef0",
            "cluster_uid": "00000000-0000-4000-8000-000000000000",
            "k3s_version": "v1.33.4+k3s1",
            "architecture": "arm64",
        },
    )
    document[field] = value

    with pytest.raises(ContractError) as exc_info:
        ClusterOutput.from_dict(document, IDENTITY)

    assert_issue(exc_info, f"$.{field}", "invalid_value")


@pytest.mark.parametrize(
    ("output_type", "component", "data"),
    [
        (
            RegistryOutput,
            "registry",
            {
                "repositories": {
                    role: {"name": role, "uri": f"example/{role}", "arn": f"example:{role}"}
                    for role in (
                        "platform_operator",
                        "cluster_agent",
                        "control_plane_api",
                        "console_web",
                    )
                }
            },
        ),
        (
            DatabaseOutput,
            "database",
            {
                "database_url_ref": {
                    "type": "ssm_secure_string",
                    "name": "/molejo/labs/k7m2q/secrets/database-url",
                    "version": 3,
                },
                "ca_bundle_ref": artifact_ref(),
            },
        ),
        (
            ControlPlaneOutput,
            "control_plane",
            {
                "api_origin": "https://cp.example.invalid",
                "console_origin": "https://console.example.invalid",
                "agent_enrollment_url": "https://cp.example.invalid/enroll",
                "agent_ca_bundle_ref": artifact_ref(),
                "agent_grpc_address": "cp.internal:8443",
                "agent_grpc_server_name": "cp.internal",
            },
        ),
        (
            ClusterOutput,
            "cluster",
            {
                "instance_id": "i-0123456789abcdef0",
                "cluster_uid": "00000000-0000-4000-8000-000000000000",
                "k3s_version": "v1.33.4+k3s1",
                "architecture": "arm64",
            },
        ),
    ],
    ids=("registry", "database", "control-plane", "cluster"),
)
def test_each_output_rejects_unknown_payload_fields(output_type, component, data):
    data["extra"] = "x"

    with pytest.raises(ContractError) as exc_info:
        output_type.from_dict(envelope(component, data), IDENTITY)

    assert_issue(exc_info, "$.data.extra", "unknown_field")


def test_lifecycle_preserves_provided_resources_and_owns_ecr_per_environment():
    resolved = resolve(
        CompositionConfig.from_dict(example_dict()), "stateful_application", IDENTITY
    )
    lifecycle = {entry.logical_resource: entry for entry in resolved.lifecycle}

    for name in (
        "records_bucket",
        "lock_table",
        "vpc",
        "public_subnets",
        "hosted_zone",
        "certificate",
    ):
        assert lifecycle[name].lifecycle_scope == "provided"
        assert lifecycle[name].on_environment_teardown == "preserve"
    assert lifecycle["ecr_repositories"].lifecycle_scope == "environment"
    assert lifecycle["ecr_repositories"].on_environment_teardown == "delete"
    assert "stateless_application" in lifecycle["hosted_zone"].consumed_by
    assert "stateless_application" in lifecycle["control_plane_host"].consumed_by
    assert "stateless_application" in lifecycle["cluster_host"].consumed_by
    assert "stateful_application" in lifecycle["hosted_zone"].consumed_by
    assert "stateful_application" in lifecycle["control_plane_host"].consumed_by
    assert "stateful_application" in lifecycle["cluster_host"].consumed_by
    assert lifecycle["stateful_application"].on_environment_teardown == "delete"


def test_contract_module_has_no_cloud_sdk_or_effect_adapter_imports():
    source = (EXAMPLE.parent / "model.py").read_text()

    for forbidden in ("boto3", "botocore", "subprocess", "urllib", "requests"):
        assert forbidden not in source
