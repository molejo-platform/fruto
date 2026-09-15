import os
from types import SimpleNamespace

import pytest
import yaml
from botocore.exceptions import ClientError
from tools.testing.labs.aws_fargate_k3s.model import (
    EnvironmentIdentity,
    EnvironmentOperationError,
)
from tools.testing.labs.aws_fargate_k3s.stages import AwsStageActions

IDENTITY = EnvironmentIdentity("aaaaa", "111122223333", "us-east-1")


def client_error(code, operation):
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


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


def stage_record():
    return SimpleNamespace(
        identity=IDENTITY,
        resolved_config={
            "backend": {"records_bucket": "records"},
            "network": {
                "vpc_id": "vpc-123",
                "public_subnets": [{"subnet_id": "subnet-123"}],
            },
            "domain": {
                "hosted_zone_id": "Z123",
                "base_domain": "lab.example.invalid",
            },
        },
    )


def stage_proofs():
    repositories = {
        role: {
            "name": role,
            "uri": f"example.invalid/{role}",
            "arn": f"arn:aws:ecr:us-east-1:111122223333:repository/{role}",
        }
        for role in ("platform_operator", "cluster_agent", "control_plane_api", "console_web")
    }
    host = {
        "cluster_arn": "arn:aws:ecs:us-east-1:111122223333:cluster/control-plane",
        "execution_role_arn": "arn:aws:iam::111122223333:role/execution",
        "task_role_arn": "arn:aws:iam::111122223333:role/task",
        "log_group": "/molejo/labs/aaaaa/control-plane",
        "alb_arn": "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/cp",
        "alb_dns_name": "cp-alb.example.invalid",
        "listener_arn": "arn:aws:elasticloadbalancing:us-east-1:111122223333:listener/app/cp",
        "target_group_arn": "arn:aws:elasticloadbalancing:us-east-1:111122223333:targetgroup/cp",
        "task_security_group_id": "sg-0123456789abcdef0",
        "hostname": "cp-aaaaa.lab.example.invalid",
        "container_port": 8080,
    }
    return {
        "registry": {"outputs": {"contract": envelope("registry", {"repositories": repositories})}},
        "control_plane_host": {"outputs": {"contract": envelope("control_plane_host", host)}},
        "cluster": {
            "outputs": {
                "cluster": {
                    "instance_id": "i-0123456789abcdef0",
                    "security_group_id": "sg-0fedcba9876543210",
                    "role_name": "cluster-role",
                }
            }
        },
    }


def test_stateless_values_reuse_the_control_plane_load_balancer():
    actions = object.__new__(AwsStageActions)
    actions._select_region = lambda _region: None

    values = actions.values("stateless_application", stage_record(), stage_proofs())

    assert values["load_balancer_arn"].endswith("loadbalancer/app/cp")
    assert values["https_listener_arn"].endswith("listener/app/cp")
    assert "subnet_ids" not in values
    assert "certificate_arn" not in values


def test_stateless_verification_requires_the_owned_routing_topology():
    actions = object.__new__(AwsStageActions)

    with pytest.raises(EnvironmentOperationError, match="topology proof is incomplete"):
        actions._verify_stateless_application(stage_record(), {"resource_addresses": []})


class StableWaiter:
    def wait(self, **_kwargs):
        return None


class StatefulControlPlaneECS:
    def __init__(self):
        self.described_task = ""
        self.registered = None

    def describe_services(self, **_kwargs):
        return {
            "services": [
                {
                    "taskDefinition": "incomplete-stateful-definition",
                    "deployments": [
                        {
                            "status": "PRIMARY",
                            "rolloutState": "IN_PROGRESS",
                            "taskDefinition": "incomplete-stateful-definition",
                        },
                        {
                            "status": "ACTIVE",
                            "rolloutState": "COMPLETED",
                            "taskDefinition": "active-runtime-definition",
                        },
                    ],
                }
            ]
        }

    def describe_task_definition(self, *, taskDefinition):
        self.described_task = taskDefinition
        return {
            "taskDefinition": {
                "taskRoleArn": "task-role",
                "executionRoleArn": "execution-role",
                "networkMode": "awsvpc",
                "containerDefinitions": [
                    {
                        "name": "control-plane-api",
                        "environment": [{"name": "MOLEJO_HTTP_ADDR", "value": ":8081"}],
                        "secrets": [],
                    }
                ],
                "cpu": "512",
                "memory": "1024",
                "runtimePlatform": {"cpuArchitecture": "ARM64"},
            }
        }

    def register_task_definition(self, **kwargs):
        self.registered = kwargs
        return {"taskDefinition": {"taskDefinitionArn": "stateful-definition"}}

    def update_service(self, **_kwargs):
        return None

    def get_waiter(self, _name):
        return StableWaiter()


