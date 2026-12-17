#!/usr/bin/env bash
# Runs the whole app on your machine: no AWS account needed.
#   ./scripts/run_local.sh          -> http://localhost:8000
# The API and the frontend are served by the same process. Jobs run on a background
# thread and are kept in memory; the Step Functions pipeline is the same code run in-process.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --quiet -r requirements-dev.txt

# Rule parsing: the Strands agent needs AWS credentials + Bedrock model access. Without them the
# built-in parser answers. Force it off here so a local demo is fast and predictable;
# run with SEATING_AGENT=auto ./scripts/run_local.sh to try the agent.
export SEATING_AGENT="${SEATING_AGENT:-off}"
cd backend
exec python -m uvicorn seating.local:app --host 127.0.0.1 --port "${PORT:-8000}"
