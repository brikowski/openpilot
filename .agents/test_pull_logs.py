import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pull_logs

RESERVE_DOWNLOAD = pull_logs._reserve_download


@pytest.fixture(autouse=True)
def isolated_transfer_reservation(monkeypatch, tmp_path):
  # Legacy transfer fixtures do not expose source sizes; capacity has dedicated tests.
  monkeypatch.setattr(pull_logs, "_reserve_download", lambda rid, retained: retained)
  evidence = tmp_path / "private-evidence"
  evidence.mkdir()
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: evidence)


def test_select_all_new_includes_older_unvalidated_routes():
  routes = [("00000001--old", 1.0, 2), ("00000002--new", 2.0, 3)]

  targets, skipped, scope = pull_logs._select_routes(routes, {"00000001--done"}, all_new=True)

  assert targets == routes
  assert skipped == []
  assert scope == "retained"


def test_select_all_new_skips_every_ledgered_route():
  routes = [("00000001--old", 1.0, 2), ("00000002--new", 2.0, 3)]

  targets, skipped, scope = pull_logs._select_routes(routes, {"00000001--old"}, all_new=True)

  assert targets == [routes[1]]
  assert skipped == ["00000001--old"]
  assert scope == "retained"


def test_selection_summary_distinguishes_validated_routes_from_no_recorded_routes():
  summary = pull_logs._selection_summary(24, 24, "retained", [], ["00000061--aaaaaaaaaa"] * 24)

  assert "0 not yet validated" in summary
  assert "24 already validated" in summary
  assert "device has 24 route(s)" in summary


def test_pull_retries_broken_pipe_with_partial_files_and_keepalives(monkeypatch, tmp_path):
  calls = []

  def fake_run(cmd, **kwargs):
    calls.append((cmd, kwargs))
    if len(calls) == 1:
      return subprocess.CompletedProcess(cmd, 12, "", "rsync: connection unexpectedly closed (Broken pipe)")

    for segment in range(2):
      segment_dir = tmp_path / f"0000004c--bbbbbbbbbb--{segment}"
      segment_dir.mkdir(exist_ok=True)
      (segment_dir / "rlog.zst").write_bytes(b"complete")
    return subprocess.CompletedProcess(cmd, 0, "", "")

  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_RETRY_DELAYS", (0, 0))
  monkeypatch.setattr(pull_logs.subprocess, "run", fake_run)
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, "\n".join(f"{pull_logs.REMOTE_ROOT}/0000004c--bbbbbbbbbb--{i}" for i in range(2)), ""))
  monkeypatch.setattr(pull_logs.time, "sleep", lambda _: None)

  monkeypatch.setattr(pull_logs, "_verify_rlog_hashes", lambda *_: (True, ""))

  assert pull_logs.pull("0000004c--bbbbbbbbbb", expected_segments=2)
  assert len(calls) == 2
  command, kwargs = calls[0]
  assert "--partial" in command
  assert "--checksum" in command
  assert "--partial-dir=.rsync-partial" in command
  assert "--timeout=60" in command
  assert "ServerAliveInterval=10" in command[command.index("-e") + 1]
  assert kwargs == {"input": "0000004c--bbbbbbbbbb--0/rlog.zst\n0000004c--bbbbbbbbbb--1/rlog.zst\n",
                    "capture_output": True, "text": True}

  errors = [json.loads(line) for line in pull_logs._pull_error_log().read_text().splitlines()]
  assert len(errors) == 1
  assert errors[0]["route"] == "0000004c--bbbbbbbbbb"
  assert errors[0]["returncode"] == 12
  assert "Broken pipe" in errors[0]["detail"]
  assert errors[0]["completed_segments"] == 0
  assert errors[0]["expected_segments"] == 2


