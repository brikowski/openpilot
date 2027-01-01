#!/usr/bin/env python3
"""Forced-command SSH gate restricting device uploads to closed rlog.zst files."""
import hashlib
import os
import re
import shlex
import sys
from pathlib import Path

ALLOWED_ROOT = Path('/data/openpilot/rlogs')
SEGMENT_RE = re.compile(r'^[0-9a-f]{8}--[0-9a-f]+--\d+$')
FILE_INFO_RE = re.compile(
  r"^if \[ -f (?P<p1>.+) \]; then stat -c %s (?P<p2>.+) && sha256sum (?P<p3>.+) \| awk '\{print \$1\}'; fi$"
)
SHORT_FLAGS_RE = re.compile(r'^-[a-df-zA-DF-Z0-9]+(?:e\.[a-zA-Z]+)?$')
TIMEOUT_RE = re.compile(r'^--timeout=\d+$')


def _forbid() -> int:
  sys.stderr.write('forbidden command\n')
  return 1


def _parse_rlog_path(path_str: str, root: Path) -> str | None:
  prefix = str(root) + '/'
  if not path_str.startswith(prefix):
    return None
  rel = path_str[len(prefix):]
  parts = rel.split('/')
  if len(parts) != 2 or parts[1] != 'rlog.zst' or not SEGMENT_RE.fullmatch(parts[0]):
    return None
  return parts[0]


def _validate_rsync_flags(middle: list[str]) -> bool:
  i = 0
  while i < len(middle):
    tok = middle[i]
    if tok == '--partial' or tok == '--partial-dir=.rsync-partial' or TIMEOUT_RE.fullmatch(tok):
      i += 1
    elif tok == '--partial-dir' and i + 1 < len(middle) and middle[i + 1] == '.rsync-partial':
      i += 2
    elif SHORT_FLAGS_RE.fullmatch(tok):
      i += 1
    else:
      return False
  return True


def _exec_rsync(argv: list[str]) -> int:
  os.execv('/usr/bin/rsync', argv)
  return 1  # pragma: no cover


def handle_command(cmd: str, root: Path = ALLOWED_ROOT, *, exec_rsync=_exec_rsync, out=None) -> int:
  if not cmd or '\n' in cmd or '\r' in cmd or '\x00' in cmd:
    return _forbid()
  if out is None:
    out = sys.stdout

  # 1. Destination directory check.
  if cmd == f'test -d {shlex.quote(str(root))}':
    return 0 if root.is_dir() and not root.is_symlink() else 1

  # 2. Single rlog.zst metadata + SHA-256 query.
  match = FILE_INFO_RE.fullmatch(cmd)
  if match is not None:
    p1, p2, p3 = match.group('p1', 'p2', 'p3')
    if p1 != p2 or p1 != p3:
      return _forbid()
    try:
      parts = shlex.split(p1)
    except ValueError:
      return _forbid()
    if len(parts) != 1 or p1 != shlex.quote(parts[0]):
      return _forbid()
    seg = _parse_rlog_path(parts[0], root)
    if seg is None:
      return _forbid()
    target = root / seg / 'rlog.zst'
    if target.is_file() and not target.is_symlink():
      with target.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
      out.write(f'{target.stat().st_size}\n{digest}\n')
      out.flush()
    return 0

  # 3. Receive-only rsync upload of one rlog.zst into <root>/<seg>/rlog.zst.
  if ' && rsync ' in cmd:
    pieces = cmd.split(' && rsync ')
    if len(pieces) != 2:
      return _forbid()
    mkdir_cmd, rsync_args = pieces
    try:
      mkdir_tokens = shlex.split(mkdir_cmd)
      rsync_tokens = shlex.split(rsync_args)
    except ValueError:
      return _forbid()
    if len(mkdir_tokens) != 3 or mkdir_tokens[:2] != ['mkdir', '-p']:
      return _forbid()
    parent = mkdir_tokens[2]
    prefix = str(root) + '/'
    if not parent.startswith(prefix):
      return _forbid()
    seg = parent[len(prefix):]
    if not SEGMENT_RE.fullmatch(seg) or mkdir_cmd != f'mkdir -p {shlex.quote(parent)}':
      return _forbid()
    if (len(rsync_tokens) < 4 or rsync_tokens[0] != '--server' or
        rsync_tokens[-2] != '.' or rsync_tokens[-1] != f'{parent}/rlog.zst'):
      return _forbid()
    if not _validate_rsync_flags(rsync_tokens[1:-2]):
      return _forbid()
    if not root.is_dir() or root.is_symlink():
      return 1
    seg_dir = root / seg
    if seg_dir.is_symlink():
      return _forbid()
    seg_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
    return exec_rsync(['/usr/bin/rsync', *rsync_tokens])

  return _forbid()


def main() -> None:
  os.umask(0o077)
  cmd = os.environ.get('SSH_ORIGINAL_COMMAND', '')
  sys.exit(handle_command(cmd, ALLOWED_ROOT))


if __name__ == '__main__':
  main()
