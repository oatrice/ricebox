#!/usr/bin/env bash
# Register this Mac as a project runner for oatricedev/ricebox and start it
# as a per-user launchd service (no sudo).
#
# Prerequisites:
#   - Docker Desktop for Mac installed and running
#   - A project runner token from GitLab (Settings > CI/CD > Runners > New project runner)
#
# Usage:
#   scripts/mac/setup-gitlab-runner.sh
#
# The token is read with a hidden prompt, never from shell history. It is passed
# to `gitlab-runner register --token` for a few seconds, so it is briefly visible
# to `ps` on this Mac. Run this on a single-user machine; if the token may have
# leaked, revoke the runner in GitLab and create a new one.
#
# Env:
#   GITLAB_URL          default https://gitlab.com
#   GITLAB_RUNNER_TOKEN runner authentication token (only for automation; prefer the prompt)
#   CI_IMAGE            default python:3.12-slim
#   RUNNER_DESCRIPTION  default macbook-docker-<hostname>
#   RUNNER_CONFIG       default ~/.gitlab-runner/ricebox.toml (separate from config.toml)
set -euo pipefail

GITLAB_URL="${GITLAB_URL:-https://gitlab.com}"
CI_IMAGE="${CI_IMAGE:-python:3.12-slim}"
RUNNER_DESCRIPTION="${RUNNER_DESCRIPTION:-macbook-docker-$(hostname -s)}"
RUNNER_CONFIG="${RUNNER_CONFIG:-$HOME/.gitlab-runner/ricebox.toml}"
case "$RUNNER_CONFIG" in
  /*) ;;
  *) fail "RUNNER_CONFIG must be an absolute path: $RUNNER_CONFIG" ;;
esac
PLIST_LABEL="com.gitlab-runner.ricebox"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"
LOG_DIR="$HOME/Library/Logs"

fail() { echo "ERROR: $*" >&2; exit 1; }

[[ "$(uname -s)" == "Darwin" ]] || fail "This script is for macOS."

if ! command -v docker >/dev/null 2>&1; then
  fail "docker not found. Install Docker Desktop for Mac first."
fi
if ! docker info >/dev/null 2>&1; then
  fail "Docker is not running. Start Docker Desktop and rerun."
fi

if ! command -v gitlab-runner >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    echo "==> Installing gitlab-runner with Homebrew"
    brew install gitlab-runner
  else
    fail "gitlab-runner is missing and Homebrew is not installed. Install Homebrew (https://brew.sh), then: brew install gitlab-runner"
  fi
fi
RUNNER_BIN="$(command -v gitlab-runner)"

if [[ -z "${GITLAB_RUNNER_TOKEN:-}" ]]; then
  printf "Runner authentication token (glrt-...): "
  read -rs GITLAB_RUNNER_TOKEN
  echo
fi
[[ -n "${GITLAB_RUNNER_TOKEN:-}" ]] || fail "No runner token provided."

echo "==> Registering runner '$RUNNER_DESCRIPTION'"
mkdir -p "$(dirname "$RUNNER_CONFIG")"
chmod 700 "$(dirname "$RUNNER_CONFIG")"
"$RUNNER_BIN" register \
  --config "$RUNNER_CONFIG" \
  --non-interactive \
  --url "$GITLAB_URL" \
  --token "$GITLAB_RUNNER_TOKEN" \
  --executor docker \
  --docker-image "$CI_IMAGE" \
  --description "$RUNNER_DESCRIPTION" \
  --docker-privileged=false \
  --docker-pull-policy always

CONFIG="$RUNNER_CONFIG"
[[ -f "$CONFIG" ]] || fail "Registration finished but $CONFIG is missing."
chmod 600 "$CONFIG"

echo "==> Installing launchd service (runs as $USER, starts at login)"
mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"
: > "$LOG_DIR/gitlab-runner-ricebox.log"
: > "$LOG_DIR/gitlab-runner-ricebox.error.log"
chmod 600 "$LOG_DIR/gitlab-runner-ricebox.log" "$LOG_DIR/gitlab-runner-ricebox.error.log"
cat > "$PLIST_PATH" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$PLIST_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$RUNNER_BIN</string>
    <string>run</string>
    <string>--config</string>
    <string>$RUNNER_CONFIG</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Applications/Docker.app/Contents/Resources/bin</string>
  </dict>
  <key>Umask</key><integer>63</integer>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>WorkingDirectory</key><string>$HOME</string>
  <key>StandardOutPath</key><string>$LOG_DIR/gitlab-runner-ricebox.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/gitlab-runner-ricebox.error.log</string>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
launchctl enable "gui/$(id -u)/$PLIST_LABEL"

echo "==> Waiting for the launchd job"
for _ in {1..15}; do
  if launchctl print "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null | grep -q 'state = running'; then
    break
  fi
  sleep 1
done
if ! launchctl print "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null | grep -q 'state = running'; then
  echo "WARNING: launchd job is not running yet. Check: $LOG_DIR/gitlab-runner-ricebox.error.log" >&2
fi

if ! "$RUNNER_BIN" verify --config "$RUNNER_CONFIG"; then
  echo "WARNING: runner did not verify yet. Registration may still be propagating; check the GitLab Runners page." >&2
fi

cat <<'NEXT'

Done. The Mac is now a project runner.

Next:
  1. In GitLab: Settings > CI/CD > Runners, confirm the runner is online.
  2. The runner must carry the tag `macbook`; `.gitlab-ci.yml` must have
     `tags: [macbook]` for the test job (approach A).
  3. Keep shared runners enabled; the tag already keeps this job off them.
  4. Keep Docker Desktop running and enable "Start Docker Desktop when you sign in".
  5. If the Mac sleeps, jobs stay pending; set the project pending timeout
     so they fail visibly instead of hanging.
  6. Health check: scripts/mac/runner-health.sh (add --ci to run the suite).

Logs (mode 600, no rotation): ~/Library/Logs/gitlab-runner-ricebox.log
Stop: launchctl bootout gui/$(id -u)/com.gitlab-runner.ricebox
NEXT
echo "Config: $RUNNER_CONFIG (mode 600; other runners in config.toml are not started)"
