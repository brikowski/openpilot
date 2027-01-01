import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import comma_log_backup as backup
import rlog_upload_gate as gate

DESTINATION = '/my-files/Documents/openpilot/rlogs'


@pytest.fixture
def setup(tmp_path):
  root, logs = tmp_path / 'private', tmp_path / 'logs'
  root.mkdir()
  logs.mkdir()
  backup.write_config(root, {'enabled': True, 'destination': DESTINATION})
  session = root / 'password-store' / backup.SESSION
  session.parent.mkdir(parents=True)
  session.write_bytes(b'fake encrypted session')
  job = backup.Backup(root, logs, lambda: True)
  calls = []

  class Client:
    namespace = 'volume~destination'
    remote = {}

    def info(self, path):
      calls.append(('info', path))
      if path == DESTINATION:
        return {'uid': self.namespace}
      return {'uid': path, 'activeRevision': {'claimedDigests': {'sha1': self.remote.get(path)}, 'claimedSize': len(b'full-rate evidence')}}

    def upload(self, source, destination):
      calls.append(('upload', source.parent.name))
      assert source.name == 'rlog.zst' and source.is_file()
      assert source.parent.parent == logs  # Original source, never a staged copy/link.
      self.remote.setdefault(f'{destination}/{source.parent.name}/rlog.zst',
                             hashlib.sha1(source.read_bytes()).hexdigest())

  job.client = Client()
  return SimpleNamespace(root=root, logs=logs, job=job, calls=calls, session=session)


def segment(setup, index=0):
  directory = setup.logs / f'000000aa--aabbccdd--{index}'
  directory.mkdir()
  (directory / 'rlog.zst').write_bytes(b'full-rate evidence')
  (directory / 'fcamera.hevc').write_bytes(b'video must not be uploaded')
  return directory


@pytest.mark.parametrize('condition', [
  'disabled', 'missing-config', 'invalid-config', 'missing-session', 'empty-session', 'symlink-session', 'no-wifi',
])
def test_no_cloud_calls_without_opt_in_login_and_wifi(setup, condition):
  segment(setup)
  if condition == 'disabled':
    backup.write_config(setup.root, {'enabled': False, 'destination': DESTINATION})
  elif condition == 'missing-config':
    (setup.root / 'config.json').unlink()
  elif condition == 'invalid-config':
    (setup.root / 'config.json').write_text('{')
  elif condition == 'missing-session':
    setup.session.unlink()
  elif condition == 'empty-session':
    setup.session.write_bytes(b'')
  elif condition == 'symlink-session':
    setup.session.unlink()
    setup.session.symlink_to('/etc/passwd')
  else:
    setup.job.state = lambda: False
  assert setup.job.once() == 0
  assert setup.calls == []
  assert not (setup.root / 'receipts.sqlite').exists()


@pytest.mark.parametrize('destination', ['', '/', '/my-files/', '/shared-with-me/logs', '/my-files/../logs'])
def test_invalid_destination_cannot_enable_cloud_access(setup, destination):
  backup.write_config(setup.root, {'enabled': True, 'destination': destination})
  assert setup.job.once() == 0
  assert setup.calls == []


def test_closed_rlogs_only_and_verified_receipts_skip_repeat_uploads(setup):
  closed = segment(setup)
  opened = segment(setup, 1)
  (opened / 'rlog.lock').touch()
  link = setup.logs / '000000aa--aabbccdd--2'
  link.symlink_to(closed, target_is_directory=True)
  assert setup.job.once() == 1
  assert [call for call in setup.calls if call[0] == 'upload'] == [('upload', closed.name)]
  assert setup.job.once() == 0
  assert closed.exists() and opened.exists()
  assert not list(setup.root.glob('transfer-*'))
  with sqlite3.connect(setup.root / 'receipts.sqlite') as db:
    assert db.execute('SELECT sha256 FROM receipts').fetchone()[0] == hashlib.sha256(b'full-rate evidence').hexdigest()


def test_expired_login_cannot_reach_upload(setup):
  segment(setup)

  def expired(_):
    raise backup.BackupError('not signed in')

  setup.job.client.info = expired
  with pytest.raises(backup.BackupError, match='not signed in'):
    setup.job.once()
  assert setup.calls == []


def test_mismatched_remote_content_never_receipted_or_overwritten(setup):
  directory = segment(setup)
  path = f'{DESTINATION}/{directory.name}/rlog.zst'
  setup.job.client.remote[path] = 'wrong-digest'
  with pytest.raises(backup.BackupError, match='digest differs'):
    setup.job.once()
  with sqlite3.connect(setup.root / 'receipts.sqlite') as db:
    assert db.execute('SELECT COUNT(*) FROM receipts').fetchone() == (0,)
  assert setup.job.client.remote[path] == 'wrong-digest'
  assert (directory / 'rlog.zst').read_bytes() == b'full-rate evidence'


