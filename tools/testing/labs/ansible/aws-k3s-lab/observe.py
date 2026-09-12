"""Guest-side acceptance: bounded observations; never dump configs or credentials."""

import json
import subprocess
import sys
import time
from pathlib import Path


class CheckFailed(Exception):
    pass


def kubectl(*args, payload=None):
    result = subprocess.run(
        ["/usr/local/bin/k3s", "kubectl", "--request-timeout=15s", *args],
        input=json.dumps(payload) if payload is not None else None,
        check=False,
        capture_output=True,
        text=True,
        timeout=25,
    )
    if result.returncode:
        raise CheckFailed("Kubernetes observation or operation failed")
    return result.stdout.strip()


def read(*args):
    return json.loads(kubectl(*args, "-o", "json"))


def ready():
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            nodes = read("get", "nodes")["items"]
            deployments = read("get", "deployments", "-n", "kube-system")["items"]
            if (
                kubectl("get", "--raw=/readyz") == "ok"
                and len(nodes) == 1
                and condition(nodes[0], "Ready")
                and deployments
                and all(d["status"].get("availableReplicas", 0) >= 1 for d in deployments)
            ):
                return {"node_ready": True, "system_deployments_ready": True}
        except CheckFailed:
            # API startup is retried, but never interpreted as successful readiness.
            pass
        time.sleep(3)
    raise CheckFailed("K3s readiness deadline exceeded")


def condition(obj, name):
    return any(
        c["type"] == name and c["status"] == "True"
        for c in obj.get("status", {}).get("conditions", [])
    )


def pod_spec(image, args=None):
    container = {
        "name": "fixture",
        "image": image,
        "imagePullPolicy": "Always",
        "resources": {
            "requests": {"cpu": "10m", "memory": "16Mi"},
            "limits": {"cpu": "200m", "memory": "64Mi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
    }
    if args is not None:
        container["args"] = args
    else:
        container["readinessProbe"] = {
            "httpGet": {"path": "/", "port": 8080},
            "initialDelaySeconds": 1,
            "periodSeconds": 2,
        }
    return {
        "automountServiceAccountToken": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 65532,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [container],
    }


def apply(obj):
    kubectl("apply", "-f", "-", payload=obj)


def exercise(image, marker):
    # A unique manifest and layer prove this is not satisfied by an earlier cached image.
    result = subprocess.run(
        ["/usr/local/bin/k3s", "crictl", "images", "-o", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode:
        raise CheckFailed("containerd observation failed")
    digest = image.split("@")[1]
    if any(
        any(digest in ref for ref in item.get("repoDigests", []))
        for item in json.loads(result.stdout)["images"]
    ):
        raise CheckFailed("fixture digest already cached before the test")
    ns = "molejo-lab"
    apply(
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": ns,
                "labels": {"pod-security.kubernetes.io/enforce": "restricted"},
            },
        }
    )
    apply(
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "fixture", "namespace": ns},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": "fixture"}},
                "template": {"metadata": {"labels": {"app": "fixture"}}, "spec": pod_spec(image)},
            },
        }
    )
    apply(
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "fixture", "namespace": ns},
            "spec": {
                "type": "ClusterIP",
                "selector": {"app": "fixture"},
                "ports": [{"port": 80, "targetPort": 8080}],
            },
        }
    )
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        pods = read("get", "pods", "-n", ns, "-l", "app=fixture")["items"]
        matching = [p for p in pods if p["spec"]["containers"][0]["image"] == image]
        if any(
            condition(p, "Ready")
            and any(
                digest in s.get("imageID", "") for s in p["status"].get("containerStatuses", [])
            )
            for p in matching
        ):
            break
        time.sleep(3)
    else:
        raise CheckFailed("fixture pull or readiness deadline exceeded")
    job_name = "probe-" + digest[-12:]
    spec = pod_spec(image, ["check", "http://fixture.molejo-lab.svc.cluster.local", marker])
    spec["restartPolicy"] = "Never"
    apply(
        {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": job_name, "namespace": ns},
            "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 60, "template": {"spec": spec}},
        }
    )
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        job = read("get", "job", job_name, "-n", ns)
        if condition(job, "Failed"):
            raise CheckFailed("ClusterIP DNS or response verification failed")
        if condition(job, "Complete"):
            kubectl("delete", "job", job_name, "-n", ns, "--wait=false")
            return {
                "cold_pull": True,
                "pod_ready": True,
                "image_digest": digest,
                "clusterip_dns_content": True,
            }
        time.sleep(2)
    raise CheckFailed("ClusterIP verification deadline exceeded")


def negative(image):
    # Deliberately absent reference in the SAME registry, after a successful pull.
    ns = "molejo-lab"
    spec = pod_spec(image)
    spec["restartPolicy"] = "Never"
    apply(
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "missing-image", "namespace": ns},
            "spec": spec,
        }
    )
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            pod = read("get", "pod", "missing-image", "-n", ns)
            for status in pod.get("status", {}).get("containerStatuses", []):
                waiting = status.get("state", {}).get("waiting", {})
                if (
                    waiting.get("reason") in ("ErrImagePull", "ImagePullBackOff")
                    and "not found" in waiting.get("message", "").lower()
                ):
                    return {"missing_image_classified": True}
            time.sleep(2)
        raise CheckFailed("missing-image error was not positively observed")
    finally:
        kubectl("delete", "pod", "missing-image", "-n", ns, "--wait=false")


def resources():
    node = read("get", "nodes")["items"][0]
    if any(condition(node, c) for c in ["MemoryPressure", "DiskPressure", "PIDPressure"]):
        raise CheckFailed("node resource pressure detected")
    pods = read("get", "pods", "-A")["items"]
    for pod in pods:
        for status in pod.get("status", {}).get("containerStatuses", []):
            if any(
                status.get(s, {}).get("terminated", {}).get("reason") == "OOMKilled"
                for s in ["state", "lastState"]
            ):
                raise CheckFailed("container OOM detected")
    for name in ["registries.yaml", "k3s.yaml"]:
        if Path("/etc/rancher/k3s", name).stat().st_mode & 0o077:
            raise CheckFailed("sensitive K3s configuration permissions are too broad")
    return {"no_node_pressure_or_oom": True, "private_configuration_modes": True}


if __name__ == "__main__":
    try:
        action = sys.argv[1]
        functions = {
            "ready": ready,
            "exercise": exercise,
            "negative": negative,
            "resources": resources,
        }
        print(json.dumps(functions[action](*sys.argv[2:])))
    except Exception as exc:  # noqa: BLE001 -- sanitize remote diagnostics
        print(str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__, file=sys.stderr)
        sys.exit(1)
