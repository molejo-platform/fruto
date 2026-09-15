"""Operate one minimal aws-fargate-k3s test environment."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from botocore.exceptions import ClientError

from .aws import AwsEnvironmentStore
from .environment import EnvironmentManager
from .model import (
    STAGES,
    CompositionConfig,
    ContractError,
    EnvironmentLocator,
    EnvironmentOperationError,
    decode_json,
)
from .stages import AwsStageActions
from .tofu import CompositionStack, EnvironmentState


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("action", choices=["setup", "advance", "status", "resume", "teardown"])
    result.add_argument("--config", type=Path)
    result.add_argument("--locator", type=Path)
    result.add_argument("--locator-out", type=Path)
    result.add_argument("--profile", required=True)
    result.add_argument("--confirm-environment")
    result.add_argument("--through", choices=STAGES)
    result.add_argument("--apply", action="store_true")
    return result


def run(args: argparse.Namespace) -> None:
    os.umask(0o077)
    mutating = args.action in {"setup", "advance", "resume", "teardown"}
    if mutating and not args.apply:
        raise EnvironmentOperationError("mutating commands require --apply")
    if args.action == "setup":
        if not args.config or not args.locator_out or args.locator or args.confirm_environment:
            raise EnvironmentOperationError("setup requires --config and --locator-out only")
        if args.locator_out.exists():
            raise EnvironmentOperationError("locator output already exists")
        args.locator_out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        config = CompositionConfig.from_json(args.config.read_text())
        EnvironmentState.check_version()
        store = AwsEnvironmentStore(
            args.profile, config.backend.records_region, config.aws.account_id
        )
        manager = _manager(store, args.profile)
        locator = manager.setup(
            config,
            lambda value: _write_locator(args.locator_out, value),
            args.through or "environment",
        )
        print(json.dumps(locator.to_dict(), indent=2))
        return
    if not args.locator or args.config or args.locator_out:
        raise EnvironmentOperationError(
            "command requires --locator without configuration overrides"
        )
    locator = EnvironmentLocator.from_dict(decode_json(args.locator.read_text()))
    store = AwsEnvironmentStore(args.profile, locator.records_region, locator.expected_account_id)
    manager = _manager(store, args.profile)
    if args.action == "advance":
        if not args.through or args.confirm_environment:
            raise EnvironmentOperationError("advance requires --through only")
        EnvironmentState.check_version()
        manager.advance(locator, args.through)
        return
    if args.action == "status":
        if args.confirm_environment or args.through:
            raise EnvironmentOperationError("status does not accept teardown confirmation")
        print(json.dumps(manager.status(locator), indent=2))
        return
    EnvironmentState.check_version()
    if args.action == "resume":
        if args.confirm_environment or args.through:
            raise EnvironmentOperationError("resume does not accept teardown confirmation")
        manager.resume(locator)
        return
    if args.through:
        raise EnvironmentOperationError("teardown does not accept --through")
    if args.confirm_environment != locator.environment_id:
        raise EnvironmentOperationError("teardown requires the exact environment confirmation")
    manager.teardown(locator)


def _manager(store: AwsEnvironmentStore, profile: str) -> EnvironmentManager:
    def state_factory(identity, backend, state_key):
        return EnvironmentState(
            profile,
            identity,
            backend["records_bucket"],
            backend["records_region"],
            backend["lock_table"],
            state_key,
        )

    def stage_factory(identity, backend, state_key, stage, values):
        return CompositionStack(
            profile,
            identity,
            backend["records_bucket"],
            backend["records_region"],
            backend["lock_table"],
            state_key,
            stage,
            values,
        )

    actions = AwsStageActions(profile, store.expected_account_id, store)
    return EnvironmentManager(
        store,
        state_factory,
        stage_factory=stage_factory,
        stage_actions=actions,
        operation_guard=_local_operation_guard,
        progress=_report_progress,
    )


def _report_progress(action: str, environment_id: str, phase: str) -> None:
    print(f"[{action} {environment_id}] {phase}", file=sys.stderr, flush=True)


@contextmanager
def _local_operation_guard(environment_id: str):
    directory = Path(__file__).resolve().parents[4] / ".local/aws-fargate-k3s" / environment_id
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "operation.lock").open("w") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise EnvironmentOperationError("another local process owns this environment") from exc
        yield


def _write_locator(path: Path, locator: EnvironmentLocator) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists():
        raise EnvironmentOperationError("locator output already exists")
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(locator.to_dict(), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def safe_error(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        return f"AWS {exc.operation_name}: {exc.response['Error']['Code']}"
    if isinstance(exc, (ContractError, EnvironmentOperationError)):
        return str(exc)
    return type(exc).__name__


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        run(parser().parse_args())
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            raise
        print("FAILED: " + safe_error(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
