#!/usr/bin/env bash
set -eu
cd -- "$(dirname -- "$0")"

if [[ ! -x .venv/bin/python ]]; then
    python_cmd="${PYTHON:-python3}"
    "$python_cmd" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else "Python 3.10 or newer is required.")'
    "$python_cmd" -m venv .venv
fi
.venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else "Please recreate .venv with Python 3.10 or newer.")'
if ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    .venv/bin/python -m ensurepip --default-pip
fi
.venv/bin/python -m pip install -r requirements.txt
echo 'Setup complete. Run ./start.sh to start Lunaria.'