@pytest.mark.parametrize("retained", [(0, 1, 2), (0, 2)])
def test_pull_rejects_noncontiguous_local_segments(monkeypatch, tmp_path, retained):
  route = "0000004c--bbbbbbbbbb"
  for segment in (0, 2):
    segment_dir = tmp_path / f"{route}--{segment}"
    segment_dir.mkdir()
    (segment_dir / "rlog.zst").write_bytes(b"complete")

  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  monkeypatch.setattr(pull_logs.subprocess, "run",
                      lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""))
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, "\n".join(f"{pull_logs.REMOTE_ROOT}/{route}--{i}" for i in retained), ""))

  assert not pull_logs.pull(route)
  errors = [json.loads(line) for line in pull_logs._pull_error_log().read_text().splitlines()]
  assert errors[-1]["completed_segments"] == 2
  assert "non-contiguous local segments" in errors[-1]["detail"]


def test_pull_accepts_retained_suffix_only_after_matching_remote_files(monkeypatch, tmp_path, capsys):
  route = "0000004c--bbbbbbbbbb"
  for i in (4, 5, 6):
    path = tmp_path / f"{route}--{i}"
    path.mkdir()
    (path / "rlog.zst").write_bytes(b"complete")
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, "\n".join(f"{pull_logs.REMOTE_ROOT}/{route}--{i}" for i in (4, 5, 6)), ""))

  monkeypatch.setattr(pull_logs, "_verify_rlog_hashes", lambda *_: (True, ""))

  assert pull_logs.pull(route, expected_segments=3)
  assert "partial" in capsys.readouterr().out.lower()


def test_pull_rejects_missing_retained_tail_even_when_the_count_matches(monkeypatch, tmp_path):
  route = "0000004c--bbbbbbbbbb"
  for i in (0, 1, 2):
    path = tmp_path / f"{route}--{i}"
    path.mkdir()
    (path / "rlog.zst").write_bytes(b"complete")
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, "\n".join(f"{pull_logs.REMOTE_ROOT}/{route}--{i}" for i in (1, 2, 3)), ""))

  assert not pull_logs.pull(route, expected_segments=3)


@pytest.mark.parametrize("first", [0, 4])
@pytest.mark.parametrize("returncode", [0, 255])
def test_pull_cannot_accept_local_files_without_remote_inventory(monkeypatch, tmp_path, first, returncode):
  route = "0000004c--bbbbbbbbbb"
  path = tmp_path / f"{route}--{first}"
  path.mkdir()
  (path / "rlog.zst").write_bytes(b"complete")
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], returncode, "", "unreachable" if returncode else ""))

  assert not pull_logs.pull(route, expected_segments=1)


def test_pull_preserves_older_local_prefix_when_device_retains_a_suffix(monkeypatch, tmp_path, capsys):
  route = "0000004c--bbbbbbbbbb"
  for i in range(7):
    path = tmp_path / f"{route}--{i}"
    path.mkdir()
    (path / "rlog.zst").write_bytes(b"complete")
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, "\n".join(f"{pull_logs.REMOTE_ROOT}/{route}--{i}" for i in (4, 5, 6)), ""))

  monkeypatch.setattr(pull_logs, "_verify_rlog_hashes", lambda *_: (True, ""))

  assert pull_logs.pull(route, expected_segments=3)
  assert len(pull_logs._local_segment_indices(route)) == 7
  assert "partial" not in capsys.readouterr().out.lower()


def test_validate_uses_current_interpreter_without_refreshing_lock(monkeypatch):
  calls = []

  def fake_run(cmd, **kwargs):
    calls.append((cmd, kwargs))
    return subprocess.CompletedProcess(cmd, 0)

  monkeypatch.setattr(pull_logs.subprocess, "run", fake_run)

  assert pull_logs.validate("0000002b--cccccccccc", "diagnostic") == 0
  assert calls == [([sys.executable, ".agents/validate_log.py", "0000002b--cccccccccc", "diagnostic"],
                   {"cwd": pull_logs.REPO})]