def test_interrupted_upload_retries_even_after_remote_commit(setup):
  segment(setup)
  upload = setup.job.client.upload

  def interrupted(*args):
    upload(*args)
    raise backup.BackupError('connection lost after upload')

  setup.job.client.upload = interrupted
  with pytest.raises(backup.BackupError):
    setup.job.once()
  setup.job.client.upload = upload
  assert setup.job.once() == 1
  assert setup.job.once() == 0


def test_other_account_or_folder_does_not_reuse_receipts(setup):
  segment(setup)
  assert setup.job.once() == 1
  setup.job.client.namespace = 'another-account~another-folder'
  assert setup.job.once() == 1


def test_progress_counts_only_confirmed_backups_and_finishes_at_total(setup, monkeypatch):
  monkeypatch.setattr(backup.time, 'time', lambda: 1800000000.)
  segment(setup)
  segment(setup, 1)
  snapshots = []
  upload = setup.job.client.upload

  def observe(source, destination):
    snapshots.append(json.loads((setup.root / 'status.json').read_text()))
    upload(source, destination)

  setup.job.client.upload = observe
  assert setup.job.once() == 2
  assert [(row['state'], row['completed'], row['total']) for row in snapshots] == [('uploading', 0, 2), ('uploading', 1, 2)]
  final = json.loads((setup.root / 'status.json').read_text())
  assert (final['state'], final['completed'], final['total']) == ('complete', 2, 2)
  assert [row['pending_bytes'] for row in snapshots] == [36, 18]
  assert final['pending_bytes'] == 0
  assert snapshots[0]['last_success_at'] is None
  assert snapshots[1]['last_success_at'] == final['last_success_at'] == 1800000000.
  assert final['error'] is None
  assert set(final) == {'version', 'updated_at', 'state', 'completed', 'total', 'pending_bytes', 'last_success_at', 'error'}
  assert setup.job.once() == 0
  assert json.loads((setup.root / 'status.json').read_text())['state'] == 'complete'


def test_failed_transfer_reports_retrying_without_claiming_completion(setup, monkeypatch):
  segment(setup)

  def failed(*_):
    raise backup.BackupError('connection failed', code='proton_unavailable')

  setup.job.client.upload = failed
  monkeypatch.setattr(backup, 'ROOT', setup.root)
  monkeypatch.setattr(backup, 'LiveState', lambda: None)
  monkeypatch.setattr(backup, 'Backup', lambda *args: setup.job)
  monkeypatch.setattr(sys, 'argv', ['backup', 'once'])
  with pytest.raises(SystemExit) as error:
    backup.main()
  assert error.value.code == 1
  final = json.loads((setup.root / 'status.json').read_text())
  assert (final['state'], final['completed'], final['total']) == ('retrying', 0, 1)
  assert final['pending_bytes'] == len(b'full-rate evidence')
  assert final['last_success_at'] is None
  assert final['error'] == 'proton_unavailable'


@pytest.mark.parametrize('reason', ['disabled', 'sign_in', 'waiting_wifi'])
def test_waiting_reason_is_reported_without_cloud_activity(setup, reason):
  if reason == 'disabled':
    backup.write_config(setup.root, {'enabled': False, 'destination': DESTINATION})
  elif reason == 'sign_in':
    setup.session.unlink()
  else:
    setup.job.state = lambda: False
  assert setup.job.once() == 0
  assert json.loads((setup.root / 'status.json').read_text())['state'] == reason
  assert setup.calls == []


def test_status_write_failure_does_not_stop_backups(setup, monkeypatch):
  segment(setup)

  def unwritable(*_):
    raise OSError('status storage unavailable')

  monkeypatch.setattr(backup, 'write_json', unwritable)
  assert setup.job.once() == 1


def test_progress_heartbeat_stays_fresh_during_long_transfers(setup, monkeypatch):
  now = [0.]
  monkeypatch.setattr(backup.time, 'monotonic', lambda: now[0])
  progress = backup.UploadProgress(setup.root)
  progress.update('uploading', completed=1, total=2)
  now[0] = 600.
  progress.update()
  final = json.loads((setup.root / 'status.json').read_text())
  assert final['updated_at'] == 600.
  assert (final['state'], final['completed'], final['total']) == ('uploading', 1, 2)


