"""Explicit lifecycle CLI. A failed cycle still attempts all owned cleanup."""

import argparse
import json
import os
import shutil
import signal
import sys
from dataclasses import MISSING, asdict, fields
from importlib.metadata import version
from pathlib import Path

from botocore.exceptions import ClientError

from .aws import AWS
from .local import ROOT, Journal, command
from .model import Config, LabError
from .provision import Provision
from .verify import verify


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("action", choices=["plan", "up", "verify", "down", "cycle"])
    result.add_argument("--config", type=Path, help="non-secret JSON inputs for a new run")
    result.add_argument("--run-dir", required=True, type=Path)
    result.add_argument("--apply", action="store_true", help="authorize mutations")
    for field in fields(Config):
        result.add_argument(
            "--" + field.name.replace("_", "-"),
            type=int if field.name in {"disk_gib", "local_port", "timeout"} else str,
        )
    return result


def run(args):
    os.umask(0o077)
    if args.action != "plan" and not args.apply:
        raise LabError("mutating commands require --apply (verify pushes an image)")
    if args.action in {"down", "verify"}:
        j = Journal(args.run_dir)
        c = Config(**j.data["config"])
        if args.config or any(getattr(args, f.name) is not None for f in fields(Config)):
            raise LabError("resume uses recorded inputs; do not override its target")
    else:
        values = json.loads(args.config.read_text()) if args.config else {}
        values.update(
            {
                f.name: getattr(args, f.name)
                for f in fields(Config)
                if getattr(args, f.name) is not None
            }
        )
        expected = {f.name for f in fields(Config)}
        missing = [f.name for f in fields(Config) if f.default is MISSING and f.name not in values]
        if missing:
            raise LabError("missing required inputs: " + ", ".join(missing))
        if set(values) - expected:
            raise LabError("configuration contains unknown fields")
        c = Config(**values)
        c.validate()
        j = Journal(args.run_dir, asdict(c))
    c.validate()
    with j.lock():
        aws = AWS(c, j, tags=c.tags, parameter_root=c.parameter_root)
        aws.target()
        p = Provision(aws)
        if args.action == "down":
            p.down()
            return
        for executable in ("aws", "tofu", "ansible-playbook", "session-manager-plugin", "skopeo"):
            if not shutil.which(executable):
                raise LabError(f"missing dependency: {executable}")
        installed = version("ansible-core")
        collection = (
            ROOT / ".local/ansible-collections/ansible_collections/amazon/aws/MANIFEST.json"
        )
        if installed != "2.20.9" or not collection.exists():
            raise LabError(
                "install the pinned Ansible requirements and collection before provisioning"
            )
        collection_version = json.loads(collection.read_text())["collection_info"]["version"]
        if collection_version != "11.3.0":
            raise LabError("install the tested amazon.aws 11.3.0 collection before provisioning")
        j.data["versions"] = {
            "ansible_core": installed,
            "amazon_aws": collection_version,
            "boto3": version("boto3"),
        }
        j.save()
        j.check("local-dependencies")
        if args.action == "plan":
            aws.preflight()
            p.prepare()
            p.tofu("plan", "-input=false", "-out=preview.plan")
            raw, _ = command(
                ["tofu", "show", "-json", "preview.plan"], p.env, c.timeout, cwd=p.stack
            )
            changes = [
                {"address": item["address"], "actions": item["change"]["actions"]}
                for item in json.loads(raw).get("resource_changes", [])
            ]
            j.data["planned_changes"] = changes
            print(json.dumps(changes, indent=2))
            j.phase("planned")
            return
        error = None
        try:
            if args.action in {"up", "cycle"}:
                p.up()
            if args.action in {"verify", "cycle"}:
                verify(p)
        except BaseException as exc:  # noqa: BLE001 -- cleanup must also run on interruption
            error = exc
            j.data["failure"] = safe_error(exc)
            j.save()
        finally:
            if args.action == "cycle" or (error and args.action == "up"):
                try:
                    p.down()
                except BaseException as exc:  # noqa: BLE001 -- cleanup must also run on interruption
                    error = error or exc
            j.data["result"] = "failed" if error else "passed"
            j.save()
        if error:
            raise error


def safe_error(exc):
    if isinstance(exc, ClientError):
        return f"AWS {exc.operation_name}: {exc.response['Error']['Code']}"
    if isinstance(exc, LabError):
        return str(exc)
    return type(exc).__name__


def main():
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