@pytest.mark.parametrize("selection", [["--all-new"], ["--since-hours", "24"]])
@pytest.mark.parametrize("coverage,retained,complete", [
  ({"first": 0, "last": 2, "missing_between": [1]}, [0, 1, 2], False),
  ({"first": 0, "last": 1, "missing_between": []}, [0, 1, 2], False),
  ({"first": 0, "last": 2, "missing_between": []}, [1, 2, 3], False),
  ({"first": 4, "last": 6, "missing_between": []}, [4, 5, 6], True),
  ({"first": 0, "last": 6, "missing_between": []}, [4, 5, 6], True),
  ({"first": 0, "last": 2, "missing_between": [1]}, [0, 2], True),
  (None, [0, 1], False),
])
def test_partial_validation_does_not_hide_newly_available_segments(monkeypatch, tmp_path, capsys,
                                                                  coverage, retained, complete, selection):
  route = "0000004c--bbbbbbbbbb"
  ledger = tmp_path / "log-validation-ledger.jsonl"
  ledger.write_text(json.dumps({"route": route, "local_segment_coverage": coverage}) + "\n")
  monkeypatch.setattr(pull_logs, "LEDGER", ledger)
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)

  monkeypatch.setattr(pull_logs, "evidence_root", lambda: tmp_path)
  monkeypatch.setattr(pull_logs, "rlog_root", lambda: tmp_path)
  monkeypatch.setattr(pull_logs, "local_routes", lambda: ([(route, pull_logs.datetime.now().timestamp(), len(retained))], {route: set(retained)}))
  monkeypatch.setattr(sys, "argv", ["pull_logs.py", *selection, "--local", "--list"])
  pull_logs.main()
  assert f"{int(not complete)} not yet validated" in capsys.readouterr().out
  # Ledger membership and the coverage needed for new intake remain separate.
  assert pull_logs.ledger_routes() == {route}


def test_remote_inventory_counts_rlogs_and_retains_exact_indices(monkeypatch):
  route = "0000004c--bbbbbbbbbb"
  commands = []

  def ssh(command):
    commands.append(command)
    return subprocess.CompletedProcess([], 0, "\n".join(
      f"{i}.0 {pull_logs.REMOTE_ROOT}/{route}--{i}" for i in (4, 5, 6)), "")

  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  routes, retained = pull_logs.remote_routes()
  assert routes == [(route, 6., 3)]
  assert retained == {route: {4, 5, 6}}
  assert "-name rlog.zst" in commands[0]


@pytest.mark.parametrize("local_bytes", [b"comp", b"corrupt!"])
def test_pull_rejects_a_local_byte_mismatch_after_successful_rsync(monkeypatch, tmp_path, local_bytes):
  route = "0000004c--bbbbbbbbbb"
  path = tmp_path / f"{route}--0"
  path.mkdir()
  (path / "rlog.zst").write_bytes(local_bytes)
  source_hash = hashlib.sha256(b"complete").hexdigest()

  def ssh(command):
    name = f"{pull_logs.REMOTE_ROOT}/{route}--0"
    output = f"{source_hash}  {name}/rlog.zst\n" if "sha256sum" in command else name + "\n"
    return subprocess.CompletedProcess([], 0, output, "")

  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))

  assert not pull_logs.pull(route, expected_segments=1)
  errors = [json.loads(line) for line in pull_logs._pull_error_log().read_text().splitlines()]
  assert "checksum" in errors[-1]["detail"]


def test_retained_rlog_checksums_preserve_an_older_local_prefix(monkeypatch, tmp_path):
  route = "0000004c--bbbbbbbbbb"
  for index in range(7):
    path = tmp_path / f"{route}--{index}"
    path.mkdir()
    (path / "rlog.zst").write_bytes(b"complete")
  digest = hashlib.sha256(b"complete").hexdigest()
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, "\n".join(f"{digest}  {pull_logs.REMOTE_ROOT}/{route}--{i}/rlog.zst" for i in (4, 5, 6)), ""))

  assert pull_logs._verify_rlog_hashes(route, [4, 5, 6]) == (True, "")
  assert pull_logs._local_segment_indices(route) == list(range(7))


@pytest.mark.parametrize("output,returncode", [("", 0), ("invalid checksum", 0), ("", 255)])
def test_pull_cannot_accept_unavailable_source_checksums(monkeypatch, tmp_path, output, returncode):
  route = "0000004c--bbbbbbbbbb"
  path = tmp_path / f"{route}--0"
  path.mkdir()
  (path / "rlog.zst").write_bytes(b"complete")

  def ssh(command):
    if "sha256sum" in command:
      return subprocess.CompletedProcess([], returncode, output, "unreachable" if returncode else "")
    return subprocess.CompletedProcess([], 0, f"{pull_logs.REMOTE_ROOT}/{route}--0\n", "")

  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))
  assert not pull_logs.pull(route, expected_segments=1)


