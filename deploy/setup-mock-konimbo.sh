#!/usr/bin/env bash
# Switch the production warehouse service (tava-delivery) to the mock Konimbo store.
#
# Run it on the Docker server as a user that can run docker:
#
#     bash setup-mock-konimbo.sh           # set everything up and deploy
#     bash setup-mock-konimbo.sh --check   # only check that the mock store runs
#
# What it does:
#   1. Creates the delivery_mock database in the existing PostgreSQL container, owned by the
#      service's own database user. Nothing else in PostgreSQL changes.
#   2. Reads the service's current settings from its running container, saves them as
#      ~/tava-delivery-mock/runtime.env.konimbo (to switch back later), and writes the mock
#      settings to ~/tava-delivery-mock/runtime.env. Both files are readable by you only.
#   3. With the GitHub CLI (gh) signed in: stores that file as the RUNTIME_ENV secret of the
#      production environment and starts the deploy. Without it: tells you what to paste.
#   4. Waits for the mock store and the first import, and lists the mock orders.
#
# Running it again is safe: it skips what is already done. docs/operations.md ("Testing with
# the mock Konimbo store") describes the same steps by hand, and the way back to Konimbo.
set -euo pipefail

REPO=weezard12/tava-delivery
POSTGRES=teva-postgres-postgres-1
SERVICE=teva-delivery-production-delivery-1
MOCK=teva-delivery-production-konimbo-mock-1
MOCK_DB=delivery_mock
MOCK_URL=http://teva-konimbo-mock:8000/v1
DIR="$HOME/tava-delivery-mock"

say() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

command -v docker >/dev/null || fail "docker is not installed or not on PATH."
docker info >/dev/null 2>&1 || fail "Cannot talk to Docker. Run as a user in the docker group, or with sudo."

running() { [[ $(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null) == true ]]; }

# Run psql as the PostgreSQL administrator. The container allows the postgres OS user in
# without a password (peer). Failing that, try the admin password from the container's own
# environment, and last ask for it.
PSQL_MODE=""
admin_psql() {
  local db=$1
  shift
  case $PSQL_MODE in
    peer)
      docker exec -u postgres "$POSTGRES" psql -X -v ON_ERROR_STOP=1 -d "$db" "$@" ;;
    env)
      docker exec "$POSTGRES" sh -c \
        'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "${POSTGRES_USER:-postgres}" "$@"' \
        psql -d "$db" "$@" ;;
    asked)
      PGPASSWORD=$ADMIN_PASSWORD docker exec -e PGPASSWORD "$POSTGRES" \
        psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$ADMIN_USER" -d "$db" "$@" ;;
  esac
}
find_admin() {
  [[ -n $PSQL_MODE ]] && return
  for PSQL_MODE in peer env; do
    if admin_psql postgres -tAc 'SELECT 1' >/dev/null 2>&1; then
      return
    fi
  done
  PSQL_MODE=asked
  echo "Could not sign in to PostgreSQL by itself; it needs the admin user and password."
  read -rp "PostgreSQL admin user [postgres]: " ADMIN_USER || fail "No admin user given."
  ADMIN_USER=${ADMIN_USER:-postgres}
  read -rsp "Password of $ADMIN_USER: " ADMIN_PASSWORD || fail "No password given."
  echo
  admin_psql postgres -tAc 'SELECT 1' >/dev/null || fail "Could not sign in to PostgreSQL as $ADMIN_USER."
}

wait_for_mock() {
  say "Waiting for the mock store to start (the deploy takes about 5 to 10 minutes)"
  local health=""
  for _ in $(seq 120); do
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$MOCK" 2>/dev/null || true)
    [[ $health == healthy ]] && break
    sleep 10
  done
  [[ $health == healthy ]] || fail "The mock store did not start within 20 minutes. Check the deploy run: https://github.com/$REPO/actions"
  echo "The mock store is running."

  say "Waiting for the warehouse to import the mock orders"
  find_admin
  local count=0
  for _ in $(seq 36); do
    count=$(admin_psql "$MOCK_DB" -tAc 'SELECT count(*) FROM orders' 2>/dev/null || echo 0)
    (( count > 0 )) && break
    sleep 5
  done
  (( count > 0 )) || fail "No orders were imported yet. Look at: docker logs --tail 50 $SERVICE"
  echo "Orders imported into $MOCK_DB: $count"

  say "The mock store's orders"
  docker exec "$MOCK" python -m teva_delivery.mock_konimbo list
  cat <<EOF

Done. Useful commands:
  docker exec $MOCK python -m teva_delivery.mock_konimbo add 5
  docker exec $MOCK python -m teva_delivery.mock_konimbo add 2 --status "מיוחדים דחופים"
  docker exec $MOCK python -m teva_delivery.mock_konimbo list
  docker exec $MOCK python -m teva_delivery.mock_konimbo show 20001
New orders reach the packing screen with the next import (every 2 minutes).
EOF
}