def test_stateful_control_plane_extends_the_active_runtime_definition():
    actions = object.__new__(AwsStageActions)
    actions.ecs = StatefulControlPlaneECS()
    actions._control_plane_infra = lambda _record: {
        "cluster_arn": "cluster",
        "service_name": "service",
    }
    stateful = {
        "secret_table_name": "table",
        "hostname": "pg.example.invalid",
        "node_port": 30432,
        "fingerprint_parameter_name": "/fingerprint",
    }

    actions._enable_stateful_control_plane(stage_record(), stateful)

    assert actions.ecs.described_task == "active-runtime-definition"
    environment = {
        item["name"]: item["value"]
        for item in actions.ecs.registered["containerDefinitions"][0]["environment"]
    }
    assert environment["MOLEJO_HTTP_ADDR"] == ":8081"
    assert environment["MOLEJO_PARAMETER_DYNAMODB_TABLE"] == "table"


class ProbeStore:
    def __init__(self, events, initial=None):
        self.events = events
        self.value = initial

    def get_json(self, bucket, key):
        return self.value

    def put_json(self, bucket, key, value):
        self.events.append(("journal", value["status"]))
        self.value = value


class ProbeEC2:
    def __init__(self, events):
        self.events = events
        self.tokens = []

    def run_instances(self, **kwargs):
        self.events.append(("ec2", "run"))
        self.tokens.append(kwargs["ClientToken"])
        return {"Instances": [{"InstanceId": "i-0123456789abcdef0"}]}


def test_database_probe_persists_idempotency_token_before_ec2_effect():
    events = []
    actions = object.__new__(AwsStageActions)
    actions.store = ProbeStore(events)
    actions.ec2 = ProbeEC2(events)
    record = SimpleNamespace(
        identity=SimpleNamespace(environment_id="aaaaa"),
        resolved_config={"backend": {"records_bucket": "records"}},
    )

    instance_id = actions._ensure_probe_instance(
        record,
        {"probe_instance_profile": "profile", "probe_security_group_id": "sg-123"},
        "ami-123",
        "t3.micro",
        "subnet-123",
    )

    assert instance_id == "i-0123456789abcdef0"
    assert events[:2] == [("journal", "starting"), ("ec2", "run")]
    assert actions.store.value["status"] == "running"


def test_database_probe_rejects_a_journal_for_another_environment():
    actions = object.__new__(AwsStageActions)
    actions.store = ProbeStore(
        [],
        {
            "schema_version": 1,
            "record_type": "database_probe",
            "environment_id": "bbbbb",
            "client_token": "1" * 32,
            "status": "starting",
            "updated_at": "2026-09-14T20:00:00Z",
        },
    )
    record = SimpleNamespace(
        identity=SimpleNamespace(environment_id="aaaaa"),
        resolved_config={"backend": {"records_bucket": "records"}},
    )

    with pytest.raises(EnvironmentOperationError, match="journal is invalid"):
        actions._read_probe_journal(record)


def test_private_docker_config_links_only_the_buildx_binary(tmp_path, monkeypatch):
    source_config = tmp_path / "source"
    source = source_config / "cli-plugins/docker-buildx"
    source.parent.mkdir(parents=True)
    source.write_text("plugin")
    destination = tmp_path / "private"
    destination.mkdir()
    monkeypatch.setenv("DOCKER_CONFIG", os.fspath(source_config))

    AwsStageActions._link_buildx_plugin(destination)

    link = destination / "cli-plugins/docker-buildx"
    assert link.is_symlink()
    assert link.resolve() == source.resolve()
    assert not (destination / "config.json").exists()


class MissingProbeEC2(ProbeEC2):
    def describe_instances(self, **_kwargs):
        raise client_error("InvalidInstanceID.NotFound", "DescribeInstances")


def test_database_probe_restarts_when_the_journal_instance_is_gone():
    events = []
    actions = object.__new__(AwsStageActions)
    actions.store = ProbeStore(
        events,
        {
            "schema_version": 1,
            "record_type": "database_probe",
            "environment_id": "aaaaa",
            "client_token": "1" * 32,
            "instance_id": "i-0123456789abcdef0",
            "status": "cleanup_pending",
            "updated_at": "2026-09-14T20:00:00Z",
        },
    )
    actions.ec2 = MissingProbeEC2(events)

    instance_id = actions._ensure_probe_instance(
        stage_record(),
        {"probe_instance_profile": "profile", "probe_security_group_id": "sg-123"},
        "ami-123",
        "t3.micro",
        "subnet-123",
    )

    assert instance_id == "i-0123456789abcdef0"
    assert actions.ec2.tokens != ["1" * 32]


class BrokenCleanupEC2:
    def terminate_instances(self, **_kwargs):
        raise RuntimeError("cleanup failed")


class BrokenStore(ProbeStore):
    def put_json(self, _bucket, _key, _value):
        raise OSError("journal failed")


