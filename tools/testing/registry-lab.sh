#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"
export PATH="$ROOT_DIR/.local/venvs/aws-lab/bin:$PATH"
export ANSIBLE_COLLECTIONS_PATH="$ROOT_DIR/.local/ansible-collections"
exec python3 -m tools.testing.labs.registry.cli "$@"
