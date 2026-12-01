#!/usr/bin/env bash
# Let the production warehouse service (teva-delivery) send orders to Cargo itself, so that
# nobody presses שידור in Konimbo: the service creates each Cargo shipment when packing ends and
# prints its label.
#
# Run it on the Docker server as a user that can run docker:
#
#     bash setup-cargo.sh            # add what is missing (the API key is asked, not shown)
#     bash setup-cargo.sh --new-key  # replace the Cargo API key the service has
#
# What it does:
#   1. Reads the service's current settings from its running container.
#   2. Asks for what Cargo needs and the service does not have yet: Cargo's API key (typed, not
#      shown, never written to a file that stays), the Cargo customer code for home delivery,
#      optionally the one for pickup points, and the sender's street, number, city and phone.
#      Enter keeps a value the service already has.
#   3. Turns on TEVA_CARGO_WRITES, without which the service never orders a shipment.
#   4. With the GitHub CLI (gh) signed in: stores the new settings as the RUNTIME_ENV secret of
#      the production environment and starts the deploy. Without it: tells you what to paste.
#   5. Waits for the new service, then says what to choose on the warehouse settings screen.
#
# Nothing is sent to Cargo until an admin chooses Cargo as the shipment source in normal mode,
# and in normal mode every shipment is confirmed by the packer first. Safe mode and the mock
# store never reach Cargo. Running it again is safe.
set -euo pipefail

REPO=weezard12/teva-delivery
SERVICE=teva-delivery-production-delivery-1

say() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

new_key=false
for arg in "$@"; do
  case $arg in
    --new-key) new_key=true ;;
    *) fail "Unknown option $arg. Options: --new-key." ;;
  esac
done

command -v docker >/dev/null || fail "docker is not installed or not on PATH."
docker info >/dev/null 2>&1 || fail "Cannot talk to Docker. Run as a user in the docker group, or with sudo."
[[ $(docker inspect --format '{{.State.Running}}' "$SERVICE" 2>/dev/null) == true ]] ||
  fail "The warehouse service container $SERVICE is not running. Deploy it once first."

# The service's settings, as the last deploy gave them (RUNTIME_ENV, TEVA_* lines); the image
# sets TEVA_DATA_DIR and Compose sets TEVA_MODE.
current=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$SERVICE" |
  grep '^TEVA_' | grep -v -e '^TEVA_MODE=' -e '^TEVA_DATA_DIR=' || true)
setting() { printf '%s\n' "$current" | awk -v key="$1=" 'index($0, key) == 1 { print substr($0, length(key) + 1); exit }'; }
started_at() { docker inspect --format '{{.State.StartedAt}}' "$SERVICE" 2>/dev/null || true; }

say "1. The service's current settings"
[[ -n $(setting TEVA_POSTGRES_USER) ]] || fail "The service has no TEVA_POSTGRES_USER setting; is it in live mode?"
echo "Read $(printf '%s\n' "$current" | grep -c .) settings."

