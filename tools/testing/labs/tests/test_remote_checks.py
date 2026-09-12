"""Only the requested, successful remote action can enter approved evidence."""

import json
from unittest.mock import Mock

import pytest
from tools.testing.labs.k3s import verify
from tools.testing.labs.registry.local import Journal
from tools.testing.labs.registry.model import LabError

DIGEST = "sha256:" + "a" * 64
RESULTS = {
    "ready": {"node_ready": True, "system_deployments_ready": True},
    "exercise": {
        "cold_pull": True,
        "pod_ready": True,
        "image_digest": DIGEST,
        "clusterip_dns_content": True,
    },
    "negative": {"missing_image_classified": True},
    "resources": {"no_node_pressure_or_oom": True, "private_configuration_modes": True},
}


def run_check(tmp_path, monkeypatch, action, payload):
    journal = Journal(tmp_path / "run", {"synthetic": True})
    monkeypatch.setattr(verify, "remote", lambda *a, **kw: payload)
    args = ("registry/image@" + DIGEST, "marker") if action == "exercise" else ()
    verify.run_remote_check(Mock(j=journal), action, *args)
    return Journal(journal.path).data


@pytest.mark.parametrize("action", RESULTS)
def test_valid_response_records_observation_before_check(tmp_path, monkeypatch, action):
    original = Journal.check

    def check(journal, name):
        assert Journal(journal.path).data["observations"] == [
            {"action": action, "result": RESULTS[action]}
        ]
        original(journal, name)

    monkeypatch.setattr(Journal, "check", check)
    data = run_check(tmp_path, monkeypatch, action, json.dumps(RESULTS[action]))
    assert data["checks"] == ["k3s-" + action]


def invalid_responses():
    for action, result in RESULTS.items():
        for value in ("not JSON", "null", "[]", "{}", '"text"'):
            yield action, value
        yield action, json.dumps({**result, "unexpected": True})
        for field in result:
            yield action, json.dumps({k: v for k, v in result.items() if k != field})
            for bad in (False, 1, "true", None):
                yield action, json.dumps({**result, field: bad})
        other = "ready" if action != "ready" else "negative"
        yield action, json.dumps(RESULTS[other])
    for bad in ("sha256:" + "b" * 64, "invalid"):
        yield "exercise", json.dumps({**RESULTS["exercise"], "image_digest": bad})


@pytest.mark.parametrize(("action", "payload"), list(invalid_responses()))
def test_incompatible_response_never_records_approval(tmp_path, monkeypatch, action, payload):
    with pytest.raises(LabError):
        run_check(tmp_path, monkeypatch, action, payload)
    data = Journal(tmp_path / "run").data
    assert data["checks"] == []
    assert "observations" not in data


def test_three_fresh_images_and_checks_keep_the_existing_order(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "run", {"synthetic": True})
    journal.data["registry_binding"] = {"endpoint": "10.0.0.1:5000"}
    journal.data["ansible_idempotent"] = True
    node = Mock(j=journal)
    node.c.run_id = "test-run"
    node.aws.discover_and_record.return_value = (
        [{"State": {"Name": "running"}}],
        [{"IpPermissions": []}],
    )
    node.read_owned_registry_rules.return_value = [{}]
    node.tofu.return_value = node.registry.tofu.return_value = ("", 0)
    events = []
    monkeypatch.setattr(verify.secrets, "token_hex", Mock(side_effect=["1", "2", "3", "4"]))

    def push(registry, marker):
        events.append("push:" + marker)
        return "registry/image@sha256:" + marker[-1] * 64

    def remote(component, commands, **kwargs):
        if "restart" in commands[0]:
            events.append("restart:" + ("k3s" if component is node else "registry"))
            return ""
        command = commands[0].split()
        action = command[2]
        events.append(action)
        result = RESULTS[action].copy()
        if action == "exercise":
            result["image_digest"] = command[3].split("@")[1]
        return json.dumps(result)

    monkeypatch.setattr(verify, "push_fixture", push)
    monkeypatch.setattr(verify, "remote", remote)
    verify.verify(node)
    assert events == [
        "ready",
        "push:test-run-1",
        "exercise",
        "restart:registry",
        "push:test-run-2",
        "exercise",
        "restart:k3s",
        "ready",
        "push:test-run-3",
        "exercise",
        "negative",
        "resources",
    ]
    assert journal.data["images"] == [
        {"stage": stage, "reference": "registry/image@sha256:" + str(i) * 64}
        for i, stage in enumerate(("initial", "registry-restart", "k3s-restart"), 1)
    ]
    assert journal.data["checks"] == [
        "k3s-ready",
        "k3s-exercise",
        "k3s-exercise",
        "k3s-ready",
        "k3s-exercise",
        "k3s-negative",
        "k3s-resources",
        "k3s-ansible-idempotent",
        "both-tofu-plans-empty",
    ]