def test_source_deletion_during_backup_is_not_prevented_or_reversed(setup):
  directory = segment(setup)

  def deleted(source, destination):
    assert source.stat().st_nlink == 1
    shutil.rmtree(directory)
    raise FileNotFoundError('stock deleter removed the segment')

  setup.job.client.upload = deleted
  assert setup.job.once() == 0
  assert not directory.exists()
  assert not list(setup.root.rglob('rlog.zst'))
  with sqlite3.connect(setup.root / 'receipts.sqlite') as db:
    assert db.execute('SELECT COUNT(*) FROM receipts').fetchone() == (0,)


def test_upload_passes_only_original_rlog_and_skips_conflicts(setup, monkeypatch):
  source = segment(setup) / 'rlog.zst'
  proton = backup.Proton(setup.root, lambda: True)
  calls = []
  monkeypatch.setattr(proton, 'info', lambda _: {'uid': 'existing-folder'})
  monkeypatch.setattr(proton, 'call', lambda *args: calls.append(args))
  proton.upload(source, DESTINATION)
  assert calls == [('filesystem', 'upload', str(source), f'{DESTINATION}/{source.parent.name}',
                    '--file-conflict-strategy', 'skip', '--skip-thumbnails')]


def test_new_remote_segment_folder_is_created_before_direct_file_upload(setup, monkeypatch):
  source = segment(setup) / 'rlog.zst'
  proton = backup.Proton(setup.root, lambda: True)
  calls = []

  def missing(_):
    raise backup.BackupError('not found')

  monkeypatch.setattr(proton, 'info', missing)
  monkeypatch.setattr(proton, 'call', lambda *args: calls.append(args))
  proton.upload(source, DESTINATION)
  assert calls[0] == ('filesystem', 'create-folder', DESTINATION, source.parent.name)
  assert calls[1][0:3] == ('filesystem', 'upload', str(source))


@pytest.mark.parametrize('operation', ['download', 'delete', 'trash', 'move', 'size'])
def test_worker_permits_only_upload_and_destination_metadata(setup, monkeypatch, operation):
  proton = backup.Proton(setup.root, lambda: True)
  monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('client must not start'))
  with pytest.raises(backup.BackupError, match='only upload'):
    proton.call('filesystem', operation, DESTINATION)


def test_opt_out_during_transfer_cancels_child_process(tmp_path):
  root = tmp_path
  (root / 'bin').mkdir()
  client = root / 'bin/proton-drive'
  client.write_text(f'#!{sys.executable}\nimport time, os\nfrom pathlib import Path\n' +
                    f'Path({str(root / "child.pid")!r}).write_text(str(os.getpid()))\ntime.sleep(30)\n')
  client.chmod(0o700)
  started = time.monotonic()
  beats = []
  opted_out = []

  def allowed():
    try:
      ready = int((root / 'child.pid').read_text()) > 0
    except (FileNotFoundError, ValueError):
      ready = False
    if ready and beats:
      opted_out.append(time.monotonic())
      return False
    if time.monotonic() - started >= 30:
      pytest.fail('test client did not become ready')
    return True

  proton = backup.Proton(root, allowed, heartbeat=lambda: beats.append(True))
  with pytest.raises(backup.Paused):
    proton.call('filesystem', 'info', DESTINATION)
  assert opted_out and time.monotonic() - opted_out[0] < 7
  assert beats
  with pytest.raises(ProcessLookupError):
    os.kill(int((root / 'child.pid').read_text()), 0)


@pytest.mark.parametrize('started,network,age,valid,alive,expected', [
  (False, 'wifi', 0, True, True, True),
  (True, 'wifi', 0, True, True, True),
  (True, 'cell4G', 0, True, True, False),
  (True, 'none', 0, True, True, False),
  (True, 'wifi', 4_000_000_000, True, True, False),
  (True, 'wifi', 0, False, True, False),
  (True, 'wifi', 0, True, False, False),
])
def test_live_gate_requires_fresh_wifi_including_while_driving(monkeypatch, started, network, age, valid, alive, expected):
  gate = backup.LiveState.__new__(backup.LiveState)

  class Messages:
    def update(self, _):
      pass

    def __getitem__(self, _):
      return SimpleNamespace(started=started, networkType=network)

  gate.sm = Messages()
  gate.sm.valid = {'deviceState': valid}
  gate.sm.alive = {'deviceState': alive}
  gate.sm.logMonoTime = {'deviceState': 10_000_000_000 - age}
  monkeypatch.setattr(backup.time, 'monotonic_ns', lambda: 10_000_000_000)
  assert gate() is expected


def test_enable_requires_saved_login_before_any_client_call(setup, monkeypatch):
  setup.session.unlink()
  monkeypatch.setattr(backup, 'ROOT', setup.root)
  monkeypatch.setattr(sys, 'argv', ['backup', 'enable'])
  monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('client must not start'))
  with pytest.raises(backup.BackupError, match='sign in'):
    backup.main()


