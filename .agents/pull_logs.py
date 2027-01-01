#!/usr/bin/env python3
"""Validate private full-rate rlogs from Proton first; use SSH only for explicit fallback.

Usage modes:
    .venv/bin/python .agents/pull_logs.py --route ROUTE_ID ["note"]
    .venv/bin/python .agents/pull_logs.py --since-hours 48 ["note"]     # everything new
    .venv/bin/python .agents/pull_logs.py --all-new ["note"]             # every available route not in ledger

The default reads the Proton-synchronized archive without connecting to the car.
If an expected drive or segment is unavailable, check Mac synchronization, then add
--device-fallback to inspect the uploader and retrieve missing device logs. A missing
local file alone does not prove that it is missing from the cloud. Qlogs are too
decimated for transition and jerk metrics.
Only segments without the logger-owned rlog.lock are selected. Transfers and hash checks
use that fixed snapshot; newly closed segments wait for the next pull.
Retained contiguous suffixes are usable when their transfer matches the device inventory;
validation records their available segment extent rather than implying a whole drive.

Device host comes from $COMMA_SSH or $ODYSSEY_DEVICE. Private rlogs and the
ledger are found under the active Proton Drive folder in ~/Library/CloudStorage.
"""
import argparse
import hashlib
import inspect
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from private_paths import evidence_path, evidence_root, rlog_root
from archive_retention import ArchiveFull, archive_lock, enforce, read_policy

AGENTS = Path(__file__).resolve().parent
REPO = AGENTS.parent
LEDGER = evidence_path("log-validation-ledger.jsonl")
DEVICE = os.environ.get("COMMA_SSH") or (f"comma@{os.environ['ODYSSEY_DEVICE']}" if os.environ.get("ODYSSEY_DEVICE") else "")
REMOTE_ROOT = "/data/media/0/realdata"
try:
  LOCAL_ROOT = rlog_root()
except (FileNotFoundError, PermissionError):
  LOCAL_ROOT = Path.home() / ".comma/media/0/realdata"  # pure tests can import without Proton Drive
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
            "-o", "LogLevel=ERROR"]
LOGID_RE = re.compile(r"[0-9a-f]{8}--[0-9a-f]+")
PULL_ATTEMPTS = 3
PULL_RETRY_DELAYS = (2, 5)
CLOSED_RLOG_FILTER = r"-execdir /bin/test ! -e ./rlog.lock \;"


def _ssh(cmd):
  if not DEVICE:
    sys.exit("Set COMMA_SSH=comma@<device-address> or ODYSSEY_DEVICE=<device-address> before pulling logs")
  return subprocess.run(["ssh", *SSH_OPTS, DEVICE, cmd], capture_output=True, text=True, timeout=120)


def remote_routes():
  """Retained route catalog, including unclosed segments that are not yet validated."""
  r = _ssh(f"find {REMOTE_ROOT} -mindepth 2 -maxdepth 2 -type f -name rlog.zst {CLOSED_RLOG_FILTER} -printf '%T@ %h\\n'")
  if r.returncode != 0:
    sys.exit(f"cannot reach {DEVICE}: {r.stderr.strip() or 'ssh failed'}\n" +
             "Is the device powered and on wifi? Override with COMMA_SSH=user@ip")
  newest, retained = {}, {}
  for line in r.stdout.splitlines():
    parts = line.split()
    if len(parts) != 2:
      continue
    ts, name = float(parts[0]), Path(parts[1]).name
    m = LOGID_RE.match(name)
    if not m:
      continue
    try:
      index = int(name.rsplit("--", 1)[-1])
    except ValueError:
      continue
    rid = m.group(0)
    newest[rid] = max(newest.get(rid, 0), ts)
    retained.setdefault(rid, set()).add(index)
  routes = sorted(((rid, newest[rid], len(indices)) for rid, indices in retained.items()), key=lambda x: -x[1])
  return routes, retained


