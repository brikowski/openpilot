"""The deployment guard must fail closed on missing, stale or onroad state."""
import hashlib
import importlib.util
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

spec = importlib.util.spec_from_file_location("check_offroad", Path(__file__).parents[1] / "tools/check_offroad.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


@pytest.mark.parametrize("offroad,started,updated,valid,alive,timestamp", [
  (False, False, True, True, True, 20),
  (True, True, True, True, True, 20),
  (True, False, False, True, True, 20),
  (True, False, True, False, True, 20),
  (True, False, True, True, False, 20),
  (True, False, True, True, True, 5),
])
def test_deployment_rejects_unconfirmed_offroad_state(offroad, started, updated, valid, alive, timestamp):
  sm = MagicMock()
  sm.updated, sm.valid, sm.alive = ({"deviceState": value} for value in (updated, valid, alive))
  sm.logMonoTime = {"deviceState": timestamp}
  sm.__getitem__.return_value = SimpleNamespace(started=started)
  params = MagicMock()
  params.get_bool.return_value = offroad
  with patch.object(guard.messaging, "SubMaster", return_value=sm), patch.object(guard, "Params", return_value=params), \
       patch.object(guard.time, "monotonic_ns", side_effect=[10, 10, 3_000_000_011]), pytest.raises(SystemExit, match="refusing:"):
    guard.main()


def test_deployment_accepts_new_valid_offroad_state():
  sm = MagicMock()
  sm.updated = sm.valid = sm.alive = {"deviceState": True}
  sm.logMonoTime = {"deviceState": 20}
  sm.__getitem__.return_value = SimpleNamespace(started=False)
  params = MagicMock()
  params.get_bool.return_value = True
  with patch.object(guard.messaging, "SubMaster", return_value=sm), patch.object(guard, "Params", return_value=params), \
       patch.object(guard.time, "monotonic_ns", return_value=10):
    guard.main()
  params.get_bool.assert_called_once_with("IsOffroad")


@pytest.mark.parametrize("first", ["stale", "missing", "invalid", "dead"])
def test_deployment_waits_for_new_valid_offroad_state(first):
  sm = MagicMock()
  sm.__getitem__.return_value = SimpleNamespace(started=False)

  def update(_timeout):
    initial = sm.update.call_count == 1
    sm.updated = {"deviceState": not (initial and first == "missing")}
    sm.valid = {"deviceState": not (initial and first == "invalid")}
    sm.alive = {"deviceState": not (initial and first == "dead")}
    sm.logMonoTime = {"deviceState": 5 if initial and first == "stale" else 20}

  sm.update.side_effect = update
  params = MagicMock()
  params.get_bool.return_value = True
  with patch.object(guard.messaging, "SubMaster", return_value=sm), patch.object(guard, "Params", return_value=params), \
       patch.object(guard.time, "monotonic_ns", side_effect=[10, 10, 11]):
    guard.main()
  assert sm.update.call_count == 2
  assert all(1 <= call.args[0] <= 3000 for call in sm.update.call_args_list)
  params.get_bool.assert_called_once_with("IsOffroad")


@pytest.mark.parametrize("panda", ["off", "line", "can", "unknown", "empty", "stale", "invalid", "dead"])
def test_deployment_requires_fresh_ignition_off(panda, capsys):
  sm = MagicMock()
  sm.updated = {"deviceState": True}
  sm.valid = {"deviceState": True, "pandaStates": panda != "invalid"}
  sm.alive = {"deviceState": True, "pandaStates": panda != "dead"}
  sm.logMonoTime = {"deviceState": 20, "pandaStates": 5 if panda == "stale" else 20}
  pandas = [] if panda == "empty" else [guard.log.PandaState.new_message(
    pandaType="unknown" if panda == "unknown" else "uno", ignitionLine=panda == "line", ignitionCan=panda == "can")]
  states = {"deviceState": SimpleNamespace(started=False), "pandaStates": pandas}
  sm.__getitem__.side_effect = states.__getitem__
  params = MagicMock()
  params.get_bool.return_value = True
  with patch.object(guard.messaging, "SubMaster", return_value=sm) as subscribe, patch.object(guard, "Params", return_value=params), \
       patch.object(guard.time, "monotonic_ns", side_effect=[10, 10, 3_000_000_011]):
    if panda == "off":
      guard.main(ignition_off=True)
      assert capsys.readouterr().out == "offroad confirmed\n"
    else:
      with pytest.raises(SystemExit, match="refusing:"):
        guard.main(ignition_off=True)
  subscribe.assert_called_once_with(["deviceState", "pandaStates"])


@pytest.mark.parametrize("checkout_can_import", [True, False])
def test_remote_offroad_guard_uses_dependency_complete_interpreter(tmp_path, checkout_can_import):
  script = (Path(__file__).parents[1] / "tools/deploy_ody_op.sh").read_text()
  start = script.index("OFFROAD_CHECK=")
  end = script.index("\nMODEL_CHECK=", start)
  assignment = script[start:end].replace("/usr/local/venv/bin/python3", "./system-python")
  (tmp_path / "tools").mkdir()
  (tmp_path / "tools/check_offroad.py").write_text("guard body\n")

  checkout_python = tmp_path / ".venv/bin/python"
  checkout_python.parent.mkdir(parents=True)
  system_python = tmp_path / "system-python"
  for executable, import_status in ((checkout_python, int(not checkout_can_import)), (system_python, 0)):
    body = f'if [ "$1" = "-c" ]; then exit {import_status}; fi\ntest "$*" = "- --ignition-off" || exit 1\nprintf "%s\\n" "$0"\ncat'
    executable.write_text("#!/bin/sh\n" + body + "\n")
    executable.chmod(0o755)

  result = subprocess.run(["bash", "-e", "-c", assignment + '\neval "$OFFROAD_CHECK"'],
                          cwd=tmp_path, env={"ROOT_DIR": str(tmp_path)}, capture_output=True, text=True, check=True)
  expected = ".venv/bin/python" if checkout_can_import else "./system-python"
  assert result.stdout.splitlines() == [expected, "guard body"]


@pytest.mark.parametrize("command", ["verify_device", "deploy_device"])
def test_remote_recipes_check_offroad_before_switch_and_reboot(command):
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_ody_op.sh").read_text().rsplit('\nmain "$@"', 1)[0]
  script = '\n'.join(f"ROOT_DIR={shlex.quote(str(root))}" if line.startswith("ROOT_DIR=") else line
                     for line in script.splitlines())
  # Execute the recipe builder with all external operations replaced. remote
  # captures its argument and terminates; no switch, build, SSH or reboot runs.
  mocks = '''
local_pair() { PARENT_SHA=x; OPENDBC_SHA=x; }
git() { if [[ "$*" == *ls-remote* ]]; then echo 'x refs/heads/ody-op-test'; fi; }
.venv/bin/python() { return 0; }
remote() {
  if [[ "$1" == *ODY_OP_DEPLOY_COMPLETE* || "$1" == *parent_commit=* ]]; then
    printf '%s\\n' "${1//ODY_OP_DEPLOY_COMPLETE/CAPTURED_MARKER}"
    return 1
  fi
}
'''
  result = subprocess.run(["bash", "-c", script + mocks + command], capture_output=True, text=True)
  assert result.returncode == 1
  code = (root / "tools/check_offroad.py").read_text().strip()
  assert result.stdout.count(code) == (2 if command == "deploy_device" else 1)
  if command == "deploy_device":
    assert "tools/op.sh switch origin 'ody-op-test'" in result.stdout
  else:
    assert "test \"$branch\" = 'ody-op-test'" in result.stdout
  if command == "deploy_device":
    target = "Params().put('UpdaterTargetBranch', 'ody-op-test')"
    assert result.stdout.index(code) < result.stdout.index(target) < result.stdout.index("tools/op.sh switch")
    assert ".venv/bin/python lfs.py install" in result.stdout
    migration = result.stdout.index(".venv/bin/python lfs.py install")
    sync = result.stdout.index("uv sync --frozen --all-extras")
    assert result.stdout.index(code) < result.stdout.index("sudo chown -hR comma:comma .venv") < sync
    assert sync < migration < result.stdout.index("model = Path(")
    ownership = "sudo chown -hR comma:comma .venv"
    assert result.stdout.index("manager/build.py") < result.stdout.rindex(ownership) < result.stdout.rindex(code)
    assert result.stdout.rindex(code) < result.stdout.index("sudo reboot")


def test_deployment_checks_ignition_before_publication():
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_ody_op.sh").read_text().rsplit('\nmain "$@"', 1)[0]
  script = '\n'.join(f"ROOT_DIR={shlex.quote(str(root))}" if line.startswith("ROOT_DIR=") else line
                     for line in script.splitlines())
  mocks = '''
local_pair() { PARENT_SHA=x; OPENDBC_SHA=x; }
git() { if [[ "$*" == *ls-remote* || "$*" == *push* ]]; then echo PUBLICATION_STARTED; fi; }
.venv/bin/python() { return 0; }
remote() { printf '%s\\n' "$1"; return 73; }
'''
  result = subprocess.run(["bash", "-c", script + mocks + "deploy_device"], capture_output=True, text=True)
  assert result.returncode == 73
  assert "--ignition-off" in result.stdout
  assert "PUBLICATION_STARTED" not in result.stdout
  assert "tools/op.sh switch" not in result.stdout


@pytest.mark.parametrize("agnos,version,accepted", [
  (True, "required", True),
  (True, "older", False),
  (True, "", False),
  (True, None, False),
  (False, "older", True),
])
def test_deployment_requires_target_agnos_before_changing_device(tmp_path, agnos, version, accepted):
  root = Path(__file__).parents[1]
  required = (root / "launch_env.sh").read_text().split('export AGNOS_VERSION="', 1)[1].split('"', 1)[0]
  script = (root / "tools/deploy_ody_op.sh").read_text().rsplit('\nmain "$@"', 1)[0]
  script = '\n'.join(f"ROOT_DIR={shlex.quote(str(root))}" if line.startswith("ROOT_DIR=") else line
                     for line in script.splitlines())
  mocks = '''
local_pair() { PARENT_SHA=x; OPENDBC_SHA=x; }
git() { if [[ "$*" == *ls-remote* ]]; then echo 'x refs/heads/ody-op-test'; fi; }
.venv/bin/python() { return 0; }
OFFROAD_CHECK=:
remote() {
  if [[ "$1" == *ODY_OP_DEPLOY_COMPLETE* ]]; then
    printf '%s\\n' "${1//ODY_OP_DEPLOY_COMPLETE/CAPTURED_MARKER}"
    return 1
  fi
}
'''
  capture = subprocess.run(["bash", "-c", script + mocks + "deploy_device"], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "AGNOS_VERSION": "inherited-override"})
  assert capture.returncode == 1
  # Execute only the real preflight, before the first parameter, source or build mutation.
  prefix = capture.stdout.split('"$ody_check_python" -c', 1)[0]
  prefix = prefix.replace("cd /data/openpilot", "cd " + shlex.quote(str(tmp_path)))
  prefix = prefix.replace("/AGNOS", str(tmp_path / "AGNOS")).replace("/VERSION", str(tmp_path / "VERSION"))
  if agnos:
    (tmp_path / "AGNOS").touch()
  if version is not None:
    (tmp_path / "VERSION").write_text(required if version == "required" else version)
  result = subprocess.run(["bash", "-c", prefix + '\necho PREFLIGHT_PASSED'], capture_output=True, text=True)
  assert (result.returncode == 0) == accepted
  assert ("PREFLIGHT_PASSED" in result.stdout) == accepted
  if not accepted:
    assert f"install AGNOS {required}" in result.stderr


