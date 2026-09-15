from argparse import Namespace

import pytest
from tools.testing.labs.aws_fargate_k3s.cli import _local_operation_guard, _report_progress, run
from tools.testing.labs.aws_fargate_k3s.model import EnvironmentOperationError


def test_mutating_command_without_apply_fails_before_reading_inputs():
    args = Namespace(
        action="setup",
        config=None,
        locator=None,
        locator_out=None,
        profile="unused",
        confirm_environment=None,
        through=None,
        apply=False,
    )

    with pytest.raises(EnvironmentOperationError, match="require --apply"):
        run(args)


def test_local_operation_guard_rejects_a_second_command():
    with (
        _local_operation_guard("zzzzz"),
        pytest.raises(EnvironmentOperationError, match="another local process"),
        _local_operation_guard("zzzzz"),
    ):
        pass


def test_progress_uses_stderr_and_keeps_stdout_available_for_json(capsys):
    _report_progress("setup", "aaaaa", "registry_apply_intent")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "[setup aaaaa] registry_apply_intent\n"
