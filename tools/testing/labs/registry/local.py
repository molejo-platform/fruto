"""Durable local journal and bounded subprocess effects."""

import fcntl
import json
import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from .model import LabError

ROOT = Path(__file__).resolve().parents[4]


def write_json(path, value):
    # Atomic replacement preserves the previous ledger if a write is interrupted.
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


class Journal:
    def __init__(self, directory, config=None):
        self.path = Path(directory).resolve()
        if config:
            self.path.mkdir(parents=True, mode=0o700, exist_ok=False)
            self.data = {
                "version": 1,
                "started_at": datetime.now(UTC).isoformat(),
                "config": asdict(config),
                "phase": "new",
                "checks": [],
                "parameters": [],
                "instance_ids": [],
                "volume_ids": [],
                "sg_ids": [],
                "cleanup": "pending",
            }
            self.save()
        else:
            self.data = json.loads((self.path / "report.json").read_text())
        if self.path.stat().st_mode & 0o077:
            raise LabError("run directory must have mode 0700")

    def save(self):
        self.data["updated_at"] = datetime.now(UTC).isoformat()
        write_json(self.path / "report.json", self.data)

    def phase(self, name):
        self.data["phase"] = name
        self.save()
        print(f"phase: {name}", flush=True)

    def check(self, name):
        self.data["checks"].append(name)
        self.save()
        print(f"PASS {name}", flush=True)

    @contextmanager
    def lock(self):
        with (self.path / "lock").open("w") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LabError("another process owns this run") from exc
            yield


def environment(config, run):
    cache = ROOT / ".local/cache/tofu"
    cache.mkdir(parents=True, exist_ok=True)
    # Do not inherit keys from the developer's shell: use the selected profile.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AWS_", "TF_", "TOFU_", "ANSIBLE_"))
    }
    env.update(
        TF_PLUGIN_CACHE_DIR=str(cache),
        AWS_PROFILE=config.aws_profile,
        AWS_REGION=config.aws_region,
        AWS_DEFAULT_REGION=config.aws_region,
        AWS_PAGER="",
        AWS_SDK_LOAD_CONFIG="1",
        ANSIBLE_NOCOLOR="1",
        ANSIBLE_COLLECTIONS_PATH=str(ROOT / ".local/ansible-collections"),
        ANSIBLE_CONFIG=str(ROOT / "tools/testing/labs/ansible.cfg"),
        ANSIBLE_LOCAL_TEMP=str(run / "ansible-tmp"),
    )
    return env


def collect(process, timeout, input_bytes, show_tasks):
    """Drain both pipes, bound memory, and expose only static Ansible task names."""
    if input_bytes:
        process.stdin.write(input_bytes)
    process.stdin.close()
    streams = {process.stdout: bytearray(), process.stderr: bytearray()}
    line_buffer = b""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        for stream in streams:
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(process.args, timeout)
            for key, _ in selector.select(timeout=1):
                data = os.read(key.fileobj.fileno(), 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                streams[key.fileobj].extend(data)
                if sum(len(value) for value in streams.values()) > 2 * 1024 * 1024:
                    raise LabError("subprocess output exceeded the 2 MiB limit")
                if show_tasks and key.fileobj == process.stdout:
                    line_buffer += data
                    lines = line_buffer.split(b"\n")
                    line_buffer = lines.pop()
                    for line in lines:
                        match = re.match(rb"TASK \[([a-zA-Z0-9 /_-]+)\]", line)
                        if match:
                            print("ansible: " + match[1].decode(), flush=True)
    process.wait(timeout=max(1, deadline - time.monotonic()))
    return bytes(streams[process.stdout]), bytes(streams[process.stderr])


def command(args, env, timeout=900, cwd=None, input_bytes=None, allowed=(0,)):
    # Command output may contain tokens (SSM/S3); never stream or persist it.
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, _err = collect(process, timeout, input_bytes, Path(args[0]).name == "ansible-playbook")
    except BaseException:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        raise
    if process.returncode not in allowed:
        # Print only a tool name and exit code, never its potentially secret payload.
        name = Path(args[0]).name
        suffix = ""
        if name == "ansible-playbook":
            tasks = re.findall(r"TASK \[([a-zA-Z0-9 /_-]+)\]", out.decode(errors="replace"))
            if tasks:
                suffix = "; task: " + tasks[-1]
            # Only allowlisted diagnostic categories, never arbitrary message values.
            raw = out + _err
            categories = (
                b"A worker was found in a dead state",
                b"No package",
                b"Failed to connect",
                b"No module named",
                b"requires a minimum",
                b"Could not match",
                b"Syntax Error",
                b"No such file",
                b"Failed to create temporary",
                b"couldn't resolve",
            )
            suffix += " " + ", ".join(x.decode() for x in categories if x in raw)
        raise LabError(f"{name} failed (exit {process.returncode})" + suffix)
    return out.decode(), process.returncode