def test_last_verified_upload_survives_restart_and_receipt_only_scans(setup, monkeypatch):
  segment(setup)
  monkeypatch.setattr(backup.time, 'time', lambda: 1800000000.)
  assert setup.job.once() == 1
  progress = backup.UploadProgress(setup.root)
  assert progress.values['last_success_at'] == 1800000000.
  setup.job.progress = progress
  monkeypatch.setattr(backup.time, 'time', lambda: 1800003600.)
  assert setup.job.once() == 0
  status = json.loads((setup.root / 'status.json').read_text())
  assert status['last_success_at'] == 1800000000.
  assert status['pending_bytes'] == 0


@pytest.mark.parametrize('error,code', [(OSError('private local path'), 'local_storage'),
                                       (sqlite3.Error('private receipt path'), 'receipt_storage'),
                                       (backup.BackupError('private error details'), 'upload_failed')])
def test_failure_status_reports_only_fixed_categories(setup, monkeypatch, error, code):
  def failed():
    raise error
  monkeypatch.setattr(setup.job, 'once', failed)
  monkeypatch.setattr(backup, 'ROOT', setup.root)
  monkeypatch.setattr(backup, 'LiveState', lambda: None)
  monkeypatch.setattr(backup, 'Backup', lambda *args: setup.job)
  monkeypatch.setattr(sys, 'argv', ['backup', 'once'])
  with pytest.raises(SystemExit):
    backup.main()
  status = json.loads((setup.root / 'status.json').read_text())
  assert status['error'] == code and status['last_success_at'] is None
  assert 'private' not in json.dumps(status)


def test_backup_runs_through_real_cli_subprocess_and_keeps_source_ownership(setup, monkeypatch):
  import textwrap

  cloud = setup.root.parent / 'cloud'
  destination = cloud / 'Documents/openpilot/rlogs'
  destination.mkdir(parents=True)
  monkeypatch.setenv('FAKE_PROTON_CLOUD', str(cloud))
  (setup.root / 'bin').mkdir()
  executable = setup.root / 'bin/proton-drive'
  executable.write_text(f'#!{sys.executable}\n' + textwrap.dedent('''\
    import hashlib, json, os, shutil, sys
    from pathlib import Path
    cloud = Path(os.environ['FAKE_PROTON_CLOUD'])
    args = sys.argv[1:]
    assert args[0] == 'filesystem' and args[-1] == '--json'
    def remote(path):
      return cloud / path.removeprefix('/my-files/')
    if args[1] == 'info':
      path = remote(args[2])
      if not path.exists():
        sys.exit(1)
      node = {'uid': 'volume~' + str(path.relative_to(cloud))}
      if path.is_file():
        node['activeRevision'] = {'claimedSize': path.stat().st_size,
                                 'claimedDigests': {'sha1': hashlib.sha1(path.read_bytes()).hexdigest()}}
      print(json.dumps(node))
    elif args[1] == 'create-folder':
      (remote(args[2]) / args[3]).mkdir()
      print('{}')
    elif args[1] == 'upload':
      assert args[4:8] == ['--file-conflict-strategy', 'skip', '--skip-thumbnails', '--json']
      source = Path(args[2])
      path = remote(args[3]) / source.name
      if not path.exists():
        shutil.copyfile(source, path)
      print('{}')
    else:
      raise AssertionError('forbidden operation')
    '''))
  executable.chmod(0o700)
  source = segment(setup) / 'rlog.zst'
  job = backup.Backup(setup.root, setup.logs, lambda: True)
  assert job.once() == 1
  assert (destination / source.parent.name / 'rlog.zst').read_bytes() == source.read_bytes()
  assert not list(cloud.rglob('*.hevc'))
  assert source.stat().st_nlink == 1
  assert not list(setup.root.rglob('rlog.zst'))
  status = json.loads((setup.root / 'status.json').read_text())
  assert (status['state'], status['completed'], status['total'], status['pending_bytes']) == ('complete', 1, 1, 0)
  assert job.once() == 0  # Persisted, destination-bound receipt skips the next transfer.
  shutil.rmtree(source.parent)  # Stock cleanup wins; the cloud file remains intact.
  assert job.once() == 0
  assert (destination / source.parent.name / 'rlog.zst').exists()
  backup.write_config(setup.root, {'enabled': False, 'destination': DESTINATION})
  monkeypatch.setattr(job.client, 'call', lambda *args: pytest.fail('opt-out made a cloud call'))
  assert job.once() == 0


