#!/usr/bin/env bash
# Give the production warehouse service (teva-delivery) its Konimbo API key, so that safe mode
# (the real Konimbo, read only) and normal mode run next to the mock store.
#
# Run it on the Docker server as a user that can run docker:
#
#     bash setup-konimbo-modes.sh            # add the API key (asked, not shown)
#     bash setup-konimbo-modes.sh --new-key  # replace the API key the service has
#     bash setup-konimbo-modes.sh --check    # only check that safe mode imports
#     bash setup-konimbo-modes.sh --audit    # show that nothing was written to Konimbo
#
# What it does:
#   1. Reads the service's current settings from its running container.
#   2. Asks for the Konimbo API key when the service has none (or with --new-key). The key is
#      typed, not shown, and is never written to a file that stays.
#   3. Creates the delivery_safe database (safe mode's own) in the PostgreSQL container, owned
#      by the service's database user. The deploy creates it too; doing it here first means a
#      missing admin password can be typed in.
#   4. With the GitHub CLI (gh) signed in: stores the new settings as the RUNTIME_ENV secret of
#      the production environment and starts the deploy. Without it: tells you what to paste.
#   5. Waits for the new service and for safe mode's first import.
#
# The screens start in safe mode. Normal mode writes to the real store: the screens never choose
# it by themselves, an admin chooses it on the warehouse settings screen, every screen warns
# while it is on, and every write asks the person first. Running it again is safe. docs/operations.md ("The three Konimbo modes") has the same steps
# by hand.
set -euo pipefail

REPO=weezard12/teva-delivery
POSTGRES=teva-postgres-postgres-1
SERVICE=teva-delivery-production-delivery-1
SAFE_DB=delivery_safe

say() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

new_key=false
check_only=false
audit_only=false
for arg in "$@"; do
  case $arg in
    --new-key) new_key=true ;;
    --check) check_only=true ;;
    --audit) audit_only=true ;;
    *) fail "Unknown option $arg. Options: --new-key, --check, --audit." ;;
  esac
done

command -v docker >/dev/null || fail "docker is not installed or not on PATH."
docker info >/dev/null 2>&1 || fail "Cannot talk to Docker. Run as a user in the docker group, or with sudo."

running() { [[ $(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null) == true ]]; }

# Run psql as the PostgreSQL administrator: the postgres OS user (peer), the admin password
# from the container's own environment, and last a password you type.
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

started_at() { docker inspect --format '{{.State.StartedAt}}' "$SERVICE" 2>/dev/null || true; }

wait_for_safe_mode() {
  local before=${1:-}
  if [[ -n $before ]]; then
    say "Waiting for the deploy to restart the service (about 5 to 10 minutes)"
    for _ in $(seq 120); do
      [[ $(started_at) != "$before" ]] && break
      sleep 10
    done
    [[ $(started_at) != "$before" ]] ||
      fail "The service was not restarted within 20 minutes. Check the deploy run: https://github.com/$REPO/actions"
  fi
  local health=""
  for _ in $(seq 30); do
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$SERVICE" 2>/dev/null || true)
    [[ $health == healthy ]] && break
    sleep 5
  done
  [[ $health == healthy ]] || fail "The service is not healthy. Look at: docker logs --tail 50 $SERVICE"
  echo "The service is running."

  say "Waiting for safe mode's first import from Konimbo"
  find_admin
  local count="" last=""
  for _ in $(seq 36); do
    last=$(admin_psql "$SAFE_DB" -tAc "SELECT outcome || ' ' || coalesce(error, '') FROM sync_runs
      WHERE kind = 'konimbo.import' ORDER BY id DESC LIMIT 1" 2>/dev/null || true)
    [[ -n $last ]] && break
    sleep 5
  done
  count=$(admin_psql "$SAFE_DB" -tAc 'SELECT count(*) FROM orders' 2>/dev/null || echo 0)
  case $last in
    succeeded*)
      echo "Konimbo answered. Orders in safe mode's database: $count" ;;
    partial* | failed*)
      echo "The import from Konimbo did not finish (${last% }). Check the API key, then look at:"
      echo "  docker logs --tail 50 $SERVICE | grep -i konimbo"
      exit 1 ;;
    *)
      echo "No import ran in safe mode yet. If the screens serve another mode, choose safe mode on"
      echo "the warehouse settings screen; else look at: docker logs --tail 50 $SERVICE" ;;
  esac
  cat <<EOF

Done. On the warehouse settings screen (admins only) choose the mode the screens serve:
  - קונימבו מדומה (the mock store): invented orders, nothing reaches Konimbo.
  - מצב בטוח (safe mode): the real Konimbo orders, read only. Status changes are kept in
    $SAFE_DB and never sent; nothing reaches Cargo or the label printer.
  - מצב רגיל (normal mode): writes to the real store, after the person confirms each one.
The screens start in safe mode.
EOF
}

