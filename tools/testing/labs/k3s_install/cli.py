"""Install a local revision on a disposable K3s lab; recover cleanup with down."""

import argparse
import json
import os
import signal
import sys
from dataclasses import asdict
from pathlib import Path

from tools.testing.labs.k3s.model import Config
from tools.testing.labs.registry.cli import safe_error
from tools.testing.labs.registry.local import ROOT, Journal, command, environment, write_json
from tools.testing.labs.registry.model import LabError

from . import artifacts, remote
from .model import IMAGES, matches


class Record:
    lock = Journal.lock

    def __init__(self, path, config=None, storage_class=""):
        self.path = path.resolve()
        if (
            not self.path.is_relative_to((ROOT / ".local").resolve())
            or self.path == ROOT / ".local"
        ):
            raise LabError("installation runs must be private children of this checkout's .local")
        if config is not None:
            config.validate()
            self.path.mkdir(mode=0o700, parents=True, exist_ok=False)
            self.data = {
                "version_schema": 1,
                "config": asdict(config),
                "lab": "lab",
                "storage_class": storage_class,
                "phase": "new",
                "lab_intent": False,
                "local_images": [],
                "images": {},
                "invocations": [],
                "installation": "pending",
                "cleanup": "pending",
                "failure": None,
            }
            self.save()
        else:
            self.data = json.loads((self.path / "installation.json").read_text())
        if self.path.stat().st_mode & 0o077:
            raise LabError("installation directory must have mode 0700")
        if (self.path / "installation.json").stat().st_mode & 0o077:
            raise LabError("installation record must have mode 0600")
        Config(**self.data["config"]).validate()
        run_id = self.data["config"]["registry"]["run_id"]
        allowed = {f"molejo-k3s-install/{name}:{run_id}" for name in IMAGES}
        if (
            self.data["version_schema"] != 1
            or self.data["lab"] != "lab"
            or type(self.data["lab_intent"]) is not bool
            or not isinstance(self.data["local_images"], list)
            or any(tag not in allowed for tag in self.data["local_images"])
        ):
            raise LabError("invalid installation recovery record")

    def save(self):
        write_json(self.path / "installation.json", self.data)

    def phase(self, phase):
        self.data["phase"] = phase
        self.save()
        print("installation: " + phase, flush=True)


def lab(record, action):
    path = record.path / "lab"
    config = Config(**record.data["config"])
    if path.exists():
        if path.is_symlink() or Journal(path).data["config"] != record.data["config"]:
            raise LabError("lab ownership differs from installation record")
    elif action == "down":
        # The controller may have stopped before up created its journal. The
        # recorded config lets the existing parent down discover owned resources.
        Journal(path, record.data["config"])
    args = [str(ROOT / "tools/testing/k3s-lab.sh"), action, "--apply", "--run-dir", str(path)]
    if action == "up":
        inputs = record.path / "scratch/lab-config.json"
        write_json(inputs, record.data["config"])
        args += ["--config", str(inputs)]
    # The parent owns bounded cleanup stages; do not spend its allowance on work.
    command(args, environment(config.registry_config(), record.path), 21600)
    if action == "down" and Journal(path).data["cleanup"] != "passed":
        raise LabError("parent lab cleanup is not confirmed")


def finish(record, error=None):
    """Keep the first failure; no recording/collection error may skip teardown."""
    if error is not None:
        record.data["failure"] = record.data["failure"] or safe_error(error)
    cleanup_errors = []
    for label, effect in [
        ("lab", lambda: lab(record, "down") if record.data["lab_intent"] else None),
        ("local", lambda: artifacts.clean(record)),
    ]:
        try:
            effect()
        except BaseException as exc:  # noqa: BLE001 -- independent cleanup still runs
            cleanup_errors.append(label + ": " + safe_error(exc))
            error = error or exc
    record.data["cleanup"] = "failed" if cleanup_errors else "passed"
    record.data["cleanup_errors"] = cleanup_errors
    record.data["result"] = (
        "passed"
        if (record.data["installation"] == "passed" and not record.data["failure"] and not error)
        else "failed"
    )
    try:
        record.save()
    except BaseException as exc:  # noqa: BLE001 -- preserve the original failure
        error = error or exc
    return error


def cycle(record):
    error = None
    previous = signal.signal(
        signal.SIGALRM,
        lambda *_: (_ for _ in ()).throw(LabError("installation work deadline exceeded")),
    )
    signal.alarm(7200)
    try:
        record.phase("preparing")
        artifacts.prepare(record)
        record.data["lab_intent"] = True
        record.phase("creating-lab")
        lab(record, "up")
        with remote.components(record) as (registry, node):
            record.phase("publishing")
            artifacts.publish(record, registry)
            artifacts.bundle(record)
            record.phase("transferring")
            remote.prepare(record, node)
            record.phase("installing")
            remote.install_once(record, node)
            record.data["installation"] = "passed"
            record.phase("installed")
    except BaseException as exc:  # noqa: BLE001 -- include interruption, then teardown
        error = exc
        if record.data["installation"] != "failed":
            record.data["installation"] = "inconclusive"
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        error = finish(record, error)
    if error:
        raise error


def run(args):
    os.umask(0o077)
    if not args.apply:
        raise LabError("mutating commands require --apply")
    if args.action == "down":
        if args.config or args.storage_class is not None:
            raise LabError("down uses recorded inputs; overrides are forbidden")
        record = Record(args.run_dir)
        with record.lock():
            error = finish(record)
        if error:
            raise error
    else:
        if not args.config:
            raise LabError("cycle requires --config")
        storage = args.storage_class or ""
        if storage and not matches(r"[a-z0-9][a-z0-9.-]{0,252}", storage):
            raise LabError("invalid StorageClass")
        config = Config(**json.loads(args.config.read_text()))
        record = Record(args.run_dir, config, storage)
        with record.lock():
            cycle(record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["cycle", "down"])
    parser.add_argument("--config", type=Path)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--storage-class")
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
