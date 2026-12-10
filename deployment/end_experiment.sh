#!/usr/bin/env bash
# End the running A/B experiment now, outside the deploy cycle. Run on the VM from
# the repository checkout:
#
#   sudo bash deployment/end_experiment.sh            # the one in deployment/experiment.json
#   sudo bash deployment/end_experiment.sh <name>     # a specific experiment
#
# Marks it completed (no final report; run report_cli later if wanted). The API serves Control from the
# next request; no restart. Later deploys keep it ended. To start a new experiment,
# declare a new name in deployment/experiment.json and deploy.
set -euo pipefail
cd "$(dirname "$0")/.."
exec 9>.deployment.lock
flock -n 9 || { echo 'Code deployment is running; try again when it finishes'; exit 1; }
# Use the exact image already running in production.
api_id=$(docker compose -p the-neural-network ps -q api)
[[ -n "$api_id" ]] || { echo 'API must be running'; exit 1; }
export DEPLOY_TAG=$(docker inspect --format '{{.Config.Image}}' "$api_id" | sed 's/^the-neural-network://')
args=(end)
[[ $# -ge 1 ]] && args+=(--name "$1")
name=${1:-$(python3 -c 'import json; print(json.load(open("deployment/experiment.json"))["name"])')}
read -r -p "End experiment '$name' now? [y/N] " answer
[[ "$answer" == y || "$answer" == Y ]] || { echo 'Not ended'; exit 1; }
docker compose -p the-neural-network run --rm --no-deps -T --interactive=false \
  experiment-sync python -m src.experimentation.active "${args[@]}" </dev/null
