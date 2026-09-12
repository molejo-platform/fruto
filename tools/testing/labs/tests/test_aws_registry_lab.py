"""Safety boundaries exercised without cloud credentials or cloud mutations."""

import json
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from tools.testing.labs.registry.aws import AWS
from tools.testing.labs.registry.cli import safe_error
from tools.testing.labs.registry.local import Journal, environment
from tools.testing.labs.registry.model import Config, LabError, owned, public_route
from tools.testing.labs.registry.provision import Provision
from tools.testing.labs.registry.verify import fixture, validate_pull


@pytest.fixture
def config():
    return Config(
        "example",
        "eu-west-1",
        "123456789012",
        "vpc-123",
        "subnet-123",
        "example-profile",
        "ami-123",
        "example-bucket",
        "/example/lab",
        "registry-unit-test",
        "docker.io/library/registry@sha256:" + "a" * 64,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": "../escape"},
        {"aws_profile": ""},
        {"disk_gib": 100},
        {"local_port": 0},
        {"registry_image": "registry:latest"},
        {"expected_account_id": "wrong"},
        {"parameter_prefix": "/example/"},
        {"timeout": 0},
        {"instance_type": "m5.24xlarge"},
    ],
)
def test_invalid_inputs_are_rejected(config, changes):
    with pytest.raises(LabError):
        replace(config, **changes).validate()


def test_target_is_configurable(config):
    config.validate()
    assert config.aws_region == "eu-west-1"


def test_existing_ledger_is_never_overwritten(tmp_path, config):
    directory = tmp_path / "run"
    first = Journal(directory, asdict(config))
    first.data["parameters"].append("/pending-resource")
    first.save()
    with pytest.raises(FileExistsError):
        Journal(directory, asdict(config))
    assert Journal(directory).data["parameters"] == ["/pending-resource"]


def test_lock_excludes_concurrent_writer(tmp_path, config):
    first = Journal(tmp_path / "run", asdict(config))
    second = Journal(first.path)
    with first.lock(), pytest.raises(LabError), second.lock():
        pass


def test_shell_credentials_not_forwarded(monkeypatch, config, tmp_path):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "never-copy-this")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "never-copy-this-either")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "never-copy-token")
    monkeypatch.setenv("TF_VAR_secret", "never-copy")
    monkeypatch.setenv("TF_LOG", "TRACE")
    monkeypatch.setenv("TF_LOG_PATH", "/tmp/unsafe-provider.log")
    env = environment(config, tmp_path)
    assert env["AWS_PROFILE"] == config.aws_profile
    assert "AWS_ACCESS_KEY_ID" not in env and "AWS_SECRET_ACCESS_KEY" not in env
    assert "AWS_SESSION_TOKEN" not in env and "TF_VAR_secret" not in env
    assert "TF_LOG" not in env and "TF_LOG_PATH" not in env


def test_only_active_attached_internet_gateway_proves_public_route():
    route = {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1", "State": "active"}
    assert public_route([route], ["igw-1"])
    assert not public_route([route], ["igw-2"])
    assert not public_route([{**route, "State": "blackhole"}], ["igw-1"])
    assert not public_route([{**route, "GatewayId": "nat-1"}], ["igw-1"])


def test_ownership_requires_both_tags(config):
    assert owned(config.tags, config.tags)
    assert not owned({"LabRun": config.run_id}, config.tags)
    assert not owned({**config.tags, "LabRun": "someone-else"}, config.tags)


def test_sdk_payload_is_not_a_safe_diagnostic():
    error = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "password=not-for-logs"}}, "GetParameter"
    )
    assert safe_error(error) == "AWS GetParameter: AccessDenied"


def test_pull_proves_manifest_and_blob_integrity(tmp_path):
    digest = fixture(tmp_path / "image", "unique-marker")
    validate_pull(tmp_path / "image", digest)
    blob = tmp_path / "image/blobs/sha256" / digest.split(":")[1]
    manifest = json.loads(blob.read_text())
    layer = tmp_path / "image/blobs/sha256" / manifest["layers"][0]["digest"].split(":")[1]
    layer.write_bytes(b"corrupted")
    with pytest.raises(LabError):
        validate_pull(tmp_path / "image", digest)


def test_cleanup_continues_when_compute_cleanup_fails(tmp_path, config):
    journal = Journal(tmp_path / "run", asdict(config))
    journal.data["parameters"] = ["/owned"]
    aws = Mock(c=config, j=journal, tags=config.tags, parameter_root=config.parameter_root)
    provision = Provision(aws)
    provision._destroy_compute = Mock(side_effect=LabError("compute blocked"))
    with pytest.raises(LabError, match="cleanup incomplete"):
        provision.down()
    aws.clean_transport.assert_called_once()
    aws.delete_parameter.assert_called_once_with("/owned")
    assert journal.data["cleanup"] == "failed"


