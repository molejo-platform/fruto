"""Characterize installation composition and the new remote trust boundary."""

import argparse
import copy
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from tools.testing.labs.k3s.model import Config
from tools.testing.labs.k3s_install import artifacts, cli, guest, model, remote
from tools.testing.labs.registry.aws import AWS
from tools.testing.labs.registry.local import ROOT, Journal
from tools.testing.labs.registry.model import LabError

CONFIG = json.loads((Path(__file__).parent / "fixtures/parent-config.json").read_text())
TARGET = {"instance_id": "i-123", "context": "default", "uid": "a" * 8 + "-" + "b" * 27}


def request():
    revision = "a" * 40
    return {
        "invocation": "b" * 32,
        "revision": revision,
        "version": model.version_for(revision),
        "action": "runtime",
        "target": TARGET.copy(),
        "storage_class": "",
        "files": {
            name: "c" * 64
            for name in ("molejoctl", "molejo-cluster.tgz", "molejo-control-plane.tgz")
        },
    }


def result(req, code=0, timeout=False):
    return {
        "request": copy.deepcopy(req),
        "argv": model.install_command(req),
        "exit_code": code,
        "timed_out": timeout,
    }


@pytest.fixture
def record(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    return cli.Record(tmp_path / ".local/run", Config(**CONFIG))


@pytest.fixture
def lifecycle(record, monkeypatch):
    events = []

    def event(name):
        return lambda *a: events.append(name)

    @contextmanager
    def components(_):
        yield Mock(), Mock()

    for name in ("prepare", "publish", "bundle", "clean"):
        monkeypatch.setattr(artifacts, name, event(name))
    monkeypatch.setattr(remote, "components", components)
    monkeypatch.setattr(remote, "prepare", event("transfer"))
    monkeypatch.setattr(remote, "install_once", event("install"))

    def lab(r, action):
        assert cli.Record(r.path).data["lab_intent"] is True
        events.append(action)

    monkeypatch.setattr(cli, "lab", lab)
    return record, events


def test_success_order_and_distinct_verdicts(lifecycle):
    record, events = lifecycle
    cli.cycle(record)
    assert events == ["prepare", "up", "publish", "bundle", "transfer", "install", "down", "clean"]
    saved = cli.Record(record.path).data
    assert saved["installation"] == saved["cleanup"] == saved["result"] == "passed"


@pytest.mark.parametrize("stage", ["prepare", "publish", "bundle", "transfer", "install"])
@pytest.mark.parametrize("failure", [LabError("primary"), KeyboardInterrupt()])
def test_failures_and_interruptions_cleanup_without_masking(lifecycle, monkeypatch, stage, failure):
    record, events = lifecycle
    owner, attribute = (
        (remote, {"transfer": "prepare", "install": "install_once"}[stage])
        if stage in {"transfer", "install"}
        else (artifacts, stage)
    )
    monkeypatch.setattr(owner, attribute, Mock(side_effect=failure))
    with pytest.raises(type(failure)) as error:
        cli.cycle(record)
    assert error.value is failure
    assert events[-1] == "clean"
    assert ("down" in events) == (stage != "prepare")
    saved = cli.Record(record.path).data
    assert saved["installation"] == "inconclusive"
    assert saved["result"] == "failed"
    assert saved["cleanup"] == "passed"


def test_failure_to_record_after_provision_does_not_skip_cleanup(lifecycle, monkeypatch):
    record, events = lifecycle
    save = record.save

    def fail_after_up():
        if "up" in events and "down" not in events:
            raise OSError("disk unavailable")
        save()

    monkeypatch.setattr(record, "save", fail_after_up)
    with pytest.raises(OSError):
        cli.cycle(record)
    assert events[-2:] == ["down", "clean"]
    assert cli.Record(record.path).data["result"] == "failed"


def test_primary_error_survives_failed_teardown_and_down_can_retry(lifecycle, monkeypatch):
    record, _events = lifecycle
    primary = LabError("install failed")
    monkeypatch.setattr(remote, "install_once", Mock(side_effect=primary))
    original = cli.lab

    def lab(r, action):
        if action == "down":
            raise LabError("cleanup failed")
        return original(r, action)

    monkeypatch.setattr(cli, "lab", lab)
    with pytest.raises(LabError) as error:
        cli.cycle(record)
    assert error.value is primary
    saved = cli.Record(record.path)
    assert saved.data["cleanup"] == "failed"
    monkeypatch.setattr(cli, "lab", original)
    assert cli.finish(saved) is None
    assert saved.data["cleanup"] == "passed" and saved.data["result"] == "failed"
    assert saved.data["failure"] == "install failed"


def test_recovery_reopens_real_record_in_another_process_without_command_id(record):
    record.data["lab_intent"] = True
    record.data["invocations"] = [{"request": request()}]
    record.save()
    # Emulate a controller that exits after remote acceptance but before saving CommandId.
    script = """
import sys
from pathlib import Path
from tools.testing.labs.k3s_install import cli
cli.ROOT = Path(sys.argv[1])
record = cli.Record(Path(sys.argv[2]))
events = []
cli.lab = lambda record, action: events.append(action)
cli.artifacts.clean = lambda record: events.append('local')
cli.artifacts.prepare = lambda *_: (_ for _ in ()).throw(AssertionError('build on down'))
cli.remote.install_once = lambda *_: (_ for _ in ()).throw(AssertionError('reinstall on down'))
with record.lock():
    assert cli.finish(record) is None
assert events == ['down', 'local']
assert record.data['installation'] == 'pending'
assert record.data['result'] == 'failed'
"""
    subprocess.run(
        [sys.executable, "-c", script, str(cli.ROOT), str(record.path)],
        env=os.environ | {"PYTHONPATH": str(ROOT)},
        check=True,
        timeout=30,
    )
    assert cli.Record(record.path).data["cleanup"] == "passed"


def test_existing_directory_concurrent_writer_and_foreign_images_rejected(record):
    with pytest.raises(FileExistsError):
        cli.Record(record.path, Config(**CONFIG))
    with (
        record.lock(),
        pytest.raises(LabError, match="another process"),
        cli.Record(record.path).lock(),
    ):
        pytest.fail("second lock accepted")
    record.data["local_images"] = ["foreign/image:keep"]
    record.save()
    with pytest.raises(LabError, match="recovery record"):
        cli.Record(record.path)


@pytest.mark.parametrize("override", ["config", "storage_class"])
def test_down_rejects_overrides_before_effects(record, override):
    args = argparse.Namespace(
        action="down", apply=True, run_dir=record.path, config=None, storage_class=None
    )
    setattr(args, override, "override")
    with pytest.raises(LabError, match="overrides"):
        cli.run(args)


def test_lab_parent_only_and_recovery_before_child_creation(record, monkeypatch):
    record.data["lab_intent"] = True
    record.save()
    calls = []

    def command(args, *unused):
        calls.append(args)
        j = Journal(record.path / "lab")
        assert j.data["config"] == record.data["config"]
        j.data["cleanup"] = "passed"
        j.save()

    monkeypatch.setattr(cli, "command", command)
    cli.lab(record, "down")
    cli.lab(record, "down")
    assert len(calls) == 2
    assert all(Path(args[0]).name == "k3s-lab.sh" and args[1] == "down" for args in calls)
    foreign = Journal(record.path / "lab")
    foreign.data["config"]["registry"]["aws_region"] = "another-region"
    foreign.save()
    with pytest.raises(LabError, match="ownership"):
        cli.lab(record, "down")
    assert len(calls) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("exit_code", True),
        ("exit_code", "0"),
        ("timed_out", 0),
        ("request", {}),
        ("argv", ["echo", "PASS"]),
        ("extra", True),
    ],
)
def test_invalid_remote_result_never_approves(field, value):
    req = request()
    response = result(req)
    response[field] = value
    with pytest.raises(ValueError):
        model.validate_result(req, response)


