import gzip
import io
import os
import tarfile
from types import SimpleNamespace

import pytest
from tools.testing.labs.aws_fargate_k3s.model import EnvironmentOperationError
from tools.testing.labs.aws_fargate_k3s.stages import AwsStageActions


def test_chart_archive_is_reproducible_and_contains_chart_root():
    first = AwsStageActions._archive_chart("deploy/charts/molejo-cluster")
    second = AwsStageActions._archive_chart("deploy/charts/molejo-cluster")

    assert first == second
    with (
        gzip.GzipFile(fileobj=io.BytesIO(first), mode="rb") as contents,
        tarfile.open(fileobj=contents, mode="r") as archive,
    ):
        names = archive.getnames()
    assert "molejo-cluster/Chart.yaml" in names
    assert all(name.startswith("molejo-cluster/") for name in names)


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