# ask NAME "question" [pattern] [optional]: keeps the service's value when Enter is pressed.
declare -A values=()
ask() {
  local name=$1 question=$2 pattern=${3:-} optional=${4:-} have answer
  have=$(setting "$name")
  if [[ -n $have ]]; then
    read -rp "$question [$have]: " answer || answer=""
  else
    read -rp "$question: " answer || answer=""
  fi
  answer=${answer//$'\r'/}
  answer=${answer:-$have}
  if [[ -z $answer ]]; then
    [[ -n $optional ]] && return
    fail "$name is needed."
  fi
  [[ $answer != *$'\n'* ]] || fail "$name must be one line."
  if [[ -n $pattern && ! $answer =~ $pattern ]]; then
    fail "$name does not look right ($answer)."
  fi
  values[$name]=$answer
}

say "2. Cargo's API key"
token=$(setting TEVA_CARGO_TOKEN)
if [[ -z $token ]] || $new_key; then
  echo "Cargo gives it (it may already be in Konimbo's Cargo integration settings)."
  echo "Paste the Cargo API key and press Enter (it is not shown)."
  read -rsp "Cargo API key: " token || fail "No key given."
  echo
  token=${token//$'\r'/}
  [[ -n $token ]] || fail "No key given."
  [[ $token != *[[:space:]]* ]] || fail "The key has spaces in it; paste only the key."
  echo "Got a key of ${#token} characters."
else
  echo "The service already has a key; keeping it (--new-key replaces it)."
fi
values[TEVA_CARGO_TOKEN]=$token

say "3. The Cargo account and the sender"
echo "Enter keeps the value in brackets."
ask TEVA_CARGO_CUSTOMER_CODE_EXPRESS "Cargo customer code for home delivery (digits)" '^[0-9]+$'
ask TEVA_CARGO_CUSTOMER_CODE_BOX "Cargo customer code for pickup points, if it is another one (Enter to skip)" '^[0-9]+$' optional
ask TEVA_CARGO_FROM_STREET "Sender's street (where the courier collects)"
ask TEVA_CARGO_FROM_STREET_NUMBER "Sender's street number"
ask TEVA_CARGO_FROM_CITY "Sender's city"
ask TEVA_CARGO_FROM_PHONE "Sender's phone (digits)" '^[0-9+ -]{7,20}$'
values[TEVA_CARGO_WRITES]=true

say "4. RUNTIME_ENV and the deploy"
umask 077
env_file=$(mktemp)
trap 'rm -f "$env_file"' EXIT
{
  printf '%s\n' "$current" | while IFS= read -r line; do
    [[ -z $line ]] && continue
    [[ -n ${values[${line%%=*}]+set} ]] && continue
    printf '%s\n' "$line"
  done
  for name in "${!values[@]}"; do
    printf '%s=%s\n' "$name" "${values[$name]}"
  done
} > "$env_file"

if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  before=$(started_at)
  gh secret set RUNTIME_ENV --env production --repo "$REPO" < "$env_file"
  echo "Stored $(grep -c . "$env_file") settings as RUNTIME_ENV in the production environment."
  gh workflow run checks.yml --repo "$REPO" --ref main -f deploy=true
  echo "Started the deploy: https://github.com/$REPO/actions"
  say "Waiting for the deploy to restart the service (about 5 to 10 minutes)"
  for _ in $(seq 120); do
    [[ $(started_at) != "$before" ]] && break
    sleep 10
  done
  [[ $(started_at) != "$before" ]] ||
    fail "The service was not restarted within 20 minutes. Check the deploy run: https://github.com/$REPO/actions"
  health=""
  for _ in $(seq 30); do
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$SERVICE" 2>/dev/null || true)
    [[ $health == healthy ]] && break
    sleep 5
  done
  [[ $health == healthy ]] || fail "The service is not healthy. Look at: docker logs --tail 50 $SERVICE"
  echo "The service is running with the Cargo settings."
else
  cat <<EOF
The GitHub CLI (gh) is not installed or not signed in, so do this part by hand:

  a) Open https://github.com/$REPO/settings/environments, choose "production", edit the
     RUNTIME_ENV secret and replace its whole value with everything between the lines below.
     It holds the API keys: do not paste it anywhere else.
  b) Open https://github.com/$REPO/actions/workflows/checks.yml, press "Run workflow",
     keep branch main, tick "Deploy" and run it.

----------------------------------------------------------------------
EOF
  cat "$env_file"
  echo "----------------------------------------------------------------------"
fi

cat <<'EOF'

Last, on the warehouse settings screen (admins only), with normal mode (מצב רגיל) chosen:
  - מי יוצר את המשלוח: שירות המחסן ישירות ב-Cargo. The service creates each shipment when
    packing ends.
  - בהכנה: the warehouse status (the one the office moved each batch to, "הודפס למחסן" or
    as Konimbo spells it). The service sets it when packing starts.
  - שליחה ל-Cargo: empty. Nothing is sent to Cargo through a Konimbo status any more.
  - הדפסה אוטומטית כשהמשלוח מוכן: ticked, so the label prints by itself.
From then on, nobody presses שידור in Konimbo, except for pickup point orders: Konimbo does
not say which point the customer chose, so the office still sends those from Konimbo and the
service reads their number back. An order someone sent from Konimbo anyway is linked, not
sent twice.
EOF