@pytest.mark.parametrize("catalog_count", [2, 3])
def test_pull_pins_closed_source_snapshot_when_next_segment_finishes(monkeypatch, tmp_path, catalog_count):
  route = "0000004c--bbbbbbbbbb"
  digest = hashlib.sha256(b"complete").hexdigest()
  calls = []

  def ssh(command):
    if "sha256sum" in command:
      # Segment 2 finishes while the selected 0/1 snapshot is being copied.
      output = "\n".join(f"{digest}  {pull_logs.REMOTE_ROOT}/{route}--{i}/rlog.zst" for i in (0, 1, 2))
    else:
      output = "\n".join(f"{pull_logs.REMOTE_ROOT}/{route}--{i}" for i in (0, 1))
    return subprocess.CompletedProcess([], 0, output, "")

  def transfer(command, **kwargs):
    calls.append((command, kwargs))
    for name in kwargs["input"].splitlines():
      path = tmp_path / name
      path.parent.mkdir(parents=True, exist_ok=True)
      path.write_bytes(b"complete")
    return subprocess.CompletedProcess(command, 0, "", "")

  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  monkeypatch.setattr(pull_logs.subprocess, "run", transfer)
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  assert pull_logs.pull(route, expected_segments=catalog_count)
  assert len(calls) == 1
  assert calls[0][1]["input"].splitlines() == [f"{route}--0/rlog.zst", f"{route}--1/rlog.zst"]
  assert pull_logs._local_segment_indices(route) == [0, 1]


def test_pull_rejects_existing_unverified_tail_outside_closed_snapshot(monkeypatch, tmp_path):
  route = "0000004c--bbbbbbbbbb"
  for i in (0, 1):
    path = tmp_path / f"{route}--{i}"
    path.mkdir()
    (path / "rlog.zst").write_bytes(b"partial" if i else b"complete")
  digest = hashlib.sha256(b"complete").hexdigest()

  def ssh(command):
    path = f"{pull_logs.REMOTE_ROOT}/{route}--0"
    output = f"{digest}  {path}/rlog.zst\n" if "sha256sum" in command else path + "\n"
    return subprocess.CompletedProcess([], 0, output, "")

  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "", ""))
  monkeypatch.setattr(pull_logs, "PULL_ATTEMPTS", 1)
  assert not pull_logs.pull(route, expected_segments=1)
  assert (tmp_path / f"{route}--1/rlog.zst").read_bytes() == b"partial"


def test_transfer_and_checksum_inventory_require_logger_lock_absence(monkeypatch, tmp_path):
  route = "0000004c--bbbbbbbbbb"
  digest = hashlib.sha256(b"complete").hexdigest()
  path = tmp_path / f"{route}--0"
  path.mkdir()
  (path / "rlog.zst").write_bytes(b"complete")
  commands = []

  def ssh(command):
    commands.append(command)
    source = f"{pull_logs.REMOTE_ROOT}/{route}--0"
    output = (f"{digest}  {source}/rlog.zst\n" if "sha256sum" in command else
              f"1.0 {source}\n" if "%T@" in command else source + "\n")
    return subprocess.CompletedProcess([], 0, output, "")

  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  pull_logs.remote_routes()
  pull_logs._remote_segment_indices(route)
  assert pull_logs._verify_rlog_hashes(route, [0]) == (True, "")
  assert len(commands) == 3
  assert commands[-1].startswith("nice -n 19 ionice -c 3 find ")
  # Every acquisition inventory excludes the logger-owned active segment.
  for command in commands:
    assert "-execdir /bin/test ! -e ./rlog.lock" in command
  # Exercise the same logger-owned condition on real directories, without GNU find on this host.
  (path / "rlog.lock").touch()
  assert subprocess.run(["/bin/test", "!", "-e", "./rlog.lock"], cwd=path).returncode == 1
  (path / "rlog.lock").unlink()
  assert subprocess.run(["/bin/test", "!", "-e", "./rlog.lock"], cwd=path).returncode == 0


