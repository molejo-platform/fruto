"""Compose two concrete lab lifecycles; destruction is in dependency order."""

import argparse
import json
import os
import shutil
import signal
import sys
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from tools.testing.labs.registry.aws import AWS
from tools.testing.labs.registry.cli import safe_error
from tools.testing.labs.registry.local import Journal
from tools.testing.labs.registry.model import LabError
from tools.testing.labs.registry.provision import Provision
from tools.testing.labs.registry.verify import verify as verify_registry

from .cluster import Cluster
from .model import Config
from .verify import run_remote_check, verify


def cleanup(j, node, registry):
    j.phase("cleanup")
    # Keep the dependency available if a node still exists; down is retryable.
    try:
        node.down()
        registry.down()
    except Exception as exc:
        j.data["cleanup"] = "failed"
        j.data["cleanup_error"] = safe_error(exc)
        j.save()
        raise
    j.data["cleanup"] = "passed"
    j.phase("removed")


def run(args):
    os.umask(0o077)
    if args.action != "plan" and not args.apply:
        raise LabError("mutating commands require --apply")
    resume = args.action in ("verify", "down")
    if resume:
        if args.config:
            raise LabError("resume uses the recorded target, never configuration overrides")
        j = Journal(args.run_dir)
        config = Config(**j.data["config"])
    else:
        if not args.config:
            raise LabError("--config is required for a new run")
        config = Config(**json.loads(args.config.read_text()))
        config.validate()
        j = Journal(args.run_dir, asdict(config))
    config.validate()
    with ExitStack() as locks:
        locks.enter_context(j.lock())
        # Children are created lazily, so interrupted parent creation remains recoverable.
        children = []
        registry_config, node_config = config.registry_config(), config.node_config()
        for name, inputs, tags, parameter_root, record in [
            (
                "registry",
                registry_config,
                registry_config.tags,
                registry_config.parameter_root,
                asdict(registry_config),
            ),
            (
                "node",
                node_config.inputs,
                node_config.tags,
                node_config.parameter_root,
                node_config.record(),
            ),
        ]:
            directory = j.path / name
            child = Journal(directory) if directory.exists() else Journal(directory, record)
            if child.data["config"] != record:
                raise LabError("child configuration differs from parent ownership")
            locks.enter_context(child.lock())
            children.append(AWS(inputs, child, tags=tags, parameter_root=parameter_root))
        registry = Provision(children[0])
        node = Cluster(children[1], config, registry)
        registry.aws.target()
        node.aws.target()
        if args.action == "down":
            cleanup(j, node, registry)
            return
        for executable in [
            "aws",
            "tofu",
            "ansible-playbook",
            "session-manager-plugin",
            "skopeo",
            "go",
        ]:
            if not shutil.which(executable):
                raise LabError("missing dependency: " + executable)
        # The work deadline cannot consume the cleanup allowance.
        previous = signal.signal(
            signal.SIGALRM, lambda *_: (_ for _ in ()).throw(LabError("lab work deadline exceeded"))
        )
        signal.alarm(config.cycle_timeout)
        error = None
        try:
            if args.action in ("plan", "up", "cycle"):
                registry.aws.preflight()
                node.preflight()
                if args.action == "plan":
                    j.phase("preflight-passed")
                    return
                j.phase("registry-starting")
                registry.up()
                verify_registry(registry)
                j.phase("registry-verified")
                node.up()
                run_remote_check(node, "ready")
                j.phase("k3s-ready")
            if args.action in ("verify", "cycle"):
                verify(node)
                j.phase("verified")
        except BaseException as exc:  # noqa: BLE001 -- preserve cleanup on interruption
            error = exc
            j.data["failure"] = safe_error(exc)
            j.save()
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
            if args.action == "cycle" or (error and args.action == "up"):
                try:
                    cleanup(j, node, registry)
                except BaseException as exc:  # noqa: BLE001 -- preserve cleanup on interruption
                    error = error or exc
            j.data["result"] = "failed" if error else "passed"
            j.save()
        if error:
            raise error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "up", "verify", "down", "cycle"])
    parser.add_argument("--config", type=Path)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        run(parser.parse_args())
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            raise
        print("FAILED: " + safe_error(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
