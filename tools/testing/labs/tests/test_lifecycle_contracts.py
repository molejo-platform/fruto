"""Characterize persisted inputs and lifecycle ordering before changing composition."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock

import pytest
from tools.testing.labs.k3s import cli
from tools.testing.labs.k3s.model import Config
from tools.testing.labs.registry.local import Journal
from tools.testing.labs.registry.model import LabError

FIXTURES = Path(__file__).parent / "fixtures"


def recorded(name):
    return json.loads((FIXTURES / f"{name}-config.json").read_text())


def test_legacy_configuration_records():
    config = Config(**recorded("parent"))
    config.validate()
    assert asdict(config) == recorded("parent")
    assert asdict(config.registry_config()) == recorded("registry")
    assert config.node_config().record() == recorded("node")


@pytest.fixture
def lifecycle(tmp_path, monkeypatch):
    events = []
    registry, node = Mock(), Mock()
    for name, component in [("registry", registry), ("node", node)]:
        for action in ("up", "down", "preflight"):
            getattr(component, action).side_effect = lambda name=name, action=action: events.append(
                f"{name}:{action}"
            )
    monkeypatch.setattr(cli, "AWS", Mock())
    monkeypatch.setattr(cli, "Provision", lambda *_: registry)
    monkeypatch.setattr(cli, "Cluster", lambda *_: node)
    monkeypatch.setattr(cli.shutil, "which", lambda name: name)
    monkeypatch.setattr(cli, "verify_registry", lambda _: events.append("registry:verify"))
    monkeypatch.setattr(cli, "run_remote_check", lambda *args: events.append("node:ready"))
    monkeypatch.setattr(cli, "verify", lambda _: events.append("node:verify"))
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(recorded("parent")))
    args = argparse.Namespace(action="up", apply=True, config=config_path, run_dir=tmp_path / "run")
    return args, events, node, registry


@pytest.mark.parametrize("action", ["up", "cycle"])
def test_registry_is_verified_before_node_and_cleanup_is_last(lifecycle, action):
    args, events, _, _ = lifecycle
    args.action = action
    cli.run(args)
    expected = ["node:preflight", "registry:up", "registry:verify", "node:up", "node:ready"]
    if action == "cycle":
        expected += ["node:verify", "node:down", "registry:down"]
    assert events == expected
    journal = Journal(args.run_dir)
    assert journal.data["result"] == "passed"
    assert journal.data["phase"] == ("removed" if action == "cycle" else "k3s-ready")
    for name in ("registry", "node"):
        assert Journal(args.run_dir / name).data["config"] == recorded(name)


def test_resume_legacy_children_and_repeated_down(lifecycle):
    args, events, _, _ = lifecycle
    cli.run(args)
    # Rewrite from fixed pre-refactor records, not from the new serializer.
    for name in ("registry", "node"):
        child = Journal(args.run_dir / name)
        child.data["config"] = recorded(name)
        child.save()
    args.config, args.action = None, "verify"
    events.clear()
    cli.run(args)
    assert events == ["node:verify"]
    args.action = "down"
    cli.run(args)
    cli.run(args)
    assert events[1:] == ["node:down", "registry:down"] * 2


@pytest.mark.parametrize("failure", [LabError("original"), KeyboardInterrupt()])
def test_original_failure_survives_cleanup_failure(lifecycle, monkeypatch, failure):
    args, _, node, registry = lifecycle
    args.action = "cycle"
    monkeypatch.setattr(cli, "verify", Mock(side_effect=failure))
    node.down.side_effect = LabError("cleanup blocked")
    with pytest.raises(type(failure)) as error:
        cli.run(args)
    assert error.value is failure
    registry.down.assert_not_called()
    journal = Journal(args.run_dir)
    assert journal.data["result"] == "failed"
    assert journal.data["cleanup"] == "failed"
    assert journal.data["failure"] == cli.safe_error(failure)


def test_child_target_mismatch_prevents_effects(lifecycle):
    args, events, _, _ = lifecycle
    cli.run(args)
    child = Journal(args.run_dir / "node")
    child.data["config"]["aws_region"] = "different-region"
    child.save()
    args.config, args.action = None, "down"
    events.clear()
    with pytest.raises(LabError, match="child configuration differs"):
        cli.run(args)
    assert not events