def test_rsync_does_not_copy_newly_closed_files_outside_snapshot(monkeypatch, tmp_path):
  import shutil

  if not shutil.which("rsync"):
    pytest.skip("rsync is required for the transfer integration check")
  route = "0000004c--bbbbbbbbbb"
  remote, local = tmp_path / "remote", tmp_path / "local"
  remote.mkdir()
  local.mkdir()
  for i in (0, 1):
    path = remote / f"{route}--{i}"
    path.mkdir()
    (path / "rlog.zst").write_bytes(b"complete")
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", local)
  command = pull_logs._pull_command()
  assert "--rsync-path=nice -n 19 ionice -c 3 rsync" in command
  # The local fixture uses macOS rsync; the Linux remote priority policy is asserted above.
  command[command.index("--rsync-path=nice -n 19 ionice -c 3 rsync")] = "--rsync-path=rsync"
  command[-2] = str(remote) + "/"  # Local source exercises rsync; no SSH or device access.
  result = subprocess.run(command, input=f"{route}--0/rlog.zst\n", text=True, capture_output=True)
  assert result.returncode == 0, result.stderr
  assert (local / f"{route}--0/rlog.zst").read_bytes() == b"complete"
  assert not (local / f"{route}--1/rlog.zst").exists()


def test_local_catalog_does_not_validate_an_open_tail_via_its_closed_prefix(monkeypatch, tmp_path):
  route, other = "0000004c--bbbbbbbbbb", "0000004d--cccccccccc"
  for name in (f"{route}--0", f"{route}--1", f"{other}--0", "invalid--0", f"{other}--1.partial"):
    directory = tmp_path / name
    directory.mkdir()
    (directory / "rlog.zst").write_bytes(b"rlog")
  (tmp_path / f"{route}--1/rlog.lock").touch()
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  routes, available = pull_logs.local_routes()
  assert available == {other: {0}}
  assert [(rid, count) for rid, _, count in routes] == [(other, 1)]


def test_local_check_cleans_up_without_connecting_to_device(monkeypatch, tmp_path):
  evidence = tmp_path / "evidence"
  evidence.mkdir()
  root = tmp_path / "rlogs"
  root.mkdir()
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: evidence)
  monkeypatch.setattr(pull_logs, "rlog_root", lambda: root)
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: pytest.fail("local check used SSH"))
  calls = []
  monkeypatch.setattr(pull_logs, "enforce", lambda *args, **kwargs: calls.append("cleanup"))
  monkeypatch.setattr(pull_logs, "local_routes", lambda: (calls.append("inventory") or ([], {})))
  monkeypatch.setattr(sys, "argv", ["pull_logs.py", "--local", "--all-new", "--list"])
  pull_logs.main()
  assert calls == ["cleanup", "inventory"]




def test_over_budget_list_still_reports_synced_routes_without_contacting_device(monkeypatch, tmp_path, capsys):
  evidence = tmp_path / "evidence"
  evidence.mkdir()
  root = tmp_path / "rlogs"
  route = "0000004c--bbbbbbbbbb"
  segment = root / f"{route}--0"
  segment.mkdir(parents=True)
  (segment / "rlog.zst").write_bytes(b"closed rlog")
  (evidence / "rlog-retention-policy.json").write_text(json.dumps({
    "budget_bytes": 10, "retention_days": 30, "protected_routes": {}}))
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: evidence)
  monkeypatch.setattr(pull_logs, "rlog_root", lambda: root)
  monkeypatch.setattr(pull_logs, "_ssh", lambda *_: pytest.fail("archive preview contacted the device"))
  monkeypatch.setattr(pull_logs, "validate", lambda *_: pytest.fail("archive preview validated a route"))
  monkeypatch.setattr(sys, "argv", ["pull_logs.py", "--all-new", "--list", "--device-fallback"])
  pull_logs.main()
  output = capsys.readouterr()
  assert route in output.out
  assert "archive cap" in output.err
  assert (segment / "rlog.zst").read_bytes() == b"closed rlog"


