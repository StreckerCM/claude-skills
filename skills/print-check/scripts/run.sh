#!/usr/bin/env bash
#
# Run print_check.py in its own virtual environment.
#
# The environment lives outside the skill directory, because the installer
# replaces the skill directory on every install:
#   Windows:     %LOCALAPPDATA%/print-check/venv
#   macOS/Linux: ${XDG_CACHE_HOME:-~/.cache}/print-check/venv
# Override with PRINT_CHECK_VENV. The first run creates it and installs
# requirements.txt, which needs internet access. Later runs reinstall only
# when requirements.txt changes.
#
# Usage: run.sh <files|folders|globs> [print_check.py options]

set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
requirements="${here}/requirements.txt"

if [ -n "${PRINT_CHECK_VENV:-}" ]; then
    venv="$PRINT_CHECK_VENV"
elif [ -n "${LOCALAPPDATA:-}" ]; then
    base="$LOCALAPPDATA"
    if command -v cygpath >/dev/null 2>&1; then
        base="$(cygpath -u "$LOCALAPPDATA")"
    fi
    venv="${base}/print-check/venv"
else
    venv="${XDG_CACHE_HOME:-$HOME/.cache}/print-check/venv"
fi

venv_python() {
    if [ -x "${venv}/Scripts/python.exe" ]; then
        echo "${venv}/Scripts/python.exe"
    elif [ -x "${venv}/bin/python" ]; then
        echo "${venv}/bin/python"
    fi
}

py="$(venv_python)"
if [ -z "$py" ]; then
    base_py=""
    for candidate in python3 python py; do
        if command -v "$candidate" >/dev/null 2>&1 &&
            "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
            base_py="$candidate"
            break
        fi
    done
    if [ -z "$base_py" ]; then
        echo "print-check: Python 3.9 or newer is required and was not found." >&2
        exit 3
    fi
    echo "print-check: creating virtual environment in ${venv}" >&2
    mkdir -p "$(dirname "$venv")"
    "$base_py" -m venv "$venv"
    py="$(venv_python)"
fi

stamp="${venv}/.requirements.sha256"
want="$("$py" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$requirements")"
have="$(cat "$stamp" 2>/dev/null || true)"
if [ "$want" != "$have" ]; then
    echo "print-check: installing requirements (first run or requirements changed)" >&2
    "$py" -m pip install --quiet --disable-pip-version-check -r "$requirements" >&2
    echo "$want" >"$stamp"
fi

exec "$py" "${here}/print_check.py" "$@"