if [[ ${1:-} == --check ]]; then
  wait_for_mock
  exit 0
fi

running "$POSTGRES" || fail "The PostgreSQL container $POSTGRES is not running."
running "$SERVICE" || fail "The warehouse service container $SERVICE is not running. Deploy it once first."

# The service's current settings, as the last deploy gave them (RUNTIME_ENV, TEVA_* lines).
current=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$SERVICE" |
  grep '^TEVA_' | grep -v -e '^TEVA_MODE=' -e '^TEVA_DATA_DIR=' || true)
setting() { printf '%s\n' "$current" | awk -v key="$1=" 'index($0, key) == 1 { print substr($0, length(key) + 1); exit }'; }
DB_USER=$(setting TEVA_POSTGRES_USER)
[[ -n $DB_USER ]] || fail "The service has no TEVA_POSTGRES_USER setting; is it in live mode?"

say "1. The $MOCK_DB database"
find_admin
[[ $(admin_psql postgres -tAc "SELECT 1 FROM pg_roles WHERE rolname = '$DB_USER'") == 1 ]] ||
  fail "PostgreSQL has no user named $DB_USER (the service's TEVA_POSTGRES_USER)."
if [[ $(admin_psql postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$MOCK_DB'") == 1 ]]; then
  echo "It already exists."
else
  admin_psql postgres -qc "CREATE DATABASE $MOCK_DB OWNER \"$DB_USER\""
  echo "Created $MOCK_DB, owned by $DB_USER."
fi

say "2. The service's settings for the mock store"
umask 077
mkdir -p "$DIR"
if [[ $(setting TEVA_KONIMBO_URL) == "$MOCK_URL" ]]; then
  echo "The service already uses the mock store; keeping its token."
  token=$(setting TEVA_KONIMBO_TOKEN)
else
  if [[ ! -e $DIR/runtime.env.konimbo ]]; then
    printf '%s\n' "$current" > "$DIR/runtime.env.konimbo"
    echo "Saved the current settings in $DIR/runtime.env.konimbo (to switch back to Konimbo)."
  fi
  token=$(openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
fi
{
  printf '%s\n' "$current" | grep -v -e '^TEVA_POSTGRES_DATABASE=' -e '^TEVA_KONIMBO_URL=' \
    -e '^TEVA_KONIMBO_TOKEN=' -e '^TEVA_KONIMBO_WRITES=' -e '^$' || true
  printf '%s\n' "TEVA_POSTGRES_DATABASE=$MOCK_DB" "TEVA_KONIMBO_URL=$MOCK_URL" \
    "TEVA_KONIMBO_TOKEN=$token" "TEVA_KONIMBO_WRITES=true"
} > "$DIR/runtime.env"
echo "Wrote $DIR/runtime.env ($(wc -l < "$DIR/runtime.env") settings)."

say "3. RUNTIME_ENV and the deploy"
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  gh secret set RUNTIME_ENV --env production --repo "$REPO" < "$DIR/runtime.env"
  echo "Stored it as RUNTIME_ENV in the production environment."
  gh workflow run checks.yml --repo "$REPO" --ref main -f deploy=true
  echo "Started the deploy: https://github.com/$REPO/actions"
  wait_for_mock
else
  cat <<EOF
The GitHub CLI (gh) is not installed or not signed in, so do this part by hand:

  a) Open https://github.com/$REPO/settings/environments, choose "production", edit the
     RUNTIME_ENV secret and replace its whole value with everything between the lines below.
  b) Open https://github.com/$REPO/actions/workflows/checks.yml, press "Run workflow",
     keep branch main, tick "Deploy" and run it.
  c) Run: bash $0 --check

----------------------------------------------------------------------
EOF
  cat "$DIR/runtime.env"
  echo "----------------------------------------------------------------------"
fi