def test_capacity_refuses_rsync_and_retries_when_source_will_not_fit(monkeypatch, tmp_path):
  route = "0000004c--bbbbbbbbbb"
  evidence = tmp_path / "evidence"
  evidence.mkdir()
  (evidence / "rlog-retention-policy.json").write_text(json.dumps({
    "budget_bytes": 10, "retention_days": 30, "protected_routes": {}}))
  root = tmp_path / "rlogs"
  root.mkdir()
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", root)
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: evidence)
  monkeypatch.setattr(pull_logs, "_reserve_download", RESERVE_DOWNLOAD)
  monkeypatch.setattr(pull_logs, "_remote_segment_indices", lambda _: [0])
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, f"11 {pull_logs.REMOTE_ROOT}/{route}--0\n", ""))
  monkeypatch.setattr(pull_logs.subprocess, "run", lambda *a, **kw: pytest.fail("over-budget rsync started"))
  monkeypatch.setattr(pull_logs.time, "sleep", lambda _: pytest.fail("capacity refusal retried"))
  assert not pull_logs.pull(route)
  assert not list(root.glob("*/rlog.zst"))


def test_size_reservation_covers_only_the_fixed_closed_snapshot(monkeypatch, tmp_path):
  route = "0000004c--bbbbbbbbbb"
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", tmp_path)
  monkeypatch.setattr(pull_logs, "_ssh", lambda _: subprocess.CompletedProcess(
    [], 0, f"5 {pull_logs.REMOTE_ROOT}/{route}--0\n99 {pull_logs.REMOTE_ROOT}/{route}--1\n", ""))
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: tmp_path)
  calls = []
  monkeypatch.setattr(pull_logs, "enforce", lambda *a, **kw: calls.append(kw))
  RESERVE_DOWNLOAD(route, [0])
  assert calls == [{"incoming_bytes": 5, "keep": {route}}]


def test_extending_a_route_reserves_only_new_or_nonmatching_segments(monkeypatch, tmp_path):
  route = "0000004c--bbbbbbbbbb"
  root = tmp_path / "rlogs"
  payloads = [b"verified prefix", b"replacement", b"new closed segment"]
  for index, existing in enumerate([payloads[0], b"bad prefix!"]):
    file = root / f"{route}--{index}" / "rlog.zst"
    file.parent.mkdir(parents=True)
    file.write_bytes(existing)
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", root)
  monkeypatch.setattr(pull_logs, "_reserve_download", RESERVE_DOWNLOAD)
  monkeypatch.setattr(pull_logs, "_remote_segment_indices", lambda _: [0, 1, 2])
  def ssh(command):
    if "sha256sum" in command:
      rows = [f"{hashlib.sha256(data).hexdigest()}  {pull_logs.REMOTE_ROOT}/{route}--{index}/rlog.zst"
              for index, data in enumerate(payloads)]
    else:
      rows = [f"{len(data)} {pull_logs.REMOTE_ROOT}/{route}--{index}" for index, data in enumerate(payloads)]
    return subprocess.CompletedProcess([], 0, "\n".join(rows), "")

  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  reservations = []
  monkeypatch.setattr(pull_logs, "enforce", lambda *args, **kwargs: reservations.append(kwargs["incoming_bytes"]))
  def transfer(cmd, **kwargs):
    assert kwargs["input"].splitlines() == [f"{route}--{index}/rlog.zst" for index in (1, 2)]
    for index in (1, 2):
      file = root / f"{route}--{index}" / "rlog.zst"
      file.parent.mkdir(exist_ok=True)
      file.write_bytes(payloads[index])
    return subprocess.CompletedProcess(cmd, 0, "", "")

  monkeypatch.setattr(pull_logs.subprocess, "run", transfer)
  assert pull_logs.pull(route)
  assert reservations == [sum(map(len, payloads[1:]))]


def test_failed_transfer_metadata_cannot_spend_reserved_rlog_capacity(monkeypatch, tmp_path):
  from archive_retention import budget_status
  root = tmp_path / "rlogs"
  root.mkdir()
  monkeypatch.setattr(pull_logs, "LOCAL_ROOT", root)
  pull_logs._record_pull_error("0000004c--bbbbbbbbbb", 1, 12, "disconnected", 0, 1)
  assert pull_logs._pull_error_log().parent == pull_logs.evidence_root()
  assert budget_status(root, {"budget_bytes": 1})["archive_bytes"] == 0


