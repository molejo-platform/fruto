"""Local safety and executable-artifact tests; no AWS access."""

import importlib.util
import io
import json
import tarfile
from dataclasses import asdict, replace
from unittest.mock import Mock, call

import pytest
from tools.testing.labs.k3s.cli import cleanup
from tools.testing.labs.k3s.cluster import Cluster
from tools.testing.labs.k3s.model import Config, validate_cidrs
from tools.testing.labs.registry.local import ROOT, Journal
from tools.testing.labs.registry.model import LabError
from tools.testing.labs.registry.verify import fixture, validate_pull


@pytest.fixture
def config():
    return Config(
        {
            "aws_profile": "example",
            "aws_region": "eu-west-1",
            "expected_account_id": "123456789012",
            "vpc_id": "vpc-123",
            "subnet_id": "subnet-123",
            "instance_profile": "example",
            "ami_id": "ami-123",
            "ansible_bucket": "example",
            "parameter_prefix": "/example",
            "run_id": "lab-unit-test",
            "registry_image": "registry@sha256:" + "a" * 64,
        },
        "v1.36.4+k3s1",
        "b" * 64,
        "c" * 64,
        "node-profile",
        "ami-456",
    )


def test_separate_ownership_shared_credential_reference(config):
    config.validate()
    node, registry = config.node_config(), config.registry_config()
    assert node.parameter_root == registry.parameter_root
    assert node.tags != registry.tags and node.inputs.run_id != registry.run_id
    assert node.inputs.instance_profile != registry.instance_profile
    assert node.inputs.aws_region == "eu-west-1"


@pytest.mark.parametrize(
    "changes",
    [
        {"k3s_version": "latest"},
        {"k3s_sha256": "wrong"},
        {"installer_sha256": ""},
        {"node_disk_gib": 100},
        {"node_instance_type": "t3.micro"},
        {"cycle_timeout": 0},
        {"pod_cidr": "10.42.1.1/16"},
        {"service_cidr": "10.42.0.0/16"},
    ],
)
def test_invalid_inputs(config, changes):
    with pytest.raises(LabError):
        replace(config, **changes).validate()


def test_reject_vpc_overlap():
    with pytest.raises(LabError):
        validate_cidrs("10.42.0.0/16", "10.43.0.0/16", ["10.0.0.0/8"])
    validate_cidrs("10.42.0.0/16", "10.43.0.0/16", ["172.31.0.0/16"])


def test_cleanup_reverse_order(config, tmp_path):
    j = Journal(tmp_path / "run", asdict(config))
    parent = Mock()
    cleanup(j, parent.node, parent.registry)
    assert parent.mock_calls == [call.node.down(), call.registry.down()]
    assert j.data["cleanup"] == "passed"


def test_failed_node_cleanup_preserves_registry(config, tmp_path):
    j = Journal(tmp_path / "run", asdict(config))
    node, registry = Mock(), Mock()
    node.down.side_effect = LabError("compute still exists")
    with pytest.raises(LabError):
        cleanup(j, node, registry)
    registry.down.assert_not_called()
    assert Journal(j.path).data["cleanup"] == "failed"


def test_executable_fixture_integrity(tmp_path):
    source = tmp_path / "image"
    digest = fixture(source, "unique-run", b"ELF-test-payload")
    validate_pull(source, digest)
    blob = source / "blobs/sha256"
    manifest = json.loads((blob / digest.split(":")[1]).read_bytes())
    config = json.loads((blob / manifest["config"]["digest"].split(":")[1]).read_bytes())
    assert config["config"]["Entrypoint"] == ["/lab-app"]
    layer = (blob / manifest["layers"][0]["digest"].split(":")[1]).read_bytes()
    with tarfile.open(fileobj=io.BytesIO(layer), mode="r:gz") as archive:
        assert archive.getmember("lab-app").mode == 0o755
        assert archive.extractfile("lab-marker").read() == b"unique-run"


