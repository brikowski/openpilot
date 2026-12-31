#!/usr/bin/env bash
# Publish, deploy, and verify the single Odyssey experiment/rollback line.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEVICE="${ODYSSEY_DEVICE:-}"
SSH_KEY="${ODYSSEY_SSH_KEY:-}"
BRANCH=ody-op-test
DEVICE_REMOTE=https://github.com/brikowski/openpilot.git
DEVICE_UV_CACHE=/data/uv-cache
DEVICE_UV_PYTHON=/data/uv-python
OFFROAD_CHECK="ody_check_python=.venv/bin/python
if ! \"\$ody_check_python\" -c 'from openpilot.cereal import messaging; from openpilot.common.params import Params' >/dev/null 2>&1; then
  ody_check_python=/usr/local/venv/bin/python3
fi
\"\$ody_check_python\" - --ignition-off <<'ODY_OFFROAD_CHECK'
$(cat "$ROOT_DIR/tools/check_offroad.py")
ODY_OFFROAD_CHECK"

MODEL_CHECK=".venv/bin/python - <<'ODY_MODEL_CHECK'
import hashlib
import subprocess
from pathlib import Path

model = Path('openpilot/selfdrive/modeld/models/dmonitoring_model.onnx')
pointer = subprocess.check_output(['git', 'show', 'HEAD:' + str(model)], text=True)
metadata = dict(line.split(' ', 1) for line in pointer.splitlines())
if metadata.get('version') != 'https://git-lfs.github.com/spec/v1' or not metadata.get('oid', '').startswith('sha256:'):
  raise SystemExit('refusing: model has no pinned LFS identity')
if not model.is_file() or model.stat().st_size != int(metadata['size']):
  raise SystemExit('refusing: model LFS content is missing or incomplete')
with model.open('rb') as source:
  if hashlib.file_digest(source, 'sha256').hexdigest() != metadata['oid'].removeprefix('sha256:'):
    raise SystemExit('refusing: model LFS content does not match the pinned revision')
print('model LFS content verified')
ODY_MODEL_CHECK"

usage() {
  cat <<'EOF'
Usage: tools/deploy_ody_op.sh <deploy|verify>

Commands:
  deploy  Confirm the vehicle is offroad with ignition off, publish the paired ody-op-test
          source, switch/build without changing Alpha Long, reboot, and verify exact state.
  verify  Read-only comparison of the device against this checkout's ody-op-test pair.

Environment:
  ODYSSEY_DEVICE   Device address (required)
  ODYSSEY_SSH_KEY  Optional SSH identity file (default: SSH config)
EOF
}

ssh_cmd() {
  test -n "$DEVICE" || { echo "set ODYSSEY_DEVICE to the device address" >&2; return 1; }
  local options=(-o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=10 -o ServerAliveCountMax=3)
  if test -n "$SSH_KEY"; then
    options+=(-i "$SSH_KEY")
  fi
  ssh "${options[@]}" "comma@$DEVICE" "$@"
}

remote() {
  local command=$1
  ssh_cmd "bash -l -c $(printf '%q' "$command")"
}

local_pair() {
  local parent_branch parent_status child_status child_branch gitlink
  cd "$ROOT_DIR" || return
  parent_branch=$(git branch --show-current) || return
  if test "$parent_branch" != "$BRANCH"; then
    echo "refusing: parent checkout is not $BRANCH" >&2
    return 1
  fi
  parent_status=$(git status --porcelain) || return
  if test -n "$parent_status"; then
    echo "refusing: parent checkout is dirty" >&2
    return 1
  fi
  child_status=$(git -C opendbc_repo status --porcelain) || return
  if test -n "$child_status"; then
    echo "refusing: nested opendbc checkout is dirty" >&2
    return 1
  fi
  child_branch=$(git -C opendbc_repo branch --show-current) || return
  if test "$child_branch" != "$BRANCH"; then
    echo "refusing: nested opendbc checkout is not $BRANCH" >&2
    return 1
  fi

  PARENT_SHA=$(git rev-parse HEAD) || return
  OPENDBC_SHA=$(git -C opendbc_repo rev-parse HEAD) || return
  gitlink=$(git rev-parse HEAD:opendbc_repo) || return
  if test "$gitlink" != "$OPENDBC_SHA"; then
    echo "refusing: parent gitlink does not match the nested checkout" >&2
    return 1
  fi
  export PARENT_SHA OPENDBC_SHA
}

