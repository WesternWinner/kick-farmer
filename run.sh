#!/bin/bash
# Run in the foreground and open the dashboard. Ctrl+C to stop.
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || ./setup.sh
exec .venv/bin/python -m kickfarm run --open "$@"
