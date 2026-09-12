"""Run only on the K3s guest; never emit credentials to SSM or Ansible."""

import json
import os
import sys
from pathlib import Path

import boto3


def reconcile(region, parameter_root, endpoint, destination):
    ssm = boto3.client("ssm", region_name=region)
    username = ssm.get_parameter(Name=parameter_root + "/username")["Parameter"]["Value"]
    password = ssm.get_parameter(Name=parameter_root + "/password", WithDecryption=True)[
        "Parameter"
    ]["Value"]
    # JSON is valid YAML. Encoding avoids YAML injection from credential values.
    content = (
        json.dumps(
            {
                "configs": {
                    endpoint: {
                        "auth": {"username": username, "password": password},
                        "tls": {"ca_file": "/etc/rancher/k3s/registry-ca.crt"},
                    }
                }
            },
            sort_keys=True,
        )
        + "\n"
    )
    path = Path(destination)
    if path.exists() and path.read_text() == content:
        path.chmod(0o600)
        return False
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return True


if __name__ == "__main__":
    os.umask(0o077)
    try:
        changed = reconcile(*sys.argv[1:], "/etc/rancher/k3s/registries.yaml")
    except Exception:  # noqa: BLE001 -- never expose credential SDK payloads
        print("Registry credential provisioning failed", file=sys.stderr)
        sys.exit(1)
    print("changed" if changed else "unchanged")
