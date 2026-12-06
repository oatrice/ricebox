#!/usr/bin/env bash
# Health check for the ricebox GitLab runner on this Mac.
#
# Usage:
#   scripts/mac/runner-health.sh        # local checks
#   scripts/mac/runner-health.sh --ci   # also run the test suite in Docker
#
# Env:
#   RUNNER_CONFIG  default ~/.gitlab-runner/ricebox.toml
set -uo pipefail

RUNNER_CONFIG="${RUNNER_CONFIG:-$HOME/.gitlab-runner/ricebox.toml}"
LABEL="com.gitlab-runner.ricebox"
PROJECT="oatricedev%2Fricebox"
fail=0
warn=0

step() { printf "\n== %s ==\n" "$1"; }
ok() { echo "ok: $*"; }
bad() { echo "FAIL: $*"; fail=1; }
warnmsg() { echo "warn: $*"; warn=1; }

[[ "$(uname -s)" == "Darwin" ]] || { echo "FAIL: this script is for macOS"; exit 1; }

step "launchd"
if launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -q 'state = running'; then
  ok "$LABEL is running"
else
  bad "$LABEL is not running"
fi

step "runner config"
if [[ -f "$RUNNER_CONFIG" ]]; then
  mode=$(stat -f '%Lp' "$RUNNER_CONFIG" 2>/dev/null || echo "?")
  if [[ "$mode" == "600" ]]; then
    ok "$RUNNER_CONFIG (mode 600)"
  else
    bad "$RUNNER_CONFIG mode $mode (need 600)"
  fi
else
  bad "missing $RUNNER_CONFIG"
fi

step "gitlab-runner"
if command -v gitlab-runner >/dev/null 2>&1; then
  if gitlab-runner verify --config "$RUNNER_CONFIG" >/dev/null 2>&1; then
    ok "verify passed"
  else
    bad "verify failed (network or token)"
  fi
else
  bad "gitlab-runner is not installed"
fi

step "docker"
if docker info >/dev/null 2>&1; then
  ok "Docker $(docker info --format '{{.ServerVersion}}' 2>/dev/null)"
else
  bad "Docker is not running"
fi

step "tests"
if [[ "${1:-}" == "--ci" ]]; then
  if "$(dirname "$0")/ci-local.sh"; then
    ok "ci-local passed"
  else
    bad "ci-local failed"
  fi
else
  echo "skip: pass --ci to run the suite"
fi

step "GitLab runner"
if command -v glab >/dev/null 2>&1; then
  out=$(glab api "projects/$PROJECT/runners?per_page=100" 2>/dev/null || true)
  if [[ -n "$out" ]] && echo "$out" | python3 -c '
import json, sys
data = json.load(sys.stdin)
found = [r for r in data if "macbook" in (r.get("tag_list") or []) and r.get("online")]
print("ok" if found else "none")
' 2>/dev/null | grep -q '^ok$'; then
    ok "macbook runner is online"
  else
    warnmsg "could not confirm an online macbook runner via glab (auth/network)"
  fi
else
  warnmsg "glab not installed; skipped GitLab API check"
fi

echo
echo "summary: fail=$fail warn=$warn"
exit $(( fail > 0 ? 1 : 0 ))