def local_routes():
  """Catalog the Proton mirror, including files that File Provider must hydrate on read."""
  newest, available, locked = {}, {}, set()
  for path in LOCAL_ROOT.glob("*/rlog.zst"):
    match = re.fullmatch(r"([0-9a-f]{8}--[0-9a-f]+)--(\d+)", path.parent.name)
    if not match or not path.is_file():
      continue
    rid, index = match[1], int(match[2])
    if (path.parent / "rlog.lock").exists():
      locked.add(rid)
      continue
    newest[rid] = max(newest.get(rid, 0), path.stat().st_mtime)
    available.setdefault(rid, set()).add(index)
  # Validation reads a route's files together; never include a locked tail via a closed prefix.
  for rid in locked:
    available.pop(rid, None)
  routes = sorted(((rid, newest[rid], len(indices)) for rid, indices in available.items()), key=lambda row: -row[1])
  return routes, available


def _uploader_snapshot(rid, root="/data/proton-log-backup"):
  """Read-only device probe, sent over stdin; return no credentials or raw client output."""
  import json
  import math
  import runpy
  import shutil
  import sqlite3
  import subprocess
  import time
  import types
  from pathlib import Path

  root = Path(root)
  script = root / "comma_log_backup.py"
  if not script.is_file():
    return {"installed": False}
  backup = types.SimpleNamespace(**runpy.run_path(str(script)))
  result = {"installed": True, "enabled": backup.read_config(root) is not None,
            "saved_session": backup.has_session(root)}
  if shutil.which("systemctl"):
    service = subprocess.run(["systemctl", "is-active", "proton-log-backup.service"], capture_output=True, text=True, timeout=10)
    result["service_active"] = service.returncode == 0
  else:
    try:
      service = subprocess.run(["pgrep", "-f", "/data/proton-log-backup/comma_log_backup.py"], capture_output=True, text=True, timeout=10)
      result["service_active"] = service.returncode == 0
    except OSError:
      result["service_active"] = False
  try:
    status = json.loads((root / "status.json").read_text())
    states = {"checking", "uploading", "complete", "pending", "disabled", "waiting_wifi", "sign_in", "retrying"}
    result["state"] = status.get("state") if status.get("state") in states else "unknown"
    for key in ("completed", "total", "pending_bytes"):
      if type(status.get(key)) is int:
        result[key] = status[key]
    success = status.get("last_success_at")
    if type(success) in (int, float) and math.isfinite(success) and success > 0:
      result["last_success_at"] = success
    if status.get("error") in {"timeout", "proton_unavailable", "metadata", "content_mismatch",
                               "local_storage", "receipt_storage", "upload_failed"}:
      result["error"] = status["error"]
    if type(status.get("updated_at")) in (int, float):
      result["heartbeat_age_s"] = round(time.monotonic() - status["updated_at"], 1)
  except (OSError, ValueError, AttributeError):
    result["state"] = "unavailable"
  result["closed_segments"], result["open_segments"], result["receipted_segments"] = [], [], []
  receipts = None
  try:
    if (root / "receipts.sqlite").is_file():
      receipts = sqlite3.connect(f"file:{root}/receipts.sqlite?mode=ro", uri=True)
    for source in root.parent.joinpath("media/0/realdata").glob(f"{rid}--*/rlog.zst"):
      index = int(source.parent.name.rsplit("--", 1)[1])
      if (source.parent / "rlog.lock").exists():
        result["open_segments"].append(index)
        continue
      result["closed_segments"].append(index)
      # A matching receipt proves a past upload check, not current cloud presence or Mac sync.
      if receipts and receipts.execute("SELECT 1 FROM receipts WHERE segment=? AND fingerprint=?",
                                       (source.parent.name, backup.fingerprint(source))).fetchone():
        result["receipted_segments"].append(index)
  except (OSError, ValueError, sqlite3.Error):
    result["receipt_check"] = "unavailable"
  finally:
    if receipts:
      receipts.close()
  # Never save raw CLI/journal text. These are the worker's fixed, credential-free errors.
  errors = ("Proton command timed out; will retry", "Proton unavailable: check sign-in, connection and quota; will retry",
            "unrecognized Proton metadata; leaving backup unconfirmed", "remote rlog digest differs; leaving backup unconfirmed",
            "Upload failed; will retry")
  if shutil.which("journalctl"):
    journal = subprocess.run(["journalctl", "-u", "proton-log-backup.service", "-n", "40", "--no-pager", "-o", "cat"],
                             capture_output=True, text=True, timeout=10)
    log_text = journal.stdout
    result["journal_available"] = journal.returncode == 0
  else:
    messages = Path("/var/log/messages")
    try:
      lines = [line for line in messages.read_text(errors="replace").splitlines()[-500:] if "proton-log-backup" in line]
      log_text = "\n".join(lines[-40:])
      result["journal_available"] = True
    except OSError:
      log_text = ""
      result["journal_available"] = False
  result["recent_errors"] = [message for message in errors if message in log_text]
  return result


