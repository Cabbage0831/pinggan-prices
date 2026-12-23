#!/usr/bin/env bash
# Commits today's date to .github/last-keep-alive when the newest commit is
# more than MAX_QUIET_DAYS old. Run by the nightly workflow.
set -euo pipefail

MAX_QUIET_DAYS=30

last_commit=$(git log -1 --format=%ct)
quiet_days=$(( ($(date +%s) - last_commit) / 86400 ))
if (( quiet_days <= MAX_QUIET_DAYS )); then
  echo "Last commit was $quiet_days days ago; nothing to do."
  exit 0
fi

date -u +%F > .github/last-keep-alive
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add .github/last-keep-alive
git commit -m "Keep the nightly schedule alive ($quiet_days quiet days)"
git push
