#!/usr/bin/env bash
# Recover the comma device to the official Sunnypilot staging branch.
#
# This is intentionally separate from the ody-op-test deploy path. Switching with op.sh is destructive
# on the device (it discards local changes and resets submodules), and staging is prebuilt-safe, so
# this helper does not build a local candidate. Use it as a known-good fallback between experiments.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEVICE="${ODYSSEY_DEVICE:-}"
SSH_KEY="${ODYSSEY_SSH_KEY:-}"
STAGING_REMOTE="https://github.com/sunnypilot/sunnypilot.git"
OFFROAD_CHECK="ody_check_python=.venv/bin/python
if ! \"\$ody_check_python\" -c 'from openpilot.cereal import messaging; from openpilot.common.params import Params' >/dev/null 2>&1; then
  ody_check_python=/usr/local/venv/bin/python3
fi
\"\$ody_check_python\" - --ignition-off <<'ODY_OFFROAD_CHECK'
$(cat "$ROOT_DIR/tools/check_offroad.py")
ODY_OFFROAD_CHECK"

usage() {
  cat <<'EOF'
Usage: tools/deploy_staging.sh <deploy|verify>

Commands:
  deploy  Confirm the vehicle is offroad with ignition off, discard device-local changes,
          switch /data/openpilot to origin/staging, set UpdaterTargetBranch=staging and
          AlphaLongitudinalEnabled=0, reboot, and verify after reconnecting.
  verify  Check the device branch, remotes, nested checkout, updater parameters,
          and failed services without changing anything.

Environment:
  ODYSSEY_DEVICE   Device address (required)
  ODYSSEY_SSH_KEY   Optional SSH identity file (default: SSH config)

The device-wide Python 3 runtime is used for parameter writes because official staging does not
ship a `/data/openpilot/.venv` checkout environment.

The deploy command is destructive to device-local source changes and intentionally does not build:
official Sunnypilot staging is the reliable prebuilt fallback. It does not change this checkout.
EOF
}

ssh_cmd() {
  test -n "$DEVICE" || { echo "set ODYSSEY_DEVICE to the device address" >&2; return 1; }
  if test -n "$SSH_KEY"; then
    ssh -o BatchMode=yes -o ConnectTimeout=5 -i "$SSH_KEY" "comma@$DEVICE" "$@"
  else
    ssh -o BatchMode=yes -o ConnectTimeout=5 "comma@$DEVICE" "$@"
  fi
}

remote() {
  # Pass one shell script as one remote argument while preserving its quoting.
  local command=$1
  ssh_cmd "bash -l -c $(printf '%q' "$command")"
}

verify_device() {
  remote "
set -euo pipefail
cd /data/openpilot
branch=\$(git branch --show-current)
origin=\$(git remote get-url origin)
sunnypilot=\$(git remote get-url sunnypilot 2>/dev/null || true)
printf '%s\\n' \"branch=\$branch\" \"origin=\$origin\" \"sunnypilot=\$sunnypilot\"
printf '%s\\n' \"parent_commit=\$(git rev-parse HEAD)\"
if test -f .gitmodules && git config --file .gitmodules --get-regexp '^submodule\\..*\\.path$' 2>/dev/null | grep -q 'opendbc_repo$'; then
  printf '%s\\n' \"opendbc_layout=submodule\" \"opendbc_commit=\$(git -C opendbc_repo rev-parse HEAD)\" \\
    \"opendbc_branch=\$(git -C opendbc_repo branch --show-current)\"
else
  printf '%s\\n' \"opendbc_layout=in-tree\" \"opendbc_commit=embedded-in-parent\" \"opendbc_branch=embedded-in-parent\"
fi
printf '%s\\n' \"parent_status=\$(git status --porcelain)\"
printf '%s\\n' \"opendbc_status=\$(git -C opendbc_repo status --porcelain)\"
for key in UpdaterTargetBranch UpdaterState UpdateAvailable LastUpdateException AlphaLongitudinalEnabled ExperimentalMode; do
  value=\$(cat \"/data/params/d/\$key\" 2>/dev/null || true)
  printf '%s=%s\\n' \"\$key\" \"\$value\"
done
failed=\$(if command -v systemctl >/dev/null 2>&1; then systemctl --failed --no-legend; fi)
comma_service=\$(if command -v systemctl >/dev/null 2>&1; then systemctl is-active comma.service; elif command -v sv >/dev/null 2>&1; then status=\$(sudo sv status comma 2>&1 || true); case \"\$status\" in run:*) echo active ;; *) echo \"\$status\" ;; esac; else echo unknown; fi)
printf '%s\\n' \"comma_service=\$comma_service\" \"failed_services=\$failed\"
test \"\$branch\" = staging
test \"\$origin\" = '$STAGING_REMOTE'
test \"\$sunnypilot\" = '$STAGING_REMOTE'
test \"\$(cat /data/params/d/UpdaterTargetBranch 2>/dev/null || true)\" = staging
test \"\$(cat /data/params/d/UpdaterState 2>/dev/null || true)\" = idle
test \"\$(cat /data/params/d/UpdateAvailable 2>/dev/null || true)\" = 0
test \"\$(cat /data/params/d/AlphaLongitudinalEnabled 2>/dev/null || true)\" = 0
test \"\$comma_service\" = active
test -z \"\$failed\"
"
}

deploy_device() {
  local marker="ODY_STAGING_SWITCH_COMPLETE"
  local command="
set -euo pipefail
cd /data/openpilot
$OFFROAD_CHECK
params_python=\$(command -v python3 || true)
test -n \"\$params_python\"
\"\$params_python\" -c 'from openpilot.common.params import Params; Params()'
if git remote get-url origin >/dev/null 2>&1; then git remote set-url origin '$STAGING_REMOTE'; else git remote add origin '$STAGING_REMOTE'; fi
if git remote get-url sunnypilot >/dev/null 2>&1; then git remote set-url sunnypilot '$STAGING_REMOTE'; else git remote add sunnypilot '$STAGING_REMOTE'; fi
tools/op.sh switch origin staging
\"\$params_python\" -c 'from openpilot.common.params import Params; p = Params(); p.put(\"UpdaterTargetBranch\", \"staging\", block=True); p.put_bool(\"AlphaLongitudinalEnabled\", False, block=True)'
\"\$params_python\" - --ignition-off <<'ODY_OFFROAD_CHECK'
$(cat "$ROOT_DIR/tools/check_offroad.py")
ODY_OFFROAD_CHECK
printf '%s\\n' '$marker'
(sudo reboot &) && exit 0
"
  local output rc
  set +e
  output=$(remote "$command" 2>&1)
  rc=$?
  set -e
  printf '%s\n' "$output"
  if ! printf '%s\n' "$output" | grep -Fq "$marker"; then
    echo "staging switch did not complete; refusing to treat the device as recovered" >&2
    if (( rc == 0 )); then
      return 1
    fi
    return "$rc"
  fi

  echo "Waiting for the device to reconnect..."
  local attempt verify_output
  for attempt in $(seq 1 45); do
    if ssh_cmd true >/dev/null 2>&1; then
      if verify_output=$(verify_device 2>&1); then
        printf '%s\n' "$verify_output"
        return 0
      fi
    fi
    sleep 2
  done
  echo "device did not reconnect within 90 seconds" >&2
  return 1
}

main() {
  case "${1:-}" in
    deploy)
      deploy_device
      ;;
    verify)
      verify_device
      ;;
    -h|--help)
      usage
      ;;
    *)
      usage >&2
      return 2
      ;;
  esac
}

main "$@"
