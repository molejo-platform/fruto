#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PATH="$ROOT_DIR/.local/venvs/aws-lab/bin:$PATH"
PYTHON="$ROOT_DIR/.local/venvs/aws-lab/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  echo "Lab environment missing in $ROOT_DIR. Run the locked uv setup in tools/testing/labs/README.md." >&2
  exit 1
fi
exec "$PYTHON" -m tools.testing.labs.aws_fargate_k3s.cli "$@"