def test_cli_subprocess_succeeds_after_parent_cwd_is_deleted(setup, tmp_path, monkeypatch):
  import textwrap

  (setup.root / 'bin').mkdir()
  executable = setup.root / 'bin/proton-drive'
  executable.write_text(f'#!{sys.executable}\n' + textwrap.dedent('''\
    import json, os
    cwd = os.getcwd()
    assert cwd == os.environ['EXPECTED_CWD'], f'{cwd!r} != {os.environ["EXPECTED_CWD"]!r}'
    print(json.dumps({'uid': 'volume~rlogs'}))
    '''))
  executable.chmod(0o700)
  old_cwd = os.getcwd()
  deleted_cwd = tmp_path / 'deleted_openpilot'
  deleted_cwd.mkdir()
  client = backup.Proton(setup.root, lambda: True)
  monkeypatch.setenv('EXPECTED_CWD', str(setup.root.resolve()))
  try:
    os.chdir(deleted_cwd)
    deleted_cwd.rmdir()
    assert client.info(DESTINATION) == {'uid': 'volume~rlogs'}
  finally:
    os.chdir(old_cwd)


def test_service_and_installer_avoid_openpilot_cwd_and_mask_background_dropin():
  agents_dir = Path(__file__).resolve().parent
  service = (agents_dir / 'proton-log-backup.service').read_text()
  installer = (agents_dir / 'install_comma_log_backup.sh').read_text()
  assert 'WorkingDirectory=/data/proton-log-backup' in service
  assert 'WorkingDirectory=/data/openpilot' not in service
  assert 'MemoryMax=512M' in service
  runner_block = installer.split("cat <<'BACKUP_RUNNER'\n", 1)[1].split('\nBACKUP_RUNNER', 1)[0]
  assert 'cd /data/proton-log-backup' in runner_block
  assert 'cd /data/openpilot' not in runner_block
  post_migrate = installer.rsplit("\nPY\n", 1)[1]
  assert 'sudo mkdir -p /run/systemd/system/proton-log-backup.service.d' in post_migrate
  assert 'sudo ln -sfn /dev/null /run/systemd/system/proton-log-backup.service.d/background.conf' in post_migrate
  assert 'set-property' not in post_migrate