@pytest.mark.parametrize(
    "field,value",
    [
        ("invocation", "c" * 32),
        ("revision", "d" * 40),
        ("version", "0.0.0-other"),
        ("target", TARGET | {"instance_id": "i-456"}),
        ("files", {}),
        ("action", "control-plane"),
        ("storage_class", "other"),
    ],
)
def test_foreign_result_is_rejected(field, value):
    req = request()
    response = result(req)
    response["request"][field] = value
    with pytest.raises(ValueError):
        model.validate_result(req, response)


def test_exact_commands_and_failed_results_are_not_successful():
    req = request()
    assert model.install_command(req) == [
        model.GUEST + "/molejoctl",
        "platform",
        "runtime",
        "install",
        "--kube-context",
        "default",
        "--version",
        req["version"],
        "--chart-path",
        model.GUEST + "/molejo-cluster.tgz",
    ]
    req.update(action="control-plane", storage_class="local-path")
    assert model.install_command(req)[-2:] == ["--storage-class", "local-path"]
    for response in (result(req, 7), result(req, 0, True)):
        model.validate_result(req, response)
        assert not model.successful(response)


@pytest.fixture
def guest_files(tmp_path, monkeypatch):
    monkeypatch.setattr(guest, "GUEST", str(tmp_path))
    monkeypatch.setattr(guest, "identity", lambda: TARGET.copy())
    req = request()
    for name in req["files"]:
        (tmp_path / name).write_bytes(b"artifact")
        req["files"][name] = artifacts.checksum(tmp_path / name)
    return req


