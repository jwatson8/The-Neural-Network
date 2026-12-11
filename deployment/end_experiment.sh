#!/usr/bin/env bash
# End the running A/B experiment now, outside the deploy cycle. Run on the VM from
# the repository checkout:
#
#   sudo bash deployment/end_experiment.sh            # the one in deployment/experiment.json
#   sudo bash deployment/end_experiment.sh <name>     # a specific experiment
#
# Marks it completed and appends its final report. Later deploys keep it ended.
# With multiple declarations, pass the experiment name explicitly.
set -euo pipefail
cd "$(dirname "$0")/.."
exec 9>.deployment.lock
flock -n 9 || { echo 'Code deployment is running; try again when it finishes'; exit 1; }
# Use the exact image already running in production.
api_id=$(docker compose -p the-neural-network ps -q api)
[[ -n "$api_id" ]] || { echo 'API must be running'; exit 1; }
export DEPLOY_TAG=$(docker inspect --format '{{.Config.Image}}' "$api_id" | sed 's/^the-neural-network://')
name=${1:-$(python3 - <<'PY'
import json
import sys

with open("deployment/experiment.json") as file:
    spec = json.load(file)
declarations = spec.get("experiments", [spec])
if len(declarations) != 1 or not declarations[0].get("name"):
    sys.exit("Pass an experiment name unless exactly one experiment is declared")
print(declarations[0]["name"])
PY
)}
read -r -p "End experiment '$name' now? [y/N] " answer
[[ "$answer" == y || "$answer" == Y ]] || { echo 'Not ended'; exit 1; }
docker compose -p the-neural-network run --rm --no-deps -T --interactive=false \
  experiment-sync python -m src.experimentation.active end --name "$name" </dev/null
