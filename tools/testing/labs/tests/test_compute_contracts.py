"""Recovery decisions and the destructive boundary use independently observed ownership."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from tools.testing.labs.k3s.cluster import Cluster
from tools.testing.labs.k3s.model import Config, registry_binding
from tools.testing.labs.registry.local import Journal
from tools.testing.labs.registry.model import LabError, recovery_candidates
from tools.testing.labs.registry.provision import Provision


@pytest.fixture
def node(tmp_path):
    config = Config(
        **json.loads((Path(__file__).parent / "fixtures/parent-config.json").read_text())
    )
    c = config.node_config()
    j = Journal(tmp_path / "node", c.record())
    j.data.update(instance_ids=["i-owned"], sg_ids=["sg-owned"])
    return Cluster(Mock(c=c.inputs, j=j, tags=c.tags), config, Mock())


def test_recovery_selection_rejects_ambiguous_resources():
    running, terminated = {"State": {"Name": "running"}}, {"State": {"Name": "terminated"}}
    assert recovery_candidates([running, terminated], []) == ([running], [])
    for instances, groups in [([running, running], []), ([], [{}, {}])]:
        with pytest.raises(LabError, match="ambiguous ownership"):
            recovery_candidates(instances, groups)


def test_failed_state_read_never_imports_or_destroys(node):
    node.stack.mkdir()
    (node.stack / ".terraform").mkdir()
    (node.stack / "terraform.tfstate").write_text("{}")
    node.aws.discover_and_record.return_value = ([], [])
    node.compute.tofu = Mock(side_effect=LabError("state read failed"))
    with pytest.raises(LabError, match="state read failed"):
        node._destroy_compute()
    node.compute.tofu.assert_called_once_with("state", "list")


@pytest.mark.parametrize("component", ["registry", "node"])
def test_destruction_requires_validation_before_destroy_and_wait(node, component):
    p = node if component == "node" else Provision(node.aws)
    p.compute = Mock()
    p.compute.recover.return_value = "persisted-state"
    p.compute.resources.return_value = [{"type": "aws_instance"}]
    events = []
    p.compute.recover.side_effect = lambda _: events.append("recover") or "persisted-state"
    p.compute.validate_resource.side_effect = lambda _: events.append("validate")
    p.compute.destroy.side_effect = lambda: events.append("destroy")
    p.compute.wait_removed.side_effect = lambda: events.append("wait")
    if component == "node":
        p._recover_registry_ingress = lambda _: events.append("recover-ingress")
    p._destroy_compute()
    assert events == (["recover", "recover-ingress"] if component == "node" else ["recover"]) + [
        "validate",
        "destroy",
        "wait",
    ]
    p.compute.validate_resource.side_effect = LabError("foreign owner")
    p.compute.destroy.reset_mock()
    with pytest.raises(LabError):
        p._destroy_compute()
    p.compute.destroy.assert_not_called()


@pytest.mark.parametrize("failure", ["foreign", "unobserved", "access-denied"])
def test_compute_rejects_unproven_live_ownership(node, failure):
    resource = {"type": "aws_instance", "values": {"id": "i-owned", "tags": node.aws.tags}}
    if failure == "foreign":
        node.aws.ec2.describe_instances.return_value = {
            "Reservations": [{"Instances": [{"Tags": []}]}]
        }
    elif failure == "unobserved":
        resource["values"]["id"] = "i-foreign"
    else:
        node.aws.ec2.describe_instances.side_effect = ClientError(
            {"Error": {"Code": "UnauthorizedOperation"}}, "DescribeInstances"
        )
    with pytest.raises((LabError, ClientError)):
        node.compute.validate_resource(resource)


def test_binding_preserves_identity_and_rejects_new_incarnation():
    instances = [{"State": {"Name": "running"}, "VpcId": "vpc-1", "PrivateIpAddress": "10.0.0.1"}]
    groups = [{"VpcId": "vpc-1", "GroupId": "sg-registry"}]
    args = (instances, groups, "a" * 64, "vpc-1", "run-123", "/parameters")
    binding = registry_binding(*args, None)
    assert registry_binding(*args, binding) == binding
    assert binding == {
        "version": 1,
        "run_id": "run-123",
        "sg_id": "sg-registry",
        "endpoint": "10.0.0.1:5000",
        "parameter_root": "/parameters",
        "ca_sha256": "a" * 64,
    }
    with pytest.raises(LabError, match="incarnation changed"):
        registry_binding(*args, {**binding, "ca_sha256": "b" * 64})
    with pytest.raises(LabError, match="share the selected VPC"):
        registry_binding(instances, groups, "a" * 64, "vpc-other", "run-123", "/parameters", None)
