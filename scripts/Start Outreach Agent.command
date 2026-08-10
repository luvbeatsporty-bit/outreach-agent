#!/bin/zsh
# Double-click this file in Finder to start the local, test-only Web App.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m app web