@pytest.mark.parametrize("project,global_env,guard_status,expected", [
  (True, True, 0, "project"),
  (False, True, 0, "global"),
  (False, False, 0, None),
  (False, True, 2, "global"),
])
def test_offroad_recipe_selects_available_environment_and_propagates_failure(tmp_path, project, global_env, guard_status, expected):
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_ody_op.sh").read_text().split("\nusage()", 1)[0]
  script = '\n'.join(f"ROOT_DIR={shlex.quote(str(root))}" if line.startswith("ROOT_DIR=") else line
                     for line in script.splitlines())
  global_python = tmp_path / "global/python3"
  # Relocate the device's global environment into this test's private directory.
  script = script.replace("/usr/local/venv/bin/python3", str(global_python))
  recipe = subprocess.run(["bash", "-c", script + '\nprintf "%s" "$OFFROAD_CHECK"'],
                          capture_output=True, text=True, check=True).stdout
  received = tmp_path / "guard.py"
  for present, path, name in ((project, tmp_path / ".venv/bin/python", "project"),
                              (global_env, global_python, "global")):
    if present:
      path.parent.mkdir(parents=True)
      path.write_text(f"#!/bin/sh\ncat > {shlex.quote(str(received))}\necho {name}\nexit {guard_status}\n")
      path.chmod(0o755)
  result = subprocess.run(["bash", "-c", "set -e\n" + recipe + '\necho guard-passed'],
                          cwd=tmp_path, capture_output=True, text=True)
  if expected is None:
    assert result.returncode != 0
    assert not received.exists()
  else:
    assert result.returncode == guard_status
    assert result.stdout.splitlines()[0] == expected
    assert received.read_text().strip() == (root / "tools/check_offroad.py").read_text().strip()
  assert ("guard-passed" in result.stdout) == (expected is not None and guard_status == 0)


