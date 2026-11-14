#!/usr/bin/env bash
# Dev venv for CyberBrain.
# The repo lives on a CIFS mount (/mnt/pc-dev) where symlinks are blocked,
# so a CPython venv CANNOT be created inside the repo (venv needs a lib64
# symlink). Create the venv outside the repo instead.
set -euo pipefail
VENV_DIR="${CYBERBRAIN_VENV:-$HOME/.venvs/cyberbrain}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install -e "$REPO_DIR[dev]"
"$VENV_DIR/bin/python" -c "import pydantic_settings, pytest; print('dev venv ready:', '$VENV_DIR')"
echo "Activate: source $VENV_DIR/bin/activate"
echo "Run tests: $VENV_DIR/bin/pytest"