def test_installer_supports_agnos21_supervise_fallback_and_migrates_continue_sh(tmp_path):
  agents_dir = Path(__file__).resolve().parent
  installer_path = agents_dir / 'install_comma_log_backup.sh'
  installer = installer_path.read_text()
  assert subprocess.run(['bash', '-n', str(installer_path)], check=False).returncode == 0

  supervise = installer.split("cat > supervise_backup.sh <<'BACKUP_SUPERVISE'\n", 1)[1].split('\nBACKUP_SUPERVISE\n', 1)[0] + '\n'
  supervise_file = tmp_path / 'supervise_backup.sh'
  supervise_file.write_text(supervise)
  assert subprocess.run(['bash', '-n', str(supervise_file)], check=False).returncode == 0
  for expected in ('flock -n 9', 'umask 077', 'ulimit -c 0', 'nice -n 19 ionice -c 3',
                   'logger -t proton-log-backup', '/data/proton-log-backup/run_backup.sh run'):
    assert expected in supervise

  post_migrate = installer.rsplit("\nPY\n", 1)[1]
  assert 'if command -v systemctl >/dev/null 2>&1; then' in post_migrate
  assert 'else\n  setsid /data/proton-log-backup/supervise_backup.sh < /dev/null >/dev/null 2>&1 &\nfi' in post_migrate

  migration_py = installer.split("sudo /usr/bin/python3 - <<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
  dual_block = """# BEGIN optional Proton log backup
if command -v systemctl >/dev/null 2>&1; then
  sudo mkdir -p /run/systemd/system/proton-log-backup.service.d
  sudo ln -sfn /dev/null /run/systemd/system/proton-log-backup.service.d/background.conf
  sudo systemctl link --runtime /data/proton-log-backup/proton-log-backup.service
  sudo systemctl start --no-block proton-log-backup.service
elif test -x /data/proton-log-backup/supervise_backup.sh; then
  setsid /data/proton-log-backup/supervise_backup.sh < /dev/null >/dev/null 2>&1 &
fi
# END optional Proton log backup

"""
  original = """# BEGIN optional Proton log backup
sudo systemctl link --runtime /data/proton-log-backup/proton-log-backup.service
sudo systemctl start --no-block proton-log-backup.service
# END optional Proton log backup

"""
  previous = original.replace(
    'sudo systemctl start --no-block',
    'sudo systemctl set-property --runtime proton-log-backup.service MemoryMax=512M\nsudo systemctl start --no-block',
  )
  systemd_only = original.replace(
    'sudo systemctl link --runtime',
    """sudo mkdir -p /run/systemd/system/proton-log-backup.service.d
sudo ln -sfn /dev/null /run/systemd/system/proton-log-backup.service.d/background.conf
sudo systemctl link --runtime""",
  )

  def run_migration(content):
    hook = tmp_path / 'continue.sh'
    hook.write_text(content)
    patched = migration_py.replace("Path('/data/continue.sh')", f"Path({str(hook)!r})")
    patched = patched.replace('os.chown(temporary, stat.st_uid, stat.st_gid)', 'pass')
    return subprocess.run([sys.executable, '-c', patched], capture_output=True, text=True), hook.read_text()

  prefix = '#!/usr/bin/env bash\n\n'
  suffix = 'cd /data/openpilot\nexec ./launch_openpilot.sh\n'
  for initial in (prefix + suffix, prefix + original + suffix, prefix + previous + suffix,
                  prefix + systemd_only + suffix, prefix + dual_block + suffix):
    result, after = run_migration(initial)
    assert result.returncode == 0, result.stderr
    assert after == prefix + dual_block + suffix

  bad_result, bad_after = run_migration(prefix + '# BEGIN optional Proton log backup\necho custom\n# END optional Proton log backup\n\n' + suffix)
  assert bad_result.returncode != 0
  assert 'unrecognized Proton backup block' in bad_result.stderr
  assert 'echo custom' in bad_after


@pytest.mark.parametrize('reported_size', [50_000_000_000, 50_000_000_001, None])
def test_upload_does_not_depend_on_archive_size(setup, monkeypatch, reported_size):
  source = segment(setup) / 'rlog.zst'

  def legacy_size(path):
    setup.calls.append(('size', path))
    if reported_size is None:
      raise backup.BackupError('size metadata unavailable', code='metadata')
    return reported_size

  monkeypatch.setattr(setup.job.client, 'archive_size', legacy_size, raising=False)
  assert setup.job.once() == 1
  assert not [call for call in setup.calls if call[0] == 'size']
  assert [call for call in setup.calls if call[0] == 'upload'] == [('upload', source.parent.name)]
  assert json.loads((setup.root / 'status.json').read_text())['state'] == 'complete'
  assert source.stat().st_nlink == 1
  assert setup.job.once() == 0


def _ssh_setup(tmp_path, destination='/srv/openpilot/rlogs', host='user@example.internal'):
  root, logs = tmp_path / 'private', tmp_path / 'logs'
  root.mkdir()
  logs.mkdir()
  backup.write_config(root, {'enabled': True, 'backend': 'ssh', 'host': host, 'destination': destination})
  key = root / 'id_ed25519_server'
  known = root / 'known_hosts'
  key.write_text('fake-private-key')
  known.write_text('example.internal ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAtest\n')
  return SimpleNamespace(root=root, logs=logs, key=key, known=known, host=host, destination=destination)


@pytest.mark.parametrize('host,destination,valid', [
  ('user@example.internal', '/srv/openpilot/rlogs', True),
  ('example.internal', '/data/rlogs', True),
  ('-oProxyCommand=id', '/srv/openpilot/rlogs', False),
  ('user@bad host', '/srv/openpilot/rlogs', False),
  ('user@example.internal;id', '/srv/openpilot/rlogs', False),
  ('user@example.internal', 'relative/path', False),
  ('user@example.internal', '/', False),
  ('user@example.internal', '/srv/../rlogs', False),
  ('user@example.internal', '/srv//rlogs', False),
  ('', '/srv/openpilot/rlogs', False),
])
def test_ssh_read_config_validation(tmp_path, host, destination, valid):
  backup.write_config(tmp_path, {'enabled': True, 'backend': 'ssh', 'host': host, 'destination': destination})
  assert (backup.read_config(tmp_path) is not None) is valid


@pytest.mark.parametrize('mutation', ['ok', 'missing-key', 'empty-key', 'symlink-key', 'missing-known', 'empty-known', 'symlink-known'])
def test_ssh_has_session_validation(tmp_path, mutation):
  env = _ssh_setup(tmp_path)
  if mutation == 'missing-key':
    env.key.unlink()
  elif mutation == 'empty-key':
    env.key.write_bytes(b'')
  elif mutation == 'symlink-key':
    env.key.unlink()
    env.key.symlink_to('/etc/hostname')
  elif mutation == 'missing-known':
    env.known.unlink()
  elif mutation == 'empty-known':
    env.known.write_bytes(b'')
  elif mutation == 'symlink-known':
    env.known.unlink()
    env.known.symlink_to('/etc/hostname')
  assert backup.has_session(env.root) is (mutation == 'ok')


def test_ssh_upload_verifies_sha256_skips_matching_and_idle_makes_no_calls(tmp_path, monkeypatch):
  env = _ssh_setup(tmp_path)
  directory = segment(SimpleNamespace(logs=env.logs))
  payload = (directory / 'rlog.zst').read_bytes()
  expected_sha = hashlib.sha256(payload).hexdigest()
  calls = []
  remote_files = {}

  def fake_info(self, path):
    calls.append(('info', path))
    return {'uid': f'ssh://{self.host}{path}'}

  def fake_file_info(self, remote_path):
    calls.append(('file_info', remote_path))
    data = remote_files.get(remote_path)
    return (len(data), hashlib.sha256(data).hexdigest()) if data is not None else None

  def fake_upload(self, source, destination):
    calls.append(('upload', source.parent.name))
    remote_files[f'{destination}/{source.parent.name}/rlog.zst'] = source.read_bytes()

  monkeypatch.setattr(backup.SshServer, 'info', fake_info)
  monkeypatch.setattr(backup.SshServer, 'file_info', fake_file_info)
  monkeypatch.setattr(backup.SshServer, 'upload', fake_upload)

  job = backup.Backup(env.root, env.logs, lambda: True)
  assert job.once() == 1
  assert [c[0] for c in calls] == ['info', 'file_info', 'upload', 'file_info']
  with sqlite3.connect(env.root / 'receipts.sqlite') as db:
    assert db.execute('SELECT namespace, segment, sha256 FROM receipts').fetchone() == (
      f'ssh://{env.host}{env.destination}', directory.name, expected_sha,
    )

  # Idle scan: all local closed rlogs have matching receipts -> zero SSH calls.
  calls.clear()
  assert job.once() == 0
  assert calls == []
  status = json.loads((env.root / 'status.json').read_text())
  assert (status['state'], status['completed'], status['total'], status['pending_bytes']) == ('complete', 1, 1, 0)

  # A new segment already present on the server with matching size+sha256 skips upload.
  second = segment(SimpleNamespace(logs=env.logs), index=1)
  remote_files[f'{env.destination}/{second.name}/rlog.zst'] = (second / 'rlog.zst').read_bytes()
  calls.clear()
  assert job.once() == 1
  assert [c[0] for c in calls] == ['info', 'file_info']

  # A mismatched server file after upload must raise content_mismatch and write no receipt.
  third = segment(SimpleNamespace(logs=env.logs), index=2)

  def corrupt_upload(self, source, destination):
    calls.append(('upload', source.parent.name))
    remote_files[f'{destination}/{source.parent.name}/rlog.zst'] = b'corrupted'

  monkeypatch.setattr(backup.SshServer, 'upload', corrupt_upload)
  with pytest.raises(backup.BackupError, match='digest differs') as err:
    job.once()
  assert err.value.code == 'content_mismatch'
  with sqlite3.connect(env.root / 'receipts.sqlite') as db:
    assert db.execute('SELECT COUNT(*) FROM receipts WHERE segment=?', (third.name,)).fetchone() == (0,)


def test_ssh_subprocess_failure_reports_upload_failed(tmp_path, monkeypatch):
  env = _ssh_setup(tmp_path)
  client = backup.SshServer(env.root, env.host, lambda: True)

  class FailedProc:
    pid = 12345
    returncode = 255

    def poll(self):
      return 255

  monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: FailedProc())
  with pytest.raises(backup.BackupError) as err:
    client.info(env.destination)
  assert err.value.code == 'upload_failed'
  assert err.value.code != 'proton_unavailable'


