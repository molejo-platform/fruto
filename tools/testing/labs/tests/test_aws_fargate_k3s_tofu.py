from subprocess import CompletedProcess

from tools.testing.labs.aws_fargate_k3s.tofu import EnvironmentState


def test_empty_backend_state_is_absent_before_first_apply():
    state = object.__new__(EnvironmentState)
    state._run = lambda *args, **kwargs: CompletedProcess(args, 0, "{}", "")

    assert state._state_or_none() is None
