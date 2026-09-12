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
        source / "labs", destination / "labs",
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".ruff_cache", ".terraform"),
    )
    for name in ("registry-lab.sh", "k3s-lab.sh"):
        shutil.copy2(source / name, destination / name)
        env = {**os.environ, "PYTHONPATH": "", "PATH": str(Path(sys.executable).parent) + ":" + os.environ["PATH"]}
        result = subprocess.run(
            [str(destination / name), "--help"], cwd=tmp_path, env=env,
            capture_output=True, text=True, timeout=30, check=False,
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
        [sys.executable, "-c", check, str(target)], cwd=tmp_path,
        env={**env, "PYTHONPATH": str(target)}, check=True, timeout=30,
    )