def test_disable_and_enable_preserve_ssh_config_and_verify_keys(tmp_path, monkeypatch):
  env = _ssh_setup(tmp_path)
  monkeypatch.setattr(backup, 'ROOT', env.root)

  # disable preserves backend, host, destination
  monkeypatch.setattr(sys, 'argv', ['backup', 'disable'])
  backup.main()
  cfg = json.loads((env.root / 'config.json').read_text())
  assert cfg == {'enabled': False, 'backend': 'ssh', 'host': env.host, 'destination': env.destination}
  assert json.loads((env.root / 'status.json').read_text())['state'] == 'disabled'

  # enable without SSH key fails before any subprocess call
  env.key.unlink()
  monkeypatch.setattr(sys, 'argv', ['backup', 'enable'])
  monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('ssh must not run without key'))
  with pytest.raises(backup.BackupError, match='id_ed25519_server'):
    backup.main()

  # enable with key calls SshServer.info and preserves backend/host/destination
  env.key.write_text('fake-private-key')
  checked = []
  monkeypatch.setattr(backup.SshServer, 'info', lambda self, path: checked.append((self.host, path)) or {'uid': f'ssh://{self.host}{path}'})
  backup.main()
  assert checked == [(env.host, env.destination)]
  cfg = json.loads((env.root / 'config.json').read_text())
  assert cfg == {'enabled': True, 'backend': 'ssh', 'host': env.host, 'destination': env.destination}