def diagnose_upload(rid, local_indices):
  """Keep a private receipt before fallback, including unavailable/ambiguous diagnoses."""
  script = inspect.getsource(_uploader_snapshot) + f"\nprint(__import__('json').dumps(_uploader_snapshot({rid!r})))\n"
  try:
    result = _ssh("python3 - <<'PROTON_DIAGNOSTIC'\n" + script + "PROTON_DIAGNOSTIC")
    status = json.loads(result.stdout) if result.returncode == 0 else {"probe": "unavailable"}
  except (OSError, ValueError, subprocess.TimeoutExpired):
    status = {"probe": "unavailable"}
  row = {"date": datetime.now().astimezone().isoformat(), "route": rid,
         "proton_local_segments": sorted(local_indices), "uploader": status}
  path = evidence_root() / "log-acquisition-ledger.jsonl"
  with path.open("a") as stream:
    stream.write(json.dumps(row) + "\n")
  print(f"  uploader diagnostic: {json.dumps(status, sort_keys=True)}")
  print("  A device receipt is a past cloud verification; missing Mac files can also mean sync lag or later cloud deletion.")
  return row


def ledger_routes(retained=None):
  """Validated route ids, optionally requiring coverage of every currently retained segment."""
  if not LEDGER.exists():
    return set()
  out = set()
  for line in LEDGER.read_text().splitlines():
    if not line.strip():
      continue
    row = json.loads(line)
    m = LOGID_RE.search(row.get("route", ""))
    if m:
      rid = m.group(0)
      if retained is not None and rid in retained:
        coverage = row.get("local_segment_coverage")
        if not coverage:
          continue
        validated = set(range(coverage["first"], coverage["last"] + 1)) - set(coverage["missing_between"])
        if not retained[rid] <= validated:
          continue
      out.add(rid)
  return out


def _pull_error_log():
  return evidence_root() / "log-pull-errors.jsonl"


def _record_pull_error(rid, attempt, returncode, detail, completed, expected):
  row = {
    "date": datetime.now().astimezone().isoformat(),
    "route": rid,
    "attempt": attempt,
    "returncode": returncode,
    "detail": detail,
    "completed_segments": completed,
    "expected_segments": expected,
  }
  with _pull_error_log().open("a") as f:
    f.write(json.dumps(row) + "\n")


def _local_segment_indices(rid):
  """Return complete local segment numbers, excluding interrupted partial directories."""
  indices = set()
  for rlog in LOCAL_ROOT.glob(f"{rid}--*/rlog.zst"):
    if not rlog.is_file():
      continue
    try:
      indices.add(int(rlog.parent.name.rsplit("--", 1)[-1]))
    except ValueError:
      continue
  return sorted(indices)


def _local_rlog_count(rid):
  return len(_local_segment_indices(rid))


def _remote_segment_indices(rid):
  """Read currently retained rlogs, rather than assuming every route still starts at zero."""
  pattern = shlex.quote(f"{REMOTE_ROOT}/{rid}--*/rlog.zst")
  result = _ssh(f"find {REMOTE_ROOT} -mindepth 2 -maxdepth 2 -type f -path {pattern} {CLOSED_RLOG_FILTER} -printf '%h\\n'")
  if result.returncode:
    raise RuntimeError(result.stderr.strip() or "cannot read retained rlog inventory")
  names = (Path(line).name for line in result.stdout.splitlines())
  indices = sorted({int(name.rsplit("--", 1)[1]) for name in names
                    if re.fullmatch(re.escape(rid) + r"--\d+", name)})
  if not indices:
    raise RuntimeError("no closed rlogs in remote inventory")
  return indices