def test_guest_real_process_exit_and_no_logs_in_result(guest_files, monkeypatch):
    argv = [sys.executable, "-c", "print('SENSITIVE-LIKE-OUTPUT'); raise SystemExit(7)"]
    monkeypatch.setattr(guest, "install_command", lambda _: argv)
    response = guest.invoke(guest_files)
    assert response["exit_code"] == 7 and not response["timed_out"]
    assert "SENSITIVE-LIKE-OUTPUT" not in json.dumps(response["request"])
    assert "stdout" not in response and "stderr" not in response


def test_guest_timeout_terminates_real_process_group(guest_files, monkeypatch):
    monkeypatch.setattr(
        guest, "install_command", lambda _: [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    monkeypatch.setitem(guest.TIMEOUTS, "runtime", 0.05)
    response = guest.invoke(guest_files)
    assert response["timed_out"] and response["exit_code"] != 0


@pytest.mark.parametrize("mismatch", ["identity", "checksum"])
def test_guest_fences_identity_and_artifacts_before_process(guest_files, monkeypatch, mismatch):
    if mismatch == "identity":
        monkeypatch.setattr(guest, "identity", lambda: TARGET | {"uid": "different"})
    else:
        guest_files["files"]["molejoctl"] = "d" * 64
    popen = Mock()
    monkeypatch.setattr(guest.subprocess, "Popen", popen)
    with pytest.raises(ValueError):
        guest.invoke(guest_files)
    popen.assert_not_called()


@pytest.mark.parametrize("outcome", ["failed", "absent", "foreign"])
def test_remote_failure_stops_sequence_and_never_records_success(record, monkeypatch, outcome):
    req = request()
    record.data.update({key: req[key] for key in ("revision", "version", "files", "target")})
    (record.path / "scratch").mkdir()
    monkeypatch.setattr(remote, "transfer", lambda *a: None)

    def execute(r, node, action, invocation):
        if outcome == "absent":
            raise LabError("collection failed")
        response = result(invocation["request"], 9 if outcome == "failed" else 0)
        if outcome == "foreign":
            response["request"]["invocation"] = "e" * 32
        return response

    monkeypatch.setattr(remote, "execute", execute)
    with pytest.raises((ValueError, LabError)):
        remote.install_once(record, Mock())
    assert len(record.data["invocations"]) == 1
    assert record.data["installation"] != "passed"
    assert ("result" in record.data["invocations"][0]) == (outcome == "failed")


def test_transfer_uses_recorded_ssm_bucket_and_instance(record, monkeypatch):
    (record.path / "scratch").mkdir()
    node = Mock()
    node.c = Config(**CONFIG).node_config().inputs
    node.j.data = {"instance_ids": ["i-123"]}
    node.env = {}
    calls = []
    monkeypatch.setattr(remote, "command", lambda args, *a: calls.append(args))
    remote.transfer(record, node, {"molejoctl": record.path / "scratch/molejoctl"})
    inventory = json.loads((record.path / "scratch/transfer.json").read_text())
    host = inventory["all"]["hosts"]["node"]
    assert host["ansible_host"] == "i-123"
    assert host["ansible_aws_ssm_bucket_name"] == node.c.ansible_bucket
    assert host["ansible_aws_ssm_profile"] == node.c.aws_profile
    assert host["ansible_connection"] == "amazon.aws.aws_ssm"
    assert host["install_files"] == [
        {"source": str(record.path / "scratch/molejoctl"), "name": "molejoctl", "mode": "0700"}
    ]
    assert len(calls) == 1


def test_existing_transport_cleanup_covers_installation_and_preserves_foreign_objects():
    aws = AWS.__new__(AWS)
    aws.c = Mock(ansible_bucket="private-bucket")
    aws.j = Mock(data={"instance_ids": ["i-123"]})
    objects = {"i-123/cli", "i-123/request", "i-123/chart", "i-foreign/keep", "foreign/keep"}
    s3 = Mock()
    s3.get_paginator.return_value.paginate.side_effect = lambda **args: [
        {"Contents": [{"Key": key} for key in objects if key.startswith(args["Prefix"])]}
    ]
    s3.delete_object.side_effect = lambda **args: objects.remove(args["Key"])
    s3.list_objects_v2.side_effect = lambda **args: {
        "KeyCount": len([key for key in objects if key.startswith(args["Prefix"])])
    }
    aws.s3 = s3
    aws.clean_transport()
    assert objects == {"i-foreign/keep", "foreign/keep"}
    s3.list_objects_v2.side_effect = OSError("read unavailable")
    with pytest.raises(OSError):
        aws.clean_transport()


def test_local_cleanup_is_retryable_and_never_prunes_foreign_images(record, monkeypatch):
    tag = "molejo-k3s-install/platform-operator:" + CONFIG["registry"]["run_id"]
    record.data["local_images"] = [tag]
    record.save()
    calls = []

    def command(args, *unused):
        calls.append(args)
        if args[2] == "rm":
            return "", 0
        return ("image-id" if len(calls) == 1 else ""), 0

    monkeypatch.setattr(artifacts, "command", command)
    artifacts.clean(record)
    assert record.data["local_images"] == []
    assert calls[1] == ["docker", "image", "rm", tag]
    calls.clear()
    artifacts.clean(cli.Record(record.path))
    assert calls == []


@pytest.mark.parametrize("payload", ["", "null", "[]", "{}", "{broken"])
def test_missing_or_malformed_payload_is_not_an_install_result(payload):
    with pytest.raises(ValueError):
        model.validate_result(request(), json.loads(payload))


def test_snapshot_pins_build_source_when_working_checkout_changes(record, tmp_path, monkeypatch):
    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repository), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "--initial-branch=main")
    (repository / "source.txt").write_text("original revision")
    (repository / "run.sh").write_text("#!/bin/sh\nexit 0\n")
    (repository / "run.sh").chmod(0o755)
    git("add", "source.txt", "run.sh")
    git("-c", "user.name=Lab Test", "-c", "user.email=lab@example.test", "commit", "-m", "fixture")
    monkeypatch.setattr(artifacts, "ROOT", repository)
    (record.path / "scratch").mkdir()
    previous = os.umask(0o077)
    try:
        head, source = artifacts.snapshot(record)
        assert os.umask(0o077) == 0o077
    finally:
        os.umask(previous)
    assert source.stat().st_mode & 0o777 == 0o700
    assert (source / "source.txt").stat().st_mode & 0o777 == 0o644
    assert (source / "run.sh").stat().st_mode & 0o777 == 0o755
    assert head == git("rev-parse", "HEAD")
    (repository / "source.txt").write_text("user edit during AWS cycle")
    assert (source / "source.txt").read_text() == "original revision"
    assert artifacts.revision(source) == head
    diagnostic = record.path / "source-status.txt"
    with pytest.raises(LabError, match="clean checkout"):
        artifacts.revision(repository, diagnostic)
    assert "source.txt" in diagnostic.read_text()
    assert (repository / "source.txt").read_text() == "user edit during AWS cycle"


def test_snapshot_failure_restores_private_umask(record, monkeypatch):
    (record.path / "scratch").mkdir()
    monkeypatch.setattr(artifacts, "revision", lambda **kwargs: "a" * 40)
    monkeypatch.setattr(artifacts, "command", Mock(side_effect=LabError("clone failed")))
    previous = os.umask(0o077)
    try:
        with pytest.raises(LabError, match="clone failed"):
            artifacts.snapshot(record)
        assert os.umask(0o077) == 0o077
    finally:
        os.umask(previous)