def test_rlog_upload_gate_accepts_allowed_commands(tmp_path):
  import io
  import shlex

  root = tmp_path / 'rlogs'
  root.mkdir()
  seg = '000000ae--6ecf5988fb--44'
  seg_dir = root / seg
  seg_dir.mkdir()
  rlog = seg_dir / 'rlog.zst'
  payload = b'closed-rlog-bytes'
  rlog.write_bytes(payload)
  expected_sha = hashlib.sha256(payload).hexdigest()

  # 1. Directory check
  assert gate.handle_command(f'test -d {shlex.quote(str(root))}', root) == 0

  # 2. File info (present and absent)
  q = shlex.quote(str(rlog))
  buf = io.StringIO()
  assert gate.handle_command(f"if [ -f {q} ]; then stat -c %s {q} && sha256sum {q} | awk '{{print $1}}'; fi", root, out=buf) == 0
  assert buf.getvalue() == f'{len(payload)}\n{expected_sha}\n'

  missing_q = shlex.quote(f'{root}/000000ae--6ecf5988fb--45/rlog.zst')
  buf_missing = io.StringIO()
  assert gate.handle_command(f"if [ -f {missing_q} ]; then stat -c %s {missing_q} && sha256sum {missing_q} | awk '{{print $1}}'; fi",
                             root, out=buf_missing) == 0
  assert buf_missing.getvalue() == ''

  # 3. Receive-only rsync 3.2.8 upload command creates segment dir (0700) and invokes exec_rsync
  new_seg = '000000ae--6ecf5988fb--46'
  new_parent = f'{root}/{new_seg}'
  new_file = f'{new_parent}/rlog.zst'
  invoked = []
  cmd = (f'mkdir -p {shlex.quote(new_parent)} && rsync ' +
         f'--server -logDtpre.iLsfxCIvu --timeout=60 --partial-dir .rsync-partial . {shlex.quote(new_file)}')
  rc = gate.handle_command(cmd, root, exec_rsync=lambda argv: (invoked.append(argv), 0)[1])
  assert rc == 0
  assert (root / new_seg).is_dir()
  assert invoked == [['/usr/bin/rsync', '--server', '-logDtpre.iLsfxCIvu', '--timeout=60',
                      '--partial-dir', '.rsync-partial', '.', new_file]]


@pytest.mark.parametrize('bad_cmd', [
  '',
  'id',
  '/bin/sh',
  'rm -rf /data/openpilot/rlogs',
  'test -d /etc',
  'test -d {root}\nid',
  ('if [ -f {root}/000000ae--6ecf5988fb--44/rlog.zst ]; then stat -c %s /etc/passwd && ' +
   'sha256sum {root}/000000ae--6ecf5988fb--44/rlog.zst | awk \'{{print $1}}\'; fi'),
  'if [ -f {root}/../evidence/secret ]; then stat -c %s {root}/../evidence/secret && sha256sum {root}/../evidence/secret | awk \'{{print $1}}\'; fi',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server --sender -logDtpre.iLsfxCIvu . {root}/000000ae--6ecf5988fb--44/rlog.zst',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server -logDtpre.iLsfxCIvu --delete . {root}/000000ae--6ecf5988fb--44/rlog.zst',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server -e sh . {root}/000000ae--6ecf5988fb--44/rlog.zst',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server -ve sh . {root}/000000ae--6ecf5988fb--44/rlog.zst',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server -logDtpre.iLsfxCIvu . {root}/000000ae--6ecf5988fb--45/rlog.zst',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server -logDtpre.iLsfxCIvu . {root}/000000ae--6ecf5988fb--44/fcamera.hevc',
  'mkdir -p {root}/../escape && rsync --server -logDtpre.iLsfxCIvu . {root}/../escape/rlog.zst',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server -logDtpre.iLsfxCIvu --partial-dir /tmp . {root}/000000ae--6ecf5988fb--44/rlog.zst',
  'mkdir -p {root}/000000ae--6ecf5988fb--44 && rsync --server -logDtpre.iLsfxCIvu . {root}/000000ae--6ecf5988fb--44/rlog.zst; id',
])
def test_rlog_upload_gate_rejects_forbidden_commands(tmp_path, bad_cmd):
  root = tmp_path / 'rlogs'
  root.mkdir()
  cmd = bad_cmd.format(root=root)
  assert gate.handle_command(cmd, root, exec_rsync=lambda argv: pytest.fail(f'exec_rsync called: {argv}')) == 1