@pytest.mark.parametrize("failure", [
  "none", "parent_branch", "parent_dirty", "child_dirty", "child_branch", "gitlink",
  "read_directory", "read_parent_branch", "read_parent_status", "read_child_status", "read_child_branch",
  "read_parent_revision", "read_child_revision", "read_gitlink",
])
def test_conditional_verification_rejects_invalid_local_source(failure):
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_ody_op.sh").read_text().rsplit('\nmain "$@"', 1)[0]
  script = '\n'.join(f"ROOT_DIR={shlex.quote(str(root))}" if line.startswith("ROOT_DIR=") else line
                     for line in script.splitlines())
  # Exercise real local_pair guards in the exact conditional/substitution context
  # used by reboot verification. Git and remote calls have no external effects.
  mocks = r'''
cd() { [[ "$failure" != read_directory ]] || return 73; builtin cd "$@"; }
git() {
  case "$*" in
    'branch --show-current') [[ "$failure" == parent_branch ]] && echo ody-op || echo ody-op-test ;;
    'status --porcelain') [[ "$failure" != parent_dirty ]] || echo ' M changed' ;;
    '-C opendbc_repo status --porcelain') [[ "$failure" != child_dirty ]] || echo ' M changed' ;;
    '-C opendbc_repo branch --show-current') [[ "$failure" == child_branch ]] && echo ody-op || echo ody-op-test ;;
    'rev-parse HEAD') echo parent ;;
    '-C opendbc_repo rev-parse HEAD') echo child ;;
    'ls-tree HEAD opendbc_repo')
      if [[ "$failure" == gitlink ]]; then echo '160000 commit other opendbc_repo'; else echo '160000 commit child opendbc_repo'; fi ;;
    'rev-parse HEAD:opendbc_repo') [[ "$failure" == gitlink ]] && echo other || echo child ;;
    *) return 97 ;;
  esac
  case "$failure:$*" in
    'read_parent_branch:branch --show-current'|'read_parent_status:status --porcelain'|\
    'read_child_status:-C opendbc_repo status --porcelain'|'read_child_branch:-C opendbc_repo branch --show-current'|\
    'read_parent_revision:rev-parse HEAD'|'read_child_revision:-C opendbc_repo rev-parse HEAD'|\
    'read_gitlink:ls-tree HEAD opendbc_repo'|'read_gitlink:rev-parse HEAD:opendbc_repo') return 73 ;;
  esac
}
remote() { echo REMOTE_CALLED; }
PARENT_SHA=parent
OPENDBC_SHA=child
if output=$(verify_device 2>&1); then result=accepted; else result=refused; fi
printf '%s\n%s\n' "$result" "$output"
'''
  result = subprocess.run(["bash", "-c", script + "\nfailure=" + shlex.quote(failure) + "\n" + mocks],
                          capture_output=True, text=True, check=True)
  lines = result.stdout.splitlines()
  valid = failure == "none"
  assert lines[0] == ("accepted" if valid else "refused")
  assert ("REMOTE_CALLED" in lines) == valid


