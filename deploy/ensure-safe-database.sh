#!/usr/bin/env bash
# Create safe mode's database when it is missing. Safe mode (the real Konimbo, read only) keeps
# its orders, the packing done on them and the writes it kept instead of sending in a database
# of its own, never in normal mode's.
#
#     bash deploy/ensure-safe-database.sh deploy/runtime.env
#
# It reads TEVA_KONIMBO_TOKEN, TEVA_POSTGRES_HOST, TEVA_POSTGRES_USER and
# TEVA_KONIMBO_SAFE_DATABASE (default delivery_safe) from the given settings file, and does
# nothing without a Konimbo token or PostgreSQL. The database is created in the PostgreSQL
# container (TEVA_POSTGRES_CONTAINER, default teva-postgres-postgres-1), owned by the service's
# own database user; nothing else changes. DOCKER is the docker command to use (the deploy job
# sets "docker --context rimon"). It never fails a deploy: without the database the service
# still starts, and shows safe mode as unavailable.
set -uo pipefail

env_file=${1:?Usage: ensure-safe-database.sh RUNTIME_ENV_FILE}
read -r -a docker <<< "${DOCKER:-docker}"
postgres=${TEVA_POSTGRES_CONTAINER:-teva-postgres-postgres-1}

setting() {
  awk -v key="$1=" 'index($0, key) == 1 { print substr($0, length(key) + 1); exit }' "$env_file"
}

if [[ -z $(setting TEVA_KONIMBO_TOKEN) || -z $(setting TEVA_POSTGRES_HOST) ]]; then
  echo "No Konimbo token or no PostgreSQL: safe mode does not run, no database needed."
  exit 0
fi
database=$(setting TEVA_KONIMBO_SAFE_DATABASE)
database=${database:-delivery_safe}
owner=$(setting TEVA_POSTGRES_USER)
if [[ ! $database =~ ^[a-z_][a-z0-9_]*$ || ! $owner =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo "::warning::TEVA_KONIMBO_SAFE_DATABASE or TEVA_POSTGRES_USER is not a plain name; safe mode's database was not checked."
  exit 0
fi

# As the PostgreSQL administrator: the container's own user and password first, then the
# postgres OS user (peer).
admin_psql() {
  "${docker[@]}" exec "$postgres" sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -tA -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "${POSTGRES_USER:-postgres}" -d postgres "$@"' \
    psql "$@" 2>/dev/null ||
    "${docker[@]}" exec -u postgres "$postgres" psql -X -tA -v ON_ERROR_STOP=1 -d postgres "$@" 2>/dev/null
}

if [[ $(admin_psql -c "SELECT 1 FROM pg_database WHERE datname = '$database'") == 1 ]]; then
  echo "Safe mode's database $database exists."
elif admin_psql -c "CREATE DATABASE \"$database\" OWNER \"$owner\"" >/dev/null; then
  echo "Created safe mode's database $database, owned by $owner."
else
  echo "::warning::Could not create safe mode's database $database in $postgres. Safe mode stays unavailable until it exists; on the server run: bash deploy/setup-konimbo-modes.sh"
fi
exit 0
