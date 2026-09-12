"""The disposable labs must run without a sibling checkout or inherited PYTHONPATH."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from tools.testing.labs.registry.local import ROOT


def test_isolated_checkout_entrypoints_and_assets(tmp_path):
    target = tmp_path / "checkout"
    source = ROOT / "tools/testing"
    destination = target / "tools/testing"
    shutil.copytree(
        source / "labs",
        destination / "labs",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".ruff_cache", ".terraform"),
    )
    env = {
        **os.environ,
        "PYTHONPATH": "",
        "PATH": str(Path(sys.executable).parent) + ":" + os.environ["PATH"],
        "UV_PROJECT_ENVIRONMENT": str(target / ".local/venvs/aws-lab"),
    }
    for name in ("registry-lab.sh", "k3s-lab.sh", "molejo-k3s-install.sh"):
        shutil.copy2(source / name, destination / name)
        missing = subprocess.run(
            [str(destination / name), "--help"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert missing.returncode == 1
        assert "Lab environment missing" in missing.stderr
        assert "README.md" in missing.stderr
    # Setup has already warmed uv's cache. Checks never download dependencies.
    subprocess.run(
        [
            "uv",
            "sync",
            "--project",
            str(destination / "labs"),
            "--locked",
            "--offline",
            "--no-python-downloads",
            "--python",
            sys.executable,
            "--group",
            "dev",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    for name in ("registry-lab.sh", "k3s-lab.sh", "molejo-k3s-install.sh"):
        result = subprocess.run(
            [str(destination / name), "--help"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "cycle" in result.stdout
    check = """
from tools.testing.labs.registry.local import ROOT
import sys
assert str(ROOT) == sys.argv[1]
for path in (
    'opentofu/aws-registry/main.tf', 'opentofu/aws-k3s/main.tf',
    'ansible/aws-registry-lab.yml', 'ansible/aws-k3s-lab.yml',
    'k3s/testdata/fixture.go', 'ansible.cfg',
):
    assert (ROOT / 'tools/testing/labs' / path).is_file(), path
"""
    subprocess.run(
        [str(target / ".local/venvs/aws-lab/bin/python"), "-c", check, str(target)],
        cwd=tmp_path,
        env={**env, "PYTHONPATH": str(target)},
        check=True,
        timeout=30,
    )