@pytest.mark.parametrize("contents", ["valid", "pointer", "empty", "corrupt", "missing"])
def test_deployment_model_guard_checks_pinned_content_without_file_utility(tmp_path, monkeypatch, contents):
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_ody_op.sh").read_text()
  code = script.split("<<'ODY_MODEL_CHECK'\n", 1)[1].split("\nODY_MODEL_CHECK", 1)[0]
  binary = b"\x08\x08model-content"
  pointer = ("version https://git-lfs.github.com/spec/v1\n" +
             f"oid sha256:{hashlib.sha256(binary).hexdigest()}\nsize {len(binary)}\n")
  model = tmp_path / "openpilot/selfdrive/modeld/models/dmonitoring_model.onnx"
  model.parent.mkdir(parents=True)
  if contents != "missing":
    model.write_bytes({"valid": binary, "pointer": pointer.encode(), "empty": b"", "corrupt": b"x" * len(binary)}[contents])
  monkeypatch.chdir(tmp_path)
  with patch.object(subprocess, "check_output", return_value=pointer) as read_pointer:
    if contents == "valid":
      exec(compile(code, "model_guard", "exec"), {})
    else:
      with pytest.raises(SystemExit, match="refusing:"):
        exec(compile(code, "model_guard", "exec"), {})
  read_pointer.assert_called_once_with(["git", "show", "HEAD:openpilot/selfdrive/modeld/models/dmonitoring_model.onnx"], text=True)


