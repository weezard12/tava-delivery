#!/usr/bin/env bash
# Connect the production warehouse service (teva-delivery) to Cargo.
#
# Konimbo already creates each Cargo shipment when an order's status changes, so the service
# only needs Cargo's API key: with it alone the service asks Cargo for the label of a shipment
# that exists and prints it. Cargo's customer code and the sender's address are needed only if
# the service should create shipments itself, and are asked only then.
#
# Run it on the Docker server as a user that can run docker:
#
#     bash setup-cargo.sh                # the API key (asked, not shown), then a label check
#     bash setup-cargo.sh --new-key      # replace the Cargo API key the service has
#     bash setup-cargo.sh --check 12345  # only ask Cargo for shipment 12345's label with the
#                                        # key the service has; prints nothing, changes nothing
#
# What it does:
#   1. Reads the service's current settings from its running container.
#   2. Asks for Cargo's API key, unless the service has one (typed, not shown, never written
#      to a file that stays).
#   3. Optionally asks Cargo for the label of one real shipment with that key, as the service
#      will when it prints. Nothing is printed. A key Cargo refuses stops here.
#   4. Asks whether the service should create Cargo shipments itself. Usually not (Konimbo
#      does). Only then it asks for the customer codes and the sender's address and turns on
#      TEVA_CARGO_WRITES; otherwise it turns TEVA_CARGO_WRITES off if it was on.
#   5. With the GitHub CLI (gh) signed in: stores the new settings as the RUNTIME_ENV secret of
#      the production environment and starts the deploy. Without it: tells you what to paste.
#   6. Waits for the new service, then says what to choose on the warehouse settings screen.
#
# Safe mode and the mock store never reach Cargo. Running it again is safe.
set -euo pipefail

REPO=weezard12/teva-delivery
SERVICE=teva-delivery-production-delivery-1

say() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

new_key=false
check_only=""
while [[ $# -gt 0 ]]; do
  case $1 in
    --new-key) new_key=true ;;
    --check)
      [[ $# -ge 2 ]] || fail "--check needs a Cargo shipment number."
      check_only=$2
      shift
      ;;
    *) fail "Unknown option $1. Options: --new-key, --check <shipment number>." ;;
  esac
  shift
done

command -v docker >/dev/null || fail "docker is not installed or not on PATH."
docker info >/dev/null 2>&1 || fail "Cannot talk to Docker. Run as a user in the docker group, or with sudo."
[[ $(docker inspect --format '{{.State.Running}}' "$SERVICE" 2>/dev/null) == true ]] ||
  fail "The warehouse service container $SERVICE is not running. Deploy it once first."

# label_check NUMBER [KEY]: asks Cargo for the label with KEY, or with the service's own key
# when KEY is empty. The key goes in on standard input, never as an argument.
label_check() {
  local number=$1 key=${2:-}
  if ! docker exec "$SERVICE" python -c 'import teva_delivery.cargo_check' >/dev/null 2>&1; then
    echo "The running service is older than this script and cannot check labels yet."
    echo "Deploy the latest main first, then run: bash setup-cargo.sh --check $number"
    return 4
  fi
  printf '%s\n' "$key" | docker exec -i "$SERVICE" python -m teva_delivery.cargo_check "$number"
}

if [[ -n $check_only ]]; then
  [[ $check_only =~ ^[0-9]+$ ]] || fail "A Cargo shipment number is digits only."
  say "Asking Cargo for the label of shipment $check_only with the service's key"
  label_check "$check_only" || fail "No usable label for shipment $check_only (see above)."
  exit 0
fi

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
key_changed=false
if [[ -z $token ]] || $new_key; then
  echo "Cargo gives it (it may already be in Konimbo's Cargo integration settings)."
  echo "Paste the Cargo API key and press Enter (it is not shown)."
  read -rsp "Cargo API key: " token || fail "No key given."
  echo
  token=${token//$'\r'/}
  [[ -n $token ]] || fail "No key given."
  [[ $token != *[[:space:]]* ]] || fail "The key has spaces in it; paste only the key."
  echo "Got a key of ${#token} characters."
  key_changed=true
else
  echo "The service already has a key; keeping it (--new-key replaces it)."
fi
values[TEVA_CARGO_TOKEN]=$token

say "3. A label check with the key (optional)"
echo "Type the number of a Cargo shipment that already exists (from the order's history in"
echo "Konimbo or from Cargo's site). The service asks Cargo for its label as it will when it"
echo "prints; nothing is printed. Enter skips the check."
read -rp "Cargo shipment number: " number || number=""
number=${number//$'\r'/}
number=${number//[[:space:]]/}
if [[ -n $number ]]; then
  [[ $number =~ ^[0-9]+$ ]] || fail "A Cargo shipment number is digits only."
  status=0
  label_check "$number" "$token" || status=$?
  case $status in
    0) ;;
    3) fail "Cargo refused the key. Check it and run again with --new-key." ;;
    4) ;;
    *)
      echo "The check found no usable label (see above). The key is kept anyway; run"
      echo "bash setup-cargo.sh --check <number> later with another shipment."
      ;;
  esac
