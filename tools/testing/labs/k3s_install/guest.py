"""Bounded CLI execution on the guest; stdout contains only treated results."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import urllib.request
from pathlib import Path

if __package__:
    from .model import GUEST, KUBECONFIG, TIMEOUTS, install_command, require, validate_identity
else:
    from model import GUEST, KUBECONFIG, TIMEOUTS, install_command, require, validate_identity


def identity():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    token_request = urllib.request.Request(
        "http://169.254.169.254/latest/api/token",
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
    )
    with opener.open(token_request, timeout=5) as response:
        token = response.read().decode()
    request = urllib.request.Request(
        "http://169.254.169.254/latest/meta-data/instance-id",
        headers={"X-aws-ec2-metadata-token": token},
    )
    with opener.open(request, timeout=5) as response:
        instance = response.read().decode()

    def kubectl(*args):
        return subprocess.run(
            [
                "/usr/local/bin/k3s",
                "kubectl",
                "--kubeconfig",
                KUBECONFIG,
                "--context",
                "default",
                "--request-timeout=15s",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=25,
        ).stdout.strip()

    server = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
    require(server == "https://127.0.0.1:6443", "expected guest-local Kubernetes API")
    result = {
        "instance_id": instance,
        "context": "default",
        "uid": kubectl("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}"),
    }
    validate_identity(result)
    return result


def invoke(request):
    argv = install_command(request)
    require(identity() == request["target"], "target identity changed")
    for name, expected in request["files"].items():
        require(
            hashlib.sha256((Path(GUEST) / name).read_bytes()).hexdigest() == expected,
            "guest artifact checksum mismatch",
        )
    env = os.environ | {"KUBECONFIG": KUBECONFIG}
    timed_out = False
    # Logs never enter SSM stdout or the transport. The EC2 owns their lifetime.
    with (Path(GUEST) / (request["invocation"] + ".log")).open("xb") as log:
        process = subprocess.Popen(argv, env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            process.wait(timeout=TIMEOUTS[request["action"]])
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    return {
        "request": request,
        "argv": argv,
        "exit_code": process.returncode,
        "timed_out": timed_out,
    }


def main():
    os.umask(0o077)
    try:
        if sys.argv[1:] == ["identity"]:
            result = identity()
        else:
            require(len(sys.argv) == 2 and sys.argv[1] == "install", "invalid guest action")
            result = invoke(json.loads((Path(GUEST) / "request.json").read_text()))
        print(json.dumps(result, separators=(",", ":")))
        return 0
    except Exception as exc:  # noqa: BLE001 -- raw exceptions can contain remote output
        print("guest execution failed: " + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
