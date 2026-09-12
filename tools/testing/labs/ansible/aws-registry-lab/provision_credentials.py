"""Runs on the guest at provisioning time; never print password or bcrypt hash."""

import os
import subprocess
import sys
from pathlib import Path

import boto3


def main():
    region, prefix = sys.argv[1:]
    client = boto3.client("ssm", region_name=region)
    username = client.get_parameter(Name=prefix + "/username")["Parameter"]["Value"]
    password = client.get_parameter(Name=prefix + "/password", WithDecryption=True)["Parameter"][
        "Value"
    ]
    path = Path("/etc/molejo-registry/htpasswd")
    secret_input = (password + "\n").encode()
    if path.exists():
        check = subprocess.run(
            ["htpasswd", "-vi", str(path), username],
            input=secret_input,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if check.returncode == 0:
            print("unchanged")
            return
    result = subprocess.run(
        ["htpasswd", "-niB", username],
        input=secret_input,
        capture_output=True,
        check=True,
        timeout=10,
    )
    os.umask(0o077)
    temporary = path.with_suffix(".new")
    temporary.write_bytes(result.stdout)
    os.replace(temporary, path)
    print("changed")


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 -- do not expose SDK/credential subprocess payloads
        print("credential provisioning failed; check scoped instance permissions", file=sys.stderr)
        sys.exit(1)