else
  echo "Skipped."
fi

say "4. Who creates the Cargo shipments"
echo "Konimbo creates each Cargo shipment when an order's status changes, and the service"
echo "prints its label with the key alone. Answer yes only if the warehouse service should"
echo "create the shipments itself instead; that needs Cargo's customer code and the"
echo "sender's address."
read -rp "Should the warehouse service create Cargo shipments itself? [y/N]: " creates || creates=""
creates=${creates//$'\r'/}
if [[ $creates =~ ^[Yy]([Ee][Ss])?$ ]]; then
  creates=true
  echo "Enter keeps the value in brackets."
  ask TEVA_CARGO_CUSTOMER_CODE_EXPRESS "Cargo customer code for home delivery (digits)" '^[0-9]+$'
  ask TEVA_CARGO_CUSTOMER_CODE_BOX "Cargo customer code for pickup points, if it is another one (Enter to skip)" '^[0-9]+$' optional
  ask TEVA_CARGO_FROM_STREET "Sender's street (where the courier collects)"
  ask TEVA_CARGO_FROM_STREET_NUMBER "Sender's street number"
  ask TEVA_CARGO_FROM_CITY "Sender's city"
  ask TEVA_CARGO_FROM_PHONE "Sender's phone (digits)" '^[0-9+ -]{7,20}$'
  values[TEVA_CARGO_WRITES]=true
else
  creates=false
  echo "Labels only: no customer code or sender address is needed."
  writes=$(setting TEVA_CARGO_WRITES)
  if [[ ${writes,,} =~ ^(true|1|yes|on)$ ]]; then
    echo "Turning TEVA_CARGO_WRITES off: the service will not create shipments."
    values[TEVA_CARGO_WRITES]=false
  fi
fi

say "5. RUNTIME_ENV and the deploy"
changed=$key_changed
for name in "${!values[@]}"; do
  [[ ${values[$name]} == "$(setting "$name")" ]] || changed=true
done
if ! $changed; then
  echo "The service already has these settings; nothing to store or deploy."
else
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
fi

if $creates; then
  cat <<'EOF'

Last, on the warehouse settings screen (admins only), with normal mode (מצב רגיל) chosen:
  - מי יוצר את המשלוח: שירות המחסן ישירות ב-Cargo. The service creates each shipment when
    packing ends.
  - בהכנה: the warehouse status. The service sets it when packing starts.
  - שליחה ל-Cargo: empty. Nothing is sent to Cargo through a Konimbo status any more.
  - מדפסת המדבקות: the label printer.
  - הדפסה אוטומטית כשהמשלוח מוכן: ticked, so the label prints by itself.
Pickup point orders are still sent from Konimbo (Konimbo does not say which point the customer
chose), and the service reads their number back.
EOF
else
  cat <<'EOF'

Last, on the warehouse settings screen (admins only), with normal mode (מצב רגיל) chosen:
  - מי יוצר את המשלוח: קונימבו (חיבור ה-Cargo של החנות).
  - שליחה ל-Cargo and מתי לשלוח ל-Cargo: how the order reaches Cargo.
      * If Konimbo sends the order when the warehouse moves it to a status (for example when
        packing starts): put that status in שליחה ל-Cargo and choose כשהאריזה מתחילה, so the
        label is ready when packing ends.
      * If the order is already in Cargo before the warehouse packs it (the office's status
        change sent it): leave שליחה ל-Cargo empty and choose לא מהמחסן (המשרד שולח).
    Either way the service reads the Cargo shipment number from the order's history in
    Konimbo, and a person can type it in on the order if it is not there.
  - מדפסת המדבקות: the label printer.
  - הדפסה אוטומטית כשהמשלוח מוכן: ticked, so the label prints by itself.
To check a label at any time: bash setup-cargo.sh --check <shipment number>
EOF
fi