@pytest.mark.parametrize("options", [["--all-new"], ["--route", "0000004c--bbbbbbbbbb"], ["--since-hours", "24"],
                                     ["--all-new", "--device-fallback", "--list"]])
def test_proton_is_checked_without_device_access(monkeypatch, tmp_path, options, capsys):
  route = "0000004c--bbbbbbbbbb"
  segment = tmp_path / f"{route}--0"
  segment.mkdir()
  (segment / "rlog.zst").write_bytes(b"closed")
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: tmp_path)
  monkeypatch.setattr(pull_logs, "rlog_root", lambda: tmp_path)
  (tmp_path / "rlog-retention-policy.json").write_text(json.dumps({"budget_bytes": 1000000, "retention_days": 30, "protected_routes": {}}))
  monkeypatch.setattr(pull_logs, "_ssh", lambda *_: pytest.fail("Proton intake must not connect to the device"))
  calls = []
  monkeypatch.setattr(pull_logs, "validate", lambda rid, desc: calls.append(rid) or 0)
  monkeypatch.setattr(sys, "argv", ["pull_logs.py", *options])
  pull_logs.main()
  assert calls == ([] if "--list" in options else [route])
  assert "Archive (logs + evidence):" in capsys.readouterr().out



def test_empty_proton_archive_does_not_silently_connect(monkeypatch, tmp_path, capsys):
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: tmp_path)
  monkeypatch.setattr(pull_logs, "rlog_root", lambda: tmp_path)
  monkeypatch.setattr(pull_logs, "_ssh", lambda *_: pytest.fail("device fallback must be explicit"))
  monkeypatch.setattr(sys, "argv", ["pull_logs.py", "--all-new"])
  pull_logs.main()
  assert "check Proton synchronization" in capsys.readouterr().out



@pytest.mark.parametrize("local_indices", [[0], [0, 1]])
def test_fallback_follows_proton_and_diagnoses_before_transfer(monkeypatch, tmp_path, local_indices):
  route = "0000004c--bbbbbbbbbb"
  for index in local_indices:
    segment = tmp_path / f"{route}--{index}"
    segment.mkdir()
    (segment / "rlog.zst").write_bytes(b"closed")
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: tmp_path)
  monkeypatch.setattr(pull_logs, "rlog_root", lambda: tmp_path)
  calls = []
  monkeypatch.setattr(pull_logs, "validate", lambda rid, desc: calls.append(("validate", rid)) or 0)
  def device():
    calls.append(("device", route))
    return [(route, pull_logs.datetime.now().timestamp(), 2)], {route: {0, 1}}
  monkeypatch.setattr(pull_logs, "remote_routes", device)
  monkeypatch.setattr(pull_logs, "diagnose_upload", lambda rid, indices: calls.append(("diagnose", rid, indices)))
  monkeypatch.setattr(pull_logs, "pull", lambda rid, **kw: calls.append(("pull", rid)) or True)
  monkeypatch.setattr(sys, "argv", ["pull_logs.py", "--route", route, "--device-fallback"])
  pull_logs.main()
  expected = [("validate", route), ("device", route)]
  if local_indices == [0]:
    expected.extend([("diagnose", route, {0}), ("pull", route), ("validate", route)])
  assert calls == expected



@pytest.mark.parametrize("returncode,output", [(0, '{"state":"waiting_wifi"}'), (255, ""), (0, "invalid")])
def test_fallback_diagnosis_is_saved_even_when_probe_unavailable(monkeypatch, tmp_path, returncode, output):
  route = "0000004c--bbbbbbbbbb"
  monkeypatch.setattr(pull_logs, "evidence_root", lambda: tmp_path)
  commands = []
  def ssh(command):
    commands.append(command)
    return subprocess.CompletedProcess([], returncode, output, "")
  monkeypatch.setattr(pull_logs, "_ssh", ssh)
  row = pull_logs.diagnose_upload(route, {0, 2})
  assert row["proton_local_segments"] == [0, 2]
  assert row["uploader"] == ({"state": "waiting_wifi"} if returncode == 0 and output.startswith("{") else {"probe": "unavailable"})
  assert json.loads((tmp_path / "log-acquisition-ledger.jsonl").read_text()) == row
  assert "_uploader_snapshot" in commands[0]
  assert "proton-drive auth" not in commands[0]



