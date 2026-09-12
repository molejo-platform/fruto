"""Pure private invocation contract, also copied to the guest. No product checks."""

import re

IMAGES = {
    "platform-operator": "services/platform-operator/Dockerfile",
    "cluster-agent": "services/cluster-agent/Dockerfile",
    "control-plane-api": "services/control-plane-api/Dockerfile",
    "console-web": "apps/console-web/Dockerfile",
}
CHARTS = {"runtime": "molejo-cluster", "control-plane": "molejo-control-plane"}
TIMEOUTS = {"runtime": 300, "control-plane": 1200}
GUEST = "/var/lib/molejo-install-lab"
KUBECONFIG = "/etc/rancher/k3s/k3s.yaml"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def version_for(revision):
    require(matches(r"[a-f0-9]{40}", revision), "invalid revision")
    return "0.0.0-k3s." + revision[:12]


def validate_identity(identity):
    require(
        isinstance(identity, dict) and set(identity) == {"instance_id", "context", "uid"},
        "invalid target fields",
    )
    require(matches(r"i-[a-f0-9]+", identity["instance_id"]), "invalid instance")
    require(identity["context"] == "default", "unexpected K3s context")
    require(matches(r"[a-f0-9-]{36}", identity["uid"]), "invalid cluster UID")


def validate_request(request):
    require(
        isinstance(request, dict)
        and set(request)
        == {"invocation", "revision", "version", "action", "target", "files", "storage_class"},
        "invalid invocation fields",
    )
    require(matches(r"[a-f0-9]{32}", request["invocation"]), "invalid invocation ID")
    require(request["version"] == version_for(request["revision"]), "version differs from revision")
    require(request["action"] in CHARTS, "invalid install action")
    validate_identity(request["target"])
    require(
        isinstance(request["storage_class"], str)
        and (
            not request["storage_class"]
            or matches(r"[a-z0-9][a-z0-9.-]{0,252}", request["storage_class"])
        ),
        "invalid StorageClass",
    )
    expected = {"molejoctl", *(name + ".tgz" for name in CHARTS.values())}
    require(
        isinstance(request["files"], dict) and set(request["files"]) == expected,
        "invalid artifact set",
    )
    require(
        all(matches(r"[a-f0-9]{64}", value) for value in request["files"].values()),
        "invalid artifact checksum",
    )


def install_command(request):
    validate_request(request)
    action = request["action"]
    argv = [
        GUEST + "/molejoctl",
        "platform",
        action,
        "install",
        "--kube-context",
        request["target"]["context"],
        "--version",
        request["version"],
        "--chart-path",
        GUEST + "/" + CHARTS[action] + ".tgz",
    ]
    if action == "control-plane" and request["storage_class"]:
        argv += ["--storage-class", request["storage_class"]]
    return argv


def validate_result(request, result):
    validate_request(request)
    require(
        isinstance(result, dict) and set(result) == {"request", "argv", "exit_code", "timed_out"},
        "invalid remote result fields",
    )
    require(
        result["request"] == request and result["argv"] == install_command(request),
        "remote result belongs to another invocation",
    )
    require(
        type(result["exit_code"]) is int and -255 <= result["exit_code"] <= 255, "invalid exit code"
    )
    require(type(result["timed_out"]) is bool, "invalid timeout result")


def successful(result):
    return result["exit_code"] == 0 and not result["timed_out"]