def test_rule_boundaries(config, tmp_path):
    j = Journal(tmp_path / "node", config.node_config().record())
    j.data.update(sg_ids=["sg-node"], registry_binding={"sg_id": "sg-registry"})
    aws = Mock(
        c=config.node_config().inputs,
        j=j,
        tags=config.node_config().tags,
        parameter_root=config.node_config().parameter_root,
    )
    node = Cluster(aws, config, Mock())
    rule = {
        "GroupId": "sg-registry",
        "IsEgress": False,
        "IpProtocol": "tcp",
        "FromPort": 5000,
        "ToPort": 5000,
        "ReferencedGroupInfo": {"GroupId": "sg-node"},
        "Tags": [{"Key": k, "Value": v} for k, v in aws.tags.items()],
    }
    node.validate_rule(rule)
    for altered in [
        dict(rule, CidrIpv4="0.0.0.0/0"),
        dict(rule, GroupId="sg-other"),
        dict(rule, FromPort=443),
        dict(rule, Tags=[]),
    ]:
        with pytest.raises(LabError):
            node.validate_rule(altered)


def guest(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "tools/testing/labs/ansible/aws-k3s-lab" / (name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_guest_secret_stays_in_private_json_yaml(tmp_path, monkeypatch, capsys):
    module = guest("provision_registry")
    ssm = Mock()
    ssm.get_parameter.side_effect = [
        {"Parameter": {"Value": "user"}},
        {"Parameter": {"Value": 'password:\n"injection'}},
    ] * 2
    monkeypatch.setattr(module.boto3, "client", lambda *a, **kw: ssm)
    path = tmp_path / "registries.yaml"
    assert module.reconcile("eu-west-1", "/example", "10.0.0.1:5000", path)
    assert not module.reconcile("eu-west-1", "/example", "10.0.0.1:5000", path)
    assert path.stat().st_mode & 0o077 == 0
    assert json.loads(path.read_text())["configs"]["10.0.0.1:5000"]["auth"]["password"].startswith(
        "password:"
    )
    assert capsys.readouterr().out == ""


def test_failed_kubernetes_query_is_not_absence(monkeypatch):
    module = guest("observe")
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **kw: Mock(returncode=1))
    with pytest.raises(module.CheckFailed, match="observation"):
        module.read("get", "pods")


def test_ingress_recovery_only_imports_validated_owned_rule(config, tmp_path):
    j = Journal(tmp_path / "node", config.node_config().record())
    j.data.update(sg_ids=["sg-node"], registry_binding={"sg_id": "sg-registry"})
    node = Cluster(
        Mock(
            c=config.node_config().inputs,
            j=j,
            tags=config.node_config().tags,
            parameter_root=config.node_config().parameter_root,
        ),
        config,
        Mock(),
    )
    node.read_owned_registry_rules = Mock(return_value=[{"SecurityGroupRuleId": "sgr-owned"}])
    node.tofu = Mock()
    node._recover_registry_ingress("aws_instance.node\naws_security_group.node")
    node.tofu.assert_called_once_with(
        "import", "-input=false", "aws_vpc_security_group_ingress_rule.registry_pull", "sgr-owned"
    )
    node.tofu.reset_mock()
    node._recover_registry_ingress("aws_vpc_security_group_ingress_rule.registry_pull")
    node.tofu.assert_not_called()


def test_failed_rule_observation_aborts_recovery(config, tmp_path):
    j = Journal(tmp_path / "node", config.node_config().record())
    node = Cluster(
        Mock(
            c=config.node_config().inputs,
            j=j,
            tags=config.node_config().tags,
            parameter_root=config.node_config().parameter_root,
        ),
        config,
        Mock(),
    )
    node.read_owned_registry_rules = Mock(side_effect=LabError("AWS observation failed"))
    node.tofu = Mock()
    with pytest.raises(LabError):
        node._recover_registry_ingress("")
    node.tofu.assert_not_called()


def test_remote_script_stops_on_first_failed_effect():
    from tools.testing.labs.registry.verify import remote

    p = Mock()
    p.j.data = {"instance_ids": ["i-owned"]}
    p.aws.ssm.send_command.return_value = {"Command": {"CommandId": "command"}}
    p.aws.ssm.get_command_invocation.return_value = {"Status": "Failed"}
    with pytest.raises(LabError, match="remote acceptance command failed"):
        remote(p, ["false", "echo must-not-run"])
    assert p.aws.ssm.send_command.call_args.kwargs["Parameters"]["commands"] == [
        "set -eu",
        "false",
        "echo must-not-run",
    ]