# Read only: what each mode's database says was sent to Konimbo and Cargo, and what the
# service's log says it refused. Nothing is changed and Konimbo is not asked anything.
WRITES="('konimbo.status', 'konimbo.note', 'cargo.create_shipment')"
# One value from a query. When it cannot be read, nothing is printed, the first line of the
# reason is kept in $audit_error, and the call fails.
audit_error=""
query() {
  local out
  if out=$(admin_psql "$1" -tAc "$2" 2>&1); then
    printf '%s' "$out"
  else
    audit_error=$(printf '%s\n' "$out" | head -n 1)
    return 1
  fi
}

audit() {
  local primary_db=$1 problems=0 unknown=0 value marked
  find_admin

  say "The service"
  if [[ -n $(setting TEVA_KONIMBO_TOKEN) ]]; then
    echo "It has a Konimbo API key (running since $(started_at))."
  else
    echo "It has no Konimbo API key: neither safe mode nor normal mode runs, so it cannot reach"
    echo "Konimbo at all. A key added to RUNTIME_ENV reaches the service with the next deploy."
  fi

  say "Which mode the screens serve"
  if value=$(query "$primary_db" "SELECT coalesce(value->>'store', '?') FROM runtime_settings
    WHERE key = 'active_store'"); then
    echo "Recorded choice: ${value:-none (the screens serve the safest mode)}"
  else
    echo "Could not read it: $audit_error"
  fi
  if value=$(query "$primary_db" "SELECT count(*) FROM audit_events
    WHERE action = 'store.switched' AND details->>'store' = 'konimbo'"); then
    echo "Times an admin chose normal mode: $value"
  fi

  say "Safe mode ($SAFE_DB): changes kept in its own database, never sent"
  if ! value=$(query postgres "SELECT count(*) FROM pg_database WHERE datname = '$SAFE_DB'"); then
    echo "Could not read it: $audit_error"
    unknown=$((unknown + 1))
  elif [[ $value != 1 ]]; then
    echo "Its database does not exist yet: safe mode has not run."
  elif ! value=$(query "$SAFE_DB" "SELECT count(*) FROM information_schema.tables
    WHERE table_schema = 'public' AND table_name = 'jobs'"); then
    echo "Could not read it: $audit_error"
    unknown=$((unknown + 1))
  elif [[ $value != 1 ]]; then
    echo "Its database is still empty: safe mode has not run yet."
  elif value=$(query "$SAFE_DB" "SELECT count(*) FROM jobs WHERE kind IN $WRITES") &&
    marked=$(query "$SAFE_DB" "SELECT count(*) FROM jobs WHERE kind IN $WRITES AND state = 'succeeded'
      AND (NOT dry_run OR result->>'dry_run' IS NULL)"); then
    echo "Changes recorded in safe mode: $value"
    if [[ $marked == 0 ]]; then
      echo "OK: every one was kept as a test and finished without a request to Konimbo."
    else
      echo "PROBLEM: $marked of them finished without the test-mode mark."
      problems=$((problems + 1))
    fi
  else
    echo "Could not read it: $audit_error"
    unknown=$((unknown + 1))
  fi

  say "Normal mode ($primary_db): writes to the real Konimbo or Cargo"
  if value=$(query "$primary_db" "SELECT count(*) FROM jobs WHERE kind IN $WRITES
    AND NOT dry_run AND attempts > 0"); then
    if [[ $value == 0 ]]; then
      echo "OK: none was ever sent."
    else
      echo "Sent or tried: $value (normal mode, each confirmed by a person). By kind and outcome:"
      query "$primary_db" "SELECT string_agg(kind || ' ' || state || ' ' || n, E'\n') FROM
        (SELECT kind, state, count(*) AS n FROM jobs WHERE kind IN $WRITES AND NOT dry_run
        AND attempts > 0 GROUP BY kind, state) AS sent" || true
      echo
    fi
  else
    echo "Could not read it: $audit_error"
    unknown=$((unknown + 1))
  fi
  if value=$(query "$primary_db" "SELECT count(*) FROM jobs WHERE kind IN $WRITES
    AND NOT dry_run AND state IN ('pending', 'running')"); then
    echo "Waiting to be sent: $value (they go out only while normal mode is on the screens)."
  fi

  say "The service's log since it started"
  value=$(docker logs --since "$(started_at)" "$SERVICE" 2>&1 | grep -c 'konimbo_read_only' || true)
  if [[ $value == 0 ]]; then
    echo "OK: safe mode never even tried a request other than a read."
  else
    echo "PROBLEM: $value requests were refused by safe mode's read-only client (none was sent)."
    problems=$((problems + 1))
  fi

  echo
  if ((problems > 0)); then
    echo "Send this output to the thread: something tried to write and must be looked at."
    exit 1
  elif ((unknown > 0)); then
    echo "Nothing above shows a write, but some of it could not be read (see above)."
    exit 2
  fi
  echo "Nothing in safe mode reached the real store."
}

running "$POSTGRES" || fail "The PostgreSQL container $POSTGRES is not running."
running "$SERVICE" || fail "The warehouse service container $SERVICE is not running. Deploy it once first."

# The service's settings, as the last deploy gave them (RUNTIME_ENV, TEVA_* lines); the image
# sets TEVA_DATA_DIR and Compose sets TEVA_MODE.
current=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$SERVICE" |
  grep '^TEVA_' | grep -v -e '^TEVA_MODE=' -e '^TEVA_DATA_DIR=' || true)
setting() { printf '%s\n' "$current" | awk -v key="$1=" 'index($0, key) == 1 { print substr($0, length(key) + 1); exit }'; }
db=$(setting TEVA_KONIMBO_SAFE_DATABASE)
SAFE_DB=${db:-$SAFE_DB}
[[ $SAFE_DB =~ ^[a-z_][a-z0-9_]*$ ]] || fail "TEVA_KONIMBO_SAFE_DATABASE ($SAFE_DB) is not a plain database name."

if $audit_only; then
  primary_db=$(setting TEVA_POSTGRES_DATABASE)
  [[ $primary_db =~ ^[a-z_][a-z0-9_]*$ ]] || fail "The service has no plain TEVA_POSTGRES_DATABASE."
  audit "$primary_db"
  exit 0
fi

if $check_only; then
  wait_for_safe_mode
  exit 0
fi

say "1. The service's current settings"
DB_USER=$(setting TEVA_POSTGRES_USER)
[[ -n $DB_USER ]] || fail "The service has no TEVA_POSTGRES_USER setting; is it in live mode?"
[[ -z $(setting TEVA_KONIMBO_URL) ]] ||
  fail "The service still has TEVA_KONIMBO_URL (the mock store in Konimbo's place). Run setup-mock-konimbo.sh once first."
for other in "$(setting TEVA_POSTGRES_DATABASE)" "$(setting TEVA_KONIMBO_MOCK_DATABASE)"; do
  [[ $other != "$SAFE_DB" ]] || fail "Safe mode's database $SAFE_DB is already another store's; give it a name of its own."
done
echo "Read $(printf '%s\n' "$current" | grep -c .) settings."

say "2. The Konimbo API key"
token=$(setting TEVA_KONIMBO_TOKEN)
if [[ -z $token ]] || $new_key; then
  echo "Paste the Konimbo API key and press Enter (it is not shown)."
  read -rsp "Konimbo API key: " token || fail "No key given."
  echo
  token=${token//$'\r'/}
  [[ -n $token ]] || fail "No key given."
  [[ $token != *[[:space:]]* ]] || fail "The key has spaces in it; paste only the key."
  echo "Got a key of ${#token} characters."
else
  echo "The service already has a key; keeping it (--new-key replaces it)."
fi

say "3. Safe mode's database, $SAFE_DB"
find_admin
[[ $(admin_psql postgres -tAc "SELECT 1 FROM pg_roles WHERE rolname = '$DB_USER'") == 1 ]] ||
  fail "PostgreSQL has no user named $DB_USER (the service's TEVA_POSTGRES_USER)."
if [[ $(admin_psql postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$SAFE_DB'") == 1 ]]; then
  echo "It already exists."
else
  admin_psql postgres -qc "CREATE DATABASE \"$SAFE_DB\" OWNER \"$DB_USER\""
  echo "Created $SAFE_DB, owned by $DB_USER."
fi

say "4. RUNTIME_ENV and the deploy"
umask 077
env_file=$(mktemp)
trap 'rm -f "$env_file"' EXIT
{
  printf '%s\n' "$current" |
    grep -v -e '^TEVA_KONIMBO_TOKEN=' -e '^TEVA_KONIMBO_SAFE_DATABASE=' |
    grep -v '^$' || true
  printf '%s\n' "TEVA_KONIMBO_TOKEN=$token" "TEVA_KONIMBO_SAFE_DATABASE=$SAFE_DB"
} > "$env_file"
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  before=$(started_at)
  gh secret set RUNTIME_ENV --env production --repo "$REPO" < "$env_file"
  echo "Stored $(grep -c . "$env_file") settings as RUNTIME_ENV in the production environment."
  gh workflow run checks.yml --repo "$REPO" --ref main -f deploy=true
  echo "Started the deploy: https://github.com/$REPO/actions"
  wait_for_safe_mode "$before"
else
  cat <<EOF
The GitHub CLI (gh) is not installed or not signed in, so do this part by hand:

  a) Open https://github.com/$REPO/settings/environments, choose "production", edit the
     RUNTIME_ENV secret and replace its whole value with everything between the lines below.
     It holds the API key: do not paste it anywhere else.
  b) Open https://github.com/$REPO/actions/workflows/checks.yml, press "Run workflow",
     keep branch main, tick "Deploy" and run it.
  c) When the run has finished, run: bash $0 --check

----------------------------------------------------------------------
EOF
  cat "$env_file"
  echo "----------------------------------------------------------------------"
fi