def test_database_probe_cleanup_does_not_mask_the_primary_error():
    actions = object.__new__(AwsStageActions)
    actions.ec2 = BrokenCleanupEC2()
    actions.store = BrokenStore([])
    primary = RuntimeError("primary failure")

    def fail_with_cleanup():
        try:
            raise primary
        finally:
            actions._terminate_probe(stage_record(), "i-0123456789abcdef0", primary)

    with pytest.raises(RuntimeError) as error:
        fail_with_cleanup()

    assert error.value is primary


class AbsentStatelessECR:
    def describe_repositories(self, **_kwargs):
        raise client_error("RepositoryNotFoundException", "DescribeRepositories")


class PreservedALB:
    def describe_load_balancers(self, **_kwargs):
        return {"LoadBalancers": [{"LoadBalancerArn": "shared"}]}

    def describe_rules(self, **_kwargs):
        raise client_error("RuleNotFound", "DescribeRules")

    def describe_target_groups(self, **_kwargs):
        raise client_error("TargetGroupNotFound", "DescribeTargetGroups")


class AbsentSecurityGroupRules:
    def describe_security_group_rules(self, **_kwargs):
        raise client_error("InvalidSecurityGroupRuleId.NotFound", "DescribeSecurityGroupRules")


class AbsentDNS:
    def list_resource_record_sets(self, **_kwargs):
        return {"ResourceRecordSets": []}


class CapturingSSM:
    def send_command(self, **kwargs):
        self.script = kwargs["Parameters"]["commands"][0]
        return {"Command": {"CommandId": "command"}}


class FailedSSM:
    def get_command_invocation(self, **_kwargs):
        return {"Status": "Failed", "ResponseCode": 1}


def heredoc(script, path):
    marker = f"cat >{path} <<'EOF'\n"
    return script.split(marker, 1)[1].split("\nEOF\n", 1)[0]


def test_http_edge_uses_the_product_gateway_policy_and_minimal_traefik():
    actions = object.__new__(AwsStageActions)
    actions.ssm = CapturingSSM()
    actions._wait_command = lambda _command_id, _instance_id: None

    actions._prepare_http_edge(
        stage_record(),
        "i-0123456789abcdef0",
        {"exact_hostname": "testkit-aaaaa.lab.example.invalid", "node_port": 32443},
    )

    chart = yaml.safe_load(heredoc(actions.ssm.script, "/tmp/traefik-chart.yaml"))
    values = yaml.safe_load(chart["spec"]["valuesContent"])
    assert values["providers"] == {
        "kubernetesGateway": {"enabled": True, "experimentalChannel": False},
        "kubernetesIngress": {"enabled": False},
        "kubernetesCRD": {"enabled": False},
    }
    assert values["gateway"] == {"enabled": False}
    assert values["ingressClass"] == {"enabled": False}
    assert values["api"] == {"dashboard": False}
    assert values["ports"]["websecure"] == {
        "port": 8443,
        "exposedPort": 443,
        "nodePort": 32443,
        "expose": {"default": True},
    }

    gateway = yaml.safe_load(heredoc(actions.ssm.script, "/tmp/molejo-edge.yaml"))
    for listener in gateway["spec"]["listeners"]:
        routes = listener["allowedRoutes"]
        assert routes["kinds"] == [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute"}]
        assert routes["namespaces"] == {
            "from": "Selector",
            "selector": {"matchLabels": {"platform.molejo.dev/http-publication": "enabled"}},
        }
    assert "trap 'rm -f /tmp/edge.key /tmp/edge.crt' EXIT" in actions.ssm.script


def test_remote_command_failure_reports_safe_diagnostic_identifiers():
    actions = object.__new__(AwsStageActions)
    actions.ssm = FailedSSM()

    with pytest.raises(
        EnvironmentOperationError,
        match=(
            r"remote command command-123 failed on i-0123456789abcdef0 "
            r"\(Failed, response code 1\)"
        ),
    ):
        actions._wait_command("command-123", "i-0123456789abcdef0")


def test_stateless_teardown_preserves_the_shared_alb_and_removes_owned_routing():
    actions = object.__new__(AwsStageActions)
    actions._select_region = lambda _region: None
    actions.ecr = AbsentStatelessECR()
    actions.elbv2 = PreservedALB()
    actions.ec2 = AbsentSecurityGroupRules()
    actions.route53 = AbsentDNS()
    edge = {
        "load_balancer_arn": "shared",
        "listener_rule_arn": "rule",
        "target_group_arn": "target",
        "alb_to_k3s_rule_id": "sgr-egress",
        "k3s_from_alb_rule_id": "sgr-ingress",
    }

    result = actions.verify_destroyed(
        "stateless_application",
        stage_record(),
        {"outputs": {"edge": edge}},
        {"resource_addresses": []},
    )

    assert result == {
        "edge_routing_absent": True,
        "shared_load_balancer_preserved": True,
        "testkit_repository_absent": True,
    }