def _remote_rlog_hashes(rid, retained):
  pattern = shlex.quote(f"{REMOTE_ROOT}/{rid}--*/rlog.zst")
  result = _ssh(f"nice -n 19 ionice -c 3 find {REMOTE_ROOT} -mindepth 2 -maxdepth 2 " +
                f"-type f -path {pattern} {CLOSED_RLOG_FILTER} -exec sha256sum {{}} +")
  if result.returncode:
    raise RuntimeError(result.stderr.strip() or "cannot read retained rlog checksums")
  hashes = {}
  for line in result.stdout.splitlines():
    parts = line.split(maxsplit=1)
    if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
      raise RuntimeError("invalid retained rlog checksum inventory")
    source = Path(parts[1].strip())
    if source.name != "rlog.zst" or not re.fullmatch(re.escape(rid) + r"--\d+", source.parent.name):
      raise RuntimeError("unexpected file in retained rlog checksum inventory")
    index = int(source.parent.name.rsplit("--", 1)[1])
    if index not in retained:
      continue  # The route may have closed another segment after this snapshot.
    if index in hashes:
      raise RuntimeError("duplicate retained rlog checksum")
    hashes[index] = parts[0]
  if set(hashes) != set(retained):
    raise RuntimeError("retained rlog checksum inventory changed or is incomplete")
  return hashes


def _rlog_hash(rid, index):
  path = LOCAL_ROOT / f"{rid}--{index}" / "rlog.zst"
  with path.open("rb") as stream:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify_rlog_hashes(rid, retained):
  """Verify retained source bytes; older local-only segments are not requalified."""
  for index, source_hash in _remote_rlog_hashes(rid, retained).items():
    try:
      digest = _rlog_hash(rid, index)
    except OSError as e:
      raise RuntimeError(f"cannot checksum local rlog {index}: {e}") from e
    if digest != source_hash:
      return False, f"rlog checksum mismatch in segment {index}"
  return True, ""


def _local_segments_contiguous(rid, expected_indices=None):
  """Reject transfer omissions and interior gaps; allow a verified retained suffix."""
  indices = _local_segment_indices(rid)
  if not indices:
    return False, "no complete rlog"
  if expected_indices is None and indices[0] != 0:
    return False, f"segment sequence starts at {indices[0]}, expected 0"
  expected = list(range(indices[0], indices[-1] + 1))
  if indices != expected:
    missing = [str(i) for i in expected if i not in set(indices)]
    preview = ",".join(missing[:8]) + (",..." if len(missing) > 8 else "")
    return False, f"non-contiguous local segments; missing {preview}"
  if expected_indices is not None:
    missing = sorted(set(expected_indices) - set(indices))
    if missing:
      return False, f"missing retained segment(s): {','.join(map(str, missing[:8]))}"
    if expected_indices and indices[-1] > max(expected_indices):
      return False, "unverified local tail extends beyond the closed source snapshot"
  return True, ""


def _select_routes(routes, done, *, since_hours=None, all_new=False):
  """Select unvalidated device routes, either by age or across the full retained inventory."""
  if all_new:
    targets = [(rid, timestamp, segments) for rid, timestamp, segments in routes if rid not in done]
    skipped = [rid for rid, _, _ in routes if rid in done]
    return targets, skipped, "retained"

  assert since_hours is not None
  cutoff = datetime.now().timestamp() - since_hours * 3600
  targets = [(rid, timestamp, segments) for rid, timestamp, segments in routes
             if timestamp >= cutoff and rid not in done]
  skipped = [rid for rid, timestamp, _ in routes if timestamp >= cutoff and rid in done]
  return targets, skipped, f"within {since_hours:g}h"


def _selection_summary(route_count, recent, scope, targets, skipped, *, redo=False, source="device"):
  """Describe selected versus already-validated routes without implying no routes were recorded."""
  selected_label = "selected" if redo else "not yet validated"
  return (f"{source} has {route_count} route(s); {recent} {scope}: " +
          f"{len(targets)} {selected_label}, {len(skipped)} already validated")


def _pull_command():
  return ["rsync", "-a", "-R", "--files-from=-", "--checksum", "--partial", "--partial-dir=.rsync-partial", "--timeout=60",
          "--rsync-path=nice -n 19 ionice -c 3 rsync",
          "-e", "ssh " + " ".join(SSH_OPTS),
          f"{DEVICE}:{REMOTE_ROOT}/", str(LOCAL_ROOT) + "/"]


