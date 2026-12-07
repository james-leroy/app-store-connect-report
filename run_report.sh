#!/usr/bin/env bash
# run_report.sh -- set up a local virtualenv and run asc_report.py.
#
# Usage:   ./run_report.sh                 HTML report into output/ (open output/latest.html)
#          ./run_report.sh --text          plain text report in the terminal
#          ./run_report.sh [options]       all other asc_report.py options pass through
#          e.g. ./run_report.sh --bundle-id com.example.app --no-reviews
#
#          --html is added unless one of --html, --json, --out, --selftest, --help, -h or
#          --text is given. --text is wrapper-only and is never passed to asc_report.py.
#
# Steps:   creates <script dir>/.venv if missing, installs requirements.txt only when its
#          sha256 changed (stamp: .venv/.requirements.stamp), then execs asc_report.py with
#          the arguments. The report's exit code is this script's exit code.
#          Setup messages go to stderr, so --json output on stdout stays clean.
#
# Env:     PYTHON   interpreter used to create the venv (default: python3, needs 3.9+)
#
# Exit 2 on setup problems (interpreter missing or too old; asc_report.py also exits 2 on
# missing or invalid credentials).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"
REQ_FILE="$SCRIPT_DIR/requirements.txt"
STAMP_FILE="$VENV_DIR/.requirements.stamp"
PYTHON="${PYTHON:-python3}"

die() {
  echo "run_report.sh: $*" >&2
  exit 2
}

# Interpreter must exist and be Python 3.9+.
command -v "$PYTHON" >/dev/null 2>&1 || die "Python interpreter not found: $PYTHON (set PYTHON=/path/to/python3)"
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1 \
  || die "Python 3.9 or newer is required: $PYTHON"

# Credentials are resolved by asc_report.py itself (environment, then .env next to it).

[ -f "$REQ_FILE" ] || die "requirements.txt not found next to this script"

if [ ! -x "$VENV_DIR/bin/python" ]; then
  echo "Creating virtualenv in $VENV_DIR" >&2
  "$PYTHON" -m venv "$VENV_DIR" >&2
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

req_hash="$(shasum -a 256 "$REQ_FILE" | cut -d' ' -f1)"
if [ ! -f "$STAMP_FILE" ] || [ "$(cat "$STAMP_FILE")" != "$req_hash" ]; then
  echo "Installing dependencies from requirements.txt" >&2
  python -m pip install -q --disable-pip-version-check -r "$REQ_FILE" >&2
  echo "$req_hash" > "$STAMP_FILE"
fi

# The python.org framework Python ships no CA bundle; point TLS at certifi's unless already set.
if [ -z "${SSL_CERT_FILE:-}" ]; then
  SSL_CERT_FILE="$(python -c 'import certifi; print(certifi.where())')"
  export SSL_CERT_FILE
fi

# Build the argument list: drop the wrapper-only --text and default to --html when no output
# mode was chosen. Arguments are only compared literally; values are passed through untouched.
args=()
add_html=1
for arg in "$@"; do
  case "$arg" in
    --text)
      add_html=0
      ;;
    --html | --html=* | --json | --out | --out=* | --selftest | --help | -h)
      add_html=0
      args+=("$arg")
      ;;
    *)
      args+=("$arg")
      ;;
  esac
done
if [ "$add_html" -eq 1 ]; then
  args+=(--html)
fi

exec python "$SCRIPT_DIR/asc_report.py" ${args[@]+"${args[@]}"}