def test_deployment_uses_device_build_with_model_and_offroad_guards():
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_ody_op.sh").read_text()
  command = script.split('local command="', 1)[1].split('\n"\n', 1)[0]
  assert command.index("$OFFROAD_CHECK") < command.index("$MODEL_CHECK") < command.index(".venv/bin/python openpilot/system/manager/build.py")
  assert 'PATH=\\"/data/openpilot/.venv/bin:\\$PATH\\"' in command
  assert "tools/op.sh build" not in command


@pytest.mark.parametrize("ssh_key", ["", "/tmp/deploy key"])
def test_reboot_connection_checks_liveness_and_propagates_failure(ssh_key):
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_ody_op.sh").read_text().rsplit('\nmain "$@"', 1)[0]
  script = '\n'.join(f"ROOT_DIR={shlex.quote(str(root))}" if line.startswith("ROOT_DIR=") else line
                     for line in script.splitlines())
  command = "printf 'build still running'"
  stub = '\nssh() { printf "%s\\n" "$@"; return 73; }\n'
  setup = "\nDEVICE=example.invalid\nSSH_KEY=" + shlex.quote(ssh_key) + "\n"
  result = subprocess.run(["bash", "-c", script + stub + setup + "ssh_cmd " + shlex.quote(command)],
                          capture_output=True, text=True)
  assert result.returncode == 73
  expected = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10",
              "-o", "ServerAliveCountMax=3"]
  if ssh_key:
    expected += ["-i", ssh_key]
  assert result.stdout.splitlines() == expected + ["comma@example.invalid", command]


def test_staging_deploy_checks_offroad_before_switch_and_reboot():
  root = Path(__file__).parents[1]
  script = (root / "tools/deploy_staging.sh").read_text()
  assert "--ignition-off" in script
  command = script.split('local command="', 1)[1].split('\n"\n', 1)[0]
  switch_idx = command.index("tools/op.sh switch origin staging")
  reboot_idx = command.index("sudo reboot")
  assert command.index("$OFFROAD_CHECK") < switch_idx
  assert command.index("ODY_OFFROAD_CHECK", switch_idx) < reboot_idx