def _reserve_download(rid, retained):
  pattern = shlex.quote(f"{REMOTE_ROOT}/{rid}--*/rlog.zst")
  result = _ssh(f"find {REMOTE_ROOT} -mindepth 2 -maxdepth 2 -type f -path {pattern} " +
                f"{CLOSED_RLOG_FILTER} -printf '%s %h\\n'")
  if result.returncode:
    raise RuntimeError("cannot reserve space without closed-source file sizes")
  sizes = {}
  for line in result.stdout.splitlines():
    size, path = line.split(maxsplit=1)
    match = re.fullmatch(re.escape(rid) + r"--(\d+)", Path(path).name)
    if not match or not size.isdecimal():
      raise RuntimeError("invalid closed-source size inventory")
    index = int(match[1])
    if index in sizes:
      raise RuntimeError("duplicate closed-source size")
    sizes[index] = int(size)
  if not set(retained) <= sizes.keys():
    raise RuntimeError("closed-source size inventory changed")
  verified = set()
  existing = set(_local_segment_indices(rid)) & set(retained)
  if existing:
    hashes = _remote_rlog_hashes(rid, retained)
    for index in existing:
      try:
        if _rlog_hash(rid, index) == hashes[index]:
          verified.add(index)
      except OSError:
        continue
  pending = [index for index in retained if index not in verified]
  evidence = evidence_root()
  enforce(LOCAL_ROOT, evidence, incoming_bytes=sum(sizes[index] for index in pending), keep={rid})
  return pending


def pull(rid, expected_segments=None):
  """Rsync one route's rlogs with bounded, resumable retries."""
  LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
  # CUSTOM TOOLING: keep interrupted rlogs outside their final path, retry the Wi-Fi/SSH stalls
  # observed on 2026-08-02, and retain the exact rsync failure for the next diagnosis.
  cmd = _pull_command()
  for attempt in range(1, PULL_ATTEMPTS + 1):
    result = None
    try:
      retained = _remote_segment_indices(rid)
      print(f"  closed source snapshot: segments {retained[0]}–{retained[-1]} ({len(retained)} files)", flush=True)
      pending = _reserve_download(rid, retained)
      if pending:
        files = "".join(f"{rid}--{index}/rlog.zst\n" for index in pending)
        result = subprocess.run(cmd, input=files, capture_output=True, text=True)
      else:
        result = subprocess.CompletedProcess(cmd, 0, "", "")
      contiguous, completeness_detail = _local_segments_contiguous(rid, expected_indices=retained)
      if result.returncode == 0 and contiguous:
        contiguous, completeness_detail = _verify_rlog_hashes(rid, retained)
    except ArchiveFull as error:
      print(f"  download refused: {error}")
      return False
    except (RuntimeError, subprocess.TimeoutExpired) as e:
      contiguous, completeness_detail = False, str(e)
    completed = _local_rlog_count(rid)
    enough = contiguous and completed > 0
    if result is not None and result.returncode == 0 and enough:
      indices = _local_segment_indices(rid)
      if indices[0] != 0:
        print(f"  partial route: retained segments {indices[0]}–{indices[-1]}; initial segments unavailable")
      if attempt > 1:
        print(f"  pull recovered on attempt {attempt}/{PULL_ATTEMPTS}")
      return True

    detail = (result.stderr.strip() or result.stdout.strip()) if result is not None else ""
    detail = detail or completeness_detail or "rsync completed without an rlog"
    returncode = result.returncode if result is not None else None
    failure = f"  pull attempt {attempt}/{PULL_ATTEMPTS} failed (rsync exit {returncode}, {completed} local segment(s)): {detail}"
    print(failure)
    _record_pull_error(rid, attempt, returncode, detail, completed, expected_segments)
    if attempt < PULL_ATTEMPTS:
      delay = PULL_RETRY_DELAYS[min(attempt - 1, len(PULL_RETRY_DELAYS) - 1)]
      print(f"  retrying in {delay}s; partial data retained")
      time.sleep(delay)

  print(f"  failure details saved to {_pull_error_log()}")
  return False


def validate(rid, desc):
  # Review protection survives validation and later capacity pressure.
  evidence = evidence_root()
  policy = read_policy(evidence)
  policy['protected_routes'].setdefault(rid, 'New acquisition or revalidation; review before retirement')
  (evidence / 'rlog-retention-policy.json').write_text(json.dumps(policy, indent=2) + '\n')
  return subprocess.run([sys.executable, ".agents/validate_log.py", rid, desc],
                        cwd=REPO).returncode