def test_failed_observation_is_not_absence(tmp_path, config):
    journal = Journal(tmp_path / "run", asdict(config))
    aws = Mock(c=config, j=journal, tags=config.tags, parameter_root=config.parameter_root)
    aws.ec2.describe_volumes.side_effect = ClientError(
        {"Error": {"Code": "UnauthorizedOperation"}}, "DescribeVolumes"
    )
    with pytest.raises(ClientError):
        Provision(aws).compute.wait_absent("volume", "vol-123")


def test_intent_is_saved_before_parameter_write(tmp_path, config):
    journal = Journal(tmp_path / "run", asdict(config))
    aws = object.__new__(AWS)
    aws.c, aws.j = config, journal
    aws.tags, aws.parameter_root = config.tags, config.parameter_root

    class NotFound(Exception):
        pass

    aws.ssm = Mock()
    aws.ssm.exceptions.ParameterNotFound = NotFound
    aws.ssm.get_parameter.side_effect = NotFound

    def write(**kwargs):
        recorded = json.loads((journal.path / "report.json").read_text())
        assert kwargs["Name"] in recorded["parameters"]
        assert "secret-value" not in json.dumps(recorded)
        raise TimeoutError()

    aws.ssm.put_parameter.side_effect = write
    with pytest.raises(TimeoutError):
        aws.reserve_parameter("/owned", "SecureString", "secret-value")


def test_stack_owns_no_shared_network_or_credentials():
    stack = Path("tools/testing/labs/opentofu/aws-registry/main.tf").read_text()
    assert 'resource "aws_instance"' in stack
    assert 'resource "aws_security_group"' in stack
    for resource in (
        "aws_vpc",
        "aws_subnet",
        "aws_route",
        "aws_iam_role",
        "aws_s3_bucket",
        "aws_ssm_parameter",
    ):
        assert f'resource "{resource}"' not in stack


def test_transport_probe_collision_never_deletes_foreign_object(tmp_path, config):
    journal = Journal(tmp_path / "run", asdict(config))
    journal.data.update(probe_key="registry-lab/run/probe", probe_nonce="our-nonce")
    aws = object.__new__(AWS)
    aws.c, aws.j = config, journal
    aws.tags, aws.parameter_root = config.tags, config.parameter_root
    aws.s3 = Mock()
    aws.s3.head_object.return_value = {"Metadata": {"lab-nonce": "different-owner"}}
    with pytest.raises(LabError, match="ownership mismatch"):
        aws.clean_transport()
    aws.s3.delete_object.assert_not_called()


def test_cleanup_erases_interrupted_auth_scratch(tmp_path, config):
    journal = Journal(tmp_path / "run", asdict(config))
    scratch = journal.path / "registry-verify-interrupted"
    scratch.mkdir()
    (scratch / "auth.json").write_text("sensitive-auth-fixture")
    aws = Mock(c=config, j=journal, tags=config.tags, parameter_root=config.parameter_root)
    provision = Provision(aws)
    provision._destroy_compute = Mock()
    provision.down()
    assert not scratch.exists()


def test_subprocess_failure_does_not_echo_secret_payload():
    import os
    import sys

    from tools.testing.labs.registry.local import command

    with pytest.raises(LabError) as error:
        command(
            [sys.executable, "-c", 'print("secret-not-for-logs"); raise SystemExit(1)'],
            os.environ.copy(),
        )
    assert "secret-not-for-logs" not in str(error.value)


def test_subprocess_has_bounded_execution():
    import os
    import subprocess
    import sys

    from tools.testing.labs.registry.local import command

    with pytest.raises(subprocess.TimeoutExpired):
        command(
            [sys.executable, "-c", "import time; time.sleep(20)"], os.environ.copy(), timeout=0.05
        )


def test_missing_state_imports_owned_resources_without_treating_read_errors_as_empty(
    tmp_path, config
):
    journal = Journal(tmp_path / "run", asdict(config))
    aws = Mock(c=config, j=journal, tags=config.tags, parameter_root=config.parameter_root)
    aws.discover_and_record.side_effect = [
        ([{"InstanceId": "i-owned", "State": {"Name": "running"}}], [{"GroupId": "sg-owned"}]),
        ([{"InstanceId": "i-owned", "State": {"Name": "terminated"}}], []),
    ]
    provision = Provision(aws)
    (provision.stack / ".terraform").mkdir(parents=True)
    provision.compute.tofu = Mock(return_value=("", 0))
    provision.compute.resources = Mock(return_value=[])
    provision._destroy_compute()
    calls = [call.args for call in provision.compute.tofu.call_args_list]
    assert ("state", "list") not in calls
    assert ("import", "-input=false", "aws_security_group.registry", "sg-owned") in calls
    assert ("import", "-input=false", "aws_instance.registry", "i-owned") in calls
