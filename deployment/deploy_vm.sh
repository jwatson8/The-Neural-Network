#!/usr/bin/env bash
# Invoked via SSH after CI has checked this exact main commit.
set -euo pipefail
deployment_complete=false
# An early EOF while bash reads this script over SSH must not look successful.
trap 'rc=$?; if [[ "$deployment_complete" != true && "$rc" == 0 ]]; then echo "Deployment ended before verification" >&2; exit 1; fi' EXIT
sha=${1:?Supply the tested 40-character main commit SHA}
live=${2:-true}
[[ "$sha" =~ ^[a-f0-9]{40}$ ]] || { echo 'Invalid commit'; exit 1; }
[[ "$live" == true || "$live" == false ]] || exit 1
cd "${DEPLOY_DIRECTORY:-/home/the-neural-network}"
exec 9>.deployment.lock
flock -n 9 || { echo 'Another deployment is running'; exit 1; }
git_cmd=(git -c "safe.directory=$PWD")
[[ -z "$("${git_cmd[@]}" status --porcelain --untracked-files=no)" ]] || {
  echo 'Commit or resolve tracked VM changes before deployment'; exit 1;
}
[[ -f .env && -s artifacts/model.joblib ]] || { echo 'Missing VM .env or trained model'; exit 1; }
exec 8>artifacts/.daily.lock
flock -n 8 || { echo 'Daily model training or promotion is running; retry later'; exit 1; }
"${git_cmd[@]}" fetch origin main
[[ "$("${git_cmd[@]}" rev-parse origin/main)" == "$sha" ]] || {
  echo 'main has changed; rerun the workflow on latest main'; exit 1;
}
previous=$("${git_cmd[@]}" rev-parse HEAD)
echo "Previous checkout: $previous; deploying: $sha"
"${git_cmd[@]}" checkout --detach "$sha"
export DEPLOY_TAG="$sha"
export BUILD_GIT_COMMIT_SHA="$sha"
export DAILY_MODEL_IMAGE="the-neural-network:$sha"
export LOCAL_UID=$(id -u) LOCAL_GID=$(id -g)
# Monitoring (worker, Grafana and its reader role) is part of production; the VM
# .env needs GRAFANA_ADMIN_PASSWORD, GRAFANA_DB_PASSWORD,
# GRAFANA_DISCORD_WEBHOOK_URL and HEALTHCHECKS_MONITORING_URL.
compose=(docker compose -p the-neural-network --profile monitoring)
if [[ "$live" == true ]]; then compose+=(--profile live); fi
"${compose[@]}" config --quiet
"${compose[@]}" build api
# A legacy registry may have been created by another account or root. Only this
# directory needs writer ownership; immutable artifacts and the API's read-only
# mount remain unchanged. Verify with the updater's actual container identity.
"${compose[@]}" run --rm --no-deps -T --interactive=false --user 0:0 --entrypoint python \
  daily-model-updater deployment/prepare_model_storage.py --owner-uid "$LOCAL_UID" </dev/null
"${compose[@]}" run --rm --no-deps -T --interactive=false --entrypoint python \
  daily-model-updater deployment/prepare_model_storage.py --check </dev/null
if [[ "$live" == true ]]; then
  "${compose[@]}" run --rm --no-deps -T --interactive=false cold-start-worker python -c '
import os
required = ("USER_LOOKUP_URL_TEMPLATE", "DEEPSEEK_API_KEY")
missing = [key for key in required if not os.getenv(key, "").strip()]
assert not missing, "Missing live configuration: " + ", ".join(missing)' </dev/null
  "${compose[@]}" run --rm --no-deps -T --interactive=false kafka-tunnel \
    bash /app/deployment/kafka_tunnel.sh --check </dev/null
fi
"${compose[@]}" up -d --wait --wait-timeout 120
# Verify the long-running services actually use the image just built.
expected_image=$(docker image inspect "the-neural-network:$sha" --format '{{.Id}}')
services=(api daily-model-updater stream-retention monitoring-worker)
if [[ "$live" == true ]]; then services+=(cold-start-worker kafka-tunnel course-stream movie-certification-worker); fi
for service in "${services[@]}"; do
  container=$("${compose[@]}" ps -q "$service")
  [[ -n "$container" ]] || { echo "Missing running service: $service" >&2; exit 1; }
  actual=$(docker inspect --format '{{.Image}} {{.State.Running}}' "$container")
  [[ "$actual" == "$expected_image true" ]] || {
    echo "Service $service is not running the tested image" >&2; exit 1;
  }
  echo "Verified $service running tested image $sha"
done
# Grafana uses its own upstream image, so only check that it is running.
grafana=$("${compose[@]}" ps -q grafana)
[[ -n "$grafana" && "$(docker inspect --format '{{.State.Running}}' "$grafana")" == true ]] || {
  echo "Missing running service: grafana" >&2; exit 1;
}
echo "Verified grafana running"
"${compose[@]}" exec -T api python -c '
import urllib.request
with urllib.request.urlopen("http://127.0.0.1:8082/recommend/1", timeout=0.6) as r:
    body = r.read().decode()
    ids = body.split(",")
    assert r.status == 200 and 1 <= len(ids) <= 20
    assert all(ids) and len(set(ids)) == len(ids) and "\n" not in body
print("Deployment recommendation check passed")' </dev/null
mkdir -p state
printf '%s\n' "$sha" > state/deployed-commit.txt
printf '%s\n' "$previous" > state/previous-commit.txt
deployment_complete=true
echo "Deployed $sha successfully. Existing model, .env and database volumes retained."