def test_uploader_probe_reports_receipts_and_safe_errors_without_mutation(monkeypatch, tmp_path):
  import shutil
  import sqlite3
  import comma_log_backup as backup

  route = "0000004c--bbbbbbbbbb"
  root = tmp_path / "proton-log-backup"
  root.mkdir()
  shutil.copy(Path(backup.__file__), root / "comma_log_backup.py")
  backup.write_config(root, {"enabled": True, "destination": "/my-files/private-account/rlogs"})
  session = root / "password-store" / backup.SESSION
  session.parent.mkdir(parents=True)
  session.write_text("secret session contents")
  (root / "status.json").write_text(json.dumps({"state": "retrying", "completed": 1, "total": 2,
                                              "pending_bytes": 512, "last_success_at": 1800000000., "error": "timeout",
                                              "updated_at": pull_logs.time.monotonic()}))
  logs = tmp_path / "media/0/realdata"
  for i in range(3):
    segment = logs / f"{route}--{i}"
    segment.mkdir(parents=True)
    (segment / "rlog.zst").write_bytes(b"closed")
  (logs / f"{route}--2/rlog.lock").touch()
  with sqlite3.connect(root / "receipts.sqlite") as receipts:
    receipts.execute("CREATE TABLE receipts (namespace TEXT, segment TEXT, fingerprint TEXT, sha256 TEXT)")
    for i in (0, 1):
      source = logs / f"{route}--{i}/rlog.zst"
      receipts.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                       ("private-uid", source.parent.name, backup.fingerprint(source) if i == 0 else "old fingerprint", "digest"))
  before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
  commands = []
  def run(command, **kwargs):
    commands.append(command)
    return subprocess.CompletedProcess(command, 0, "Proton command timed out; will retry\nsecret client output", "")
  import shutil
  monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
  monkeypatch.setattr(pull_logs.subprocess, "run", run)
  result = pull_logs._uploader_snapshot(route, root)
  assert result["installed"] and result["enabled"] and result["saved_session"] and result["service_active"]
  assert result["state"] == "retrying" and result["completed"] == 1 and result["total"] == 2
  assert result["pending_bytes"] == 512 and result["last_success_at"] == 1800000000. and result["error"] == "timeout"
  assert sorted(result["closed_segments"]) == [0, 1] and result["open_segments"] == [2]
  assert result["receipted_segments"] == [0]
  assert result["recent_errors"] == ["Proton command timed out; will retry"]
  assert not any(word in json.dumps(result) for word in ("secret", "private-account", "private-uid"))
  assert {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
  assert [command[0] for command in commands] == ["systemctl", "journalctl"]


def test_uploader_probe_falls_back_to_pgrep_and_rsyslog_on_agnos21(tmp_path, monkeypatch):
  import shutil
  route = "0000004c--aaaaaaaaaa"
  root = tmp_path / "proton-log-backup"
  root.mkdir()
  (root / "comma_log_backup.py").write_text(
    """def read_config(r): return {'enabled': True}
def has_session(r): return True
def fingerprint(p): return 'fp'
"""
  )
  (root / "status.json").write_text(json.dumps({"state": "waiting_wifi"}))
  commands = []
  def run(command, **kwargs):
    commands.append(command)
    return subprocess.CompletedProcess(command, 0, "1234\n", "")
  monkeypatch.setattr(shutil, "which", lambda _name: None)
  monkeypatch.setattr(pull_logs.subprocess, "run", run)
  result = pull_logs._uploader_snapshot(route, root)
  assert result["service_active"] is True
  assert result["state"] == "waiting_wifi"
  assert [command[0] for command in commands] == ["pgrep"]
  assert isinstance(result["journal_available"], bool)



def test_uploader_probe_handles_absent_installation(tmp_path):
  assert pull_logs._uploader_snapshot("0000004c--bbbbbbbbbb", tmp_path) == {"installed": False}