def main():
  global LEDGER, LOCAL_ROOT
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  g = ap.add_mutually_exclusive_group(required=True)
  g.add_argument("--route", help="one route: bare log id or dongle/logid")
  g.add_argument("--since-hours", type=float, help="every route newer than N hours not yet in the ledger")
  g.add_argument("--all-new", action="store_true", help="every available route not yet fully covered by the ledger")
  ap.add_argument("description", nargs="?", default="", help="note for the ledger row(s)")
  ap.add_argument("--redo", action="store_true", help="include already-validated routes")
  ap.add_argument("--list", action="store_true", help="enforce the combined archive cap, then list without device contact")
  ap.add_argument("--local", action="store_true", help="use saved files without SSH (the default)")
  ap.add_argument("--device-fallback", action="store_true",
                  help="after Proton, inspect device uploads and fetch additional/missing logs over SSH")
  args = ap.parse_args()
  if args.local and args.device_fallback:
    ap.error("--local and --device-fallback are mutually exclusive")
  LEDGER = evidence_root() / "log-validation-ledger.jsonl"
  LOCAL_ROOT = rlog_root()

  route_id = None
  if args.route:
    match = LOGID_RE.search(args.route)
    if not match:
      sys.exit(f"could not parse a log id out of '{args.route}'")
    route_id = match[0]

  with archive_lock(evidence_root()):
    try:
      enforce(LOCAL_ROOT, evidence_root(), keep={route_id} if route_id else set())
    except ArchiveFull as error:
      if not args.list:
        raise
      print(error, file=sys.stderr)
    _intake(args, route_id)


def _intake(args, route_id):
  routes, available = local_routes()
  done = set() if args.redo else ledger_routes(available)
  if route_id:
    targets = [row for row in routes if row[0] == route_id]
    skipped, scope = [], "selected"
  else:
    targets, skipped, scope = _select_routes(routes, done, since_hours=args.since_hours, all_new=args.all_new)
  print(_selection_summary(len(routes), len(targets) + len(skipped), scope, targets, skipped,
                           redo=args.redo, source="Proton archive"))
  for rid, _, count in targets:
    contiguous, detail = _local_segments_contiguous(rid)
    print(f"  {rid}: {count} available segment(s)" + (f"; {detail}" if not contiguous else ""))
  print("  Archive availability is a snapshot, not proof of a whole drive or completed uploads.")
  if args.list:
    return

  failed, processed = set(), set()
  for rid, _, _ in targets:
    print(f"\n===== Proton: {rid} =====")
    if validate(rid, args.description) != 0:
      failed.add(rid)
    else:
      processed.add(rid)

  if args.device_fallback:
    print("\nChecking device only after the Proton archive; diagnosing any fallback before transfer.")
    routes, retained = remote_routes()
    done = set() if args.redo else ledger_routes(retained)
    if route_id:
      targets = [row for row in routes if row[0] == route_id]
      if not targets and route_id not in processed:
        print(f"  {route_id} is unavailable in Proton and the device catalog")
        failed.add(route_id)
    else:
      targets, _, _ = _select_routes(routes, done, since_hours=args.since_hours, all_new=args.all_new)
    for rid, _, expected_segments in targets:
      local = set(_local_segment_indices(rid))
      if retained[rid] <= local:
        if rid not in processed and rid not in failed and validate(rid, args.description) != 0:
          failed.add(rid)
        continue  # The available archive covers this device inventory; no transfer is needed.
      print(f"\n===== Device fallback: {rid} =====")
      diagnose_upload(rid, local)
      if not pull(rid, expected_segments=expected_segments) or validate(rid, args.description) != 0:
        failed.add(rid)
      else:
        failed.discard(rid)
  elif route_id and not targets:
    print(f"  {route_id} is not available in the Proton mirror")
    failed.add(route_id)

  if not args.device_fallback:
    print("\nNo device connection made. If expected logs are absent, check Proton synchronization; " +
          "use --device-fallback to investigate uploads and retrieve device logs.")

  enforce(LOCAL_ROOT, evidence_root())
  if failed:
    print(f"\n{len(failed)} route(s) failed: {', '.join(failed)}")
    sys.exit(1)


if __name__ == "__main__":
  main()
