#!/bin/sh
# Runs the MapSync server. The first start installs what it needs.
cd "$(dirname "$0")" || exit 1
[ -x venv/bin/python ] || python3 -m venv venv || exit 1
venv/bin/python -m pip install -q --disable-pip-version-check -r server/requirements.txt ||
    echo "Could not install all packages. If MapSync does not start, check your internet connection and try again."
exec venv/bin/python server/server.py "$@"
