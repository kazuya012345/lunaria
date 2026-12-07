#!/usr/bin/env bash
set -eu
cd -- "$(dirname -- "$0")"
if [[ ! -x .venv/bin/python ]]; then
    echo 'Run ./setup.sh first to install Lunaria.' >&2
    exit 1
fi
exec .venv/bin/python app.py "$@"
