#!/bin/bash
# Sends the developer's phone one check-in now, with buttons, to test them (INTERVIEW_NOTES 4.47).
#   scripts/send-test-checkin.sh            lists the phones that most recently registered with buttons
#   scripts/send-test-checkin.sh <user_id>  sends that user a check-in now (no effect on the daily limit)
# The cron secret is read from ~/.buddy-cron-secret (outside the iCloud-synced project). It is never printed.
set -euo pipefail
API="https://buddy-app-psi.vercel.app"
SECRET_FILE="$HOME/.buddy-cron-secret"
[ -r "$SECRET_FILE" ] || { echo "Put the cron secret in $SECRET_FILE first (chmod 600)."; exit 1; }
SECRET="$(tr -d '[:space:]' < "$SECRET_FILE")"

if [ $# -eq 0 ]; then
  curl -sS -f "$API/cron/button-devices" -H "X-Cron-Secret: $SECRET"; echo
else
  [[ "$1" =~ ^[A-Za-z0-9-]+$ ]] || { echo "That doesn't look like a user id."; exit 1; }
  curl -sS -f -X POST "$API/cron/checkin-test" -H "X-Cron-Secret: $SECRET" \
    -H "Content-Type: application/json" -d "{\"user_id\": \"$1\"}"; echo
fi