verify_device() {
  # The retry loop calls this conditionally, where errexit is ignored.
  local_pair || return
  remote "
set -euo pipefail
cd /data/openpilot
branch=\$(git branch --show-current)
parent=\$(git rev-parse HEAD)
gitlink=\$(git ls-tree HEAD opendbc_repo | awk '{print \$3}')
opendbc=\$(git -C opendbc_repo rev-parse HEAD)
origin=\$(git remote get-url origin)
parent_status=\$(git status --porcelain)
opendbc_status=\$(git -C opendbc_repo status --porcelain)
venv_bad_owner=\$(find .venv -xdev ! -user comma -print -quit 2>/dev/null || true)
alpha=\$(cat /data/params/d/AlphaLongitudinalEnabled 2>/dev/null || true)
failed=\$(if command -v systemctl >/dev/null 2>&1; then systemctl --failed --no-legend; fi)
comma_service=\$(if command -v systemctl >/dev/null 2>&1; then systemctl is-active comma.service; elif command -v sv >/dev/null 2>&1; then status=\$(sudo sv status comma 2>&1 || true); case \"\$status\" in run:*) echo active ;; *) echo \"\$status\" ;; esac; else echo unknown; fi)
printf '%s\n' \
  \"branch=\$branch\" \"parent_commit=\$parent\" \"gitlink_commit=\$gitlink\" \
  \"opendbc_commit=\$opendbc\" \"origin=\$origin\" \
  \"parent_status=\$parent_status\" \"opendbc_status=\$opendbc_status\" \
  \"venv_bad_owner=\$venv_bad_owner\" \
  \"AlphaLongitudinalEnabled=\${alpha:-missing}\" \
  \"UpdaterTargetBranch=\$(cat /data/params/d/UpdaterTargetBranch 2>/dev/null || true)\" \
  \"UpdaterState=\$(cat /data/params/d/UpdaterState 2>/dev/null || true)\" \
  \"UpdateAvailable=\$(cat /data/params/d/UpdateAvailable 2>/dev/null || true)\" \
  \"LastUpdateException=\$(cat /data/params/d/LastUpdateException 2>/dev/null || true)\" \
  \"comma_service=\$comma_service\" \
  \"manager_processes=\$(ps -C python3 -o args= | grep -c '^python3 ./manager.py$')\" \
  \"pandad_processes=\$(pgrep -xc pandad)\" \"failed_services=\$failed\"
test \"\$branch\" = '$BRANCH'
test \"\$parent\" = '$PARENT_SHA'
test \"\$gitlink\" = '$OPENDBC_SHA'
test \"\$opendbc\" = '$OPENDBC_SHA'
test \"\$origin\" = '$DEVICE_REMOTE'
test -z \"\$parent_status\"
test -z \"\$opendbc_status\"
test -z \"\$venv_bad_owner\"
$OFFROAD_CHECK
test \"\$(cat /data/params/d/UpdaterTargetBranch 2>/dev/null || true)\" = '$BRANCH'
test \"\$(cat /data/params/d/UpdaterState 2>/dev/null || true)\" = idle
test \"\$(cat /data/params/d/UpdateAvailable 2>/dev/null || true)\" = 0
test \"\$comma_service\" = active
test \"\$(ps -C python3 -o args= | grep -c '^python3 ./manager.py$')\" -ge 1
test \"\$(pgrep -xc pandad)\" -ge 1
test -z \"\$failed\"
"
}

deploy_device() {
  local_pair
  cd "$ROOT_DIR"
  local required_agnos
  required_agnos=$(AGNOS_VERSION=; source "$ROOT_DIR/launch_env.sh"; printf '%s' "$AGNOS_VERSION")
  test -n "$required_agnos"
  git diff --check
  git -C opendbc_repo diff --check
  .venv/bin/python .agents/preflash.py
  remote "
set -euo pipefail
cd /data/openpilot
$OFFROAD_CHECK
"
  if test "$(git -C opendbc_repo ls-remote origin "refs/heads/$BRANCH" | awk '{print $1}')" != "$OPENDBC_SHA"; then
    git -C opendbc_repo push origin "$BRANCH"
  fi
  if test "$(git ls-remote origin "refs/heads/$BRANCH" | awk '{print $1}')" != "$PARENT_SHA"; then
    git push origin "$BRANCH"
  fi
  test "$(git -C opendbc_repo ls-remote origin "refs/heads/$BRANCH" | awk '{print $1}')" = "$OPENDBC_SHA"
  test "$(git ls-remote origin "refs/heads/$BRANCH" | awk '{print $1}')" = "$PARENT_SHA"

  local marker=ODY_OP_DEPLOY_COMPLETE
  local command="
set -euo pipefail
cd /data/openpilot
$OFFROAD_CHECK
if test -f /AGNOS && test \"\$(cat /VERSION)\" != '$required_agnos'; then
  echo 'refusing: install AGNOS $required_agnos before deploying this source' >&2
  exit 1
fi
\"\$ody_check_python\" -c \"from openpilot.common.params import Params; Params().put('UpdaterTargetBranch', '$BRANCH')\"
if git remote get-url origin >/dev/null 2>&1; then git remote set-url origin '$DEVICE_REMOTE'; else git remote add origin '$DEVICE_REMOTE'; fi
tools/op.sh switch origin '$BRANCH'
# An updater overlay can leave a root-owned project environment. Repair it before uv needs to write it.
if test -d .venv; then
  sudo chown -hR comma:comma .venv
fi
UV_CACHE_DIR='$DEVICE_UV_CACHE' UV_PYTHON_INSTALL_DIR='$DEVICE_UV_PYTHON' \
  UV_PYTHON_PREFERENCE=managed uv sync --frozen --all-extras
# The switch may have run the old helper; dependencies can remove its Git LFS binary.
if test -f lfs.py; then
  .venv/bin/python lfs.py install
fi
$MODEL_CHECK
# Use the same memory-aware build entry point as device startup, without developer CLI dependencies.
PATH=\"/data/openpilot/.venv/bin:\$PATH\" PYTHONPATH=/data/openpilot \
  .venv/bin/python openpilot/system/manager/build.py
# Dependency sync can also populate the environment with root-owned cache entries.
sudo chown -hR comma:comma .venv
test -z \"\$(find .venv -xdev ! -user comma -print -quit)\"
test \"\$(git rev-parse HEAD)\" = '$PARENT_SHA'
test \"\$(git ls-tree HEAD opendbc_repo | awk '{print \$3}')\" = '$OPENDBC_SHA'
test \"\$(git -C opendbc_repo rev-parse HEAD)\" = '$OPENDBC_SHA'
test -z \"\$(git status --porcelain)\"
test -z \"\$(git -C opendbc_repo status --porcelain)\"
$OFFROAD_CHECK
printf '%s\n' '$marker'
(sudo reboot &) && exit 0
"

  local output rc
  set +e
  output=$(remote "$command" 2>&1)
  rc=$?
  set -e
  printf '%s\n' "$output"
  if ! printf '%s\n' "$output" | grep -Fq "$marker"; then
    echo "ody-op-test build did not complete; refusing to treat the device as deployed" >&2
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
  echo "device did not verify within 90 seconds" >&2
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
