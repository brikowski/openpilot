import importlib
import json
from types import SimpleNamespace

import raylib_nb as rl
import pytest

from openpilot.selfdrive.ui.tests.test_display_wake import backlight as backlight, display as display
from openpilot.selfdrive.ui.tests.test_screensaver import advance, screen as screen


def write_status(path, state='uploading', *, completed=1, total=4, updated_at=0., **extra):
  path.write_text(json.dumps({'version': 1, 'updated_at': updated_at, 'state': state, 'completed': completed, 'total': total, **extra}))


@pytest.fixture
def indicator(monkeypatch, tmp_path):
  monkeypatch.setenv('SCALE', '1')
  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  from openpilot.selfdrive.ui.widgets import upload_status as module
  state = SimpleNamespace(started=False, parked=False, sm=object())
  device = SimpleNamespace(awake=True)
  monkeypatch.setattr(module, 'ui_state', state)
  monkeypatch.setattr(module, 'device', device)
  monkeypatch.setattr(module, 'get_alert', lambda _: None)
  now = [0.]
  monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1800000000. + now[0]))
  labels, bars, dots = [], [], []
  monkeypatch.setattr(module, 'gui_label', lambda rect, text, *a, **kw: labels.append(text))
  monkeypatch.setattr(module.rl, 'draw_rectangle_rounded', lambda rect, *a: bars.append(rect))
  monkeypatch.setattr(module.rl, 'draw_rectangle_rounded_lines_ex', lambda *a: None)
  monkeypatch.setattr(module.rl, 'draw_circle', lambda *a: dots.append(a[-1]))
  path = tmp_path / 'status.json'
  write_status(path)
  widget = module.UploadStatus(path)
  return SimpleNamespace(module=module, state=state, device=device, now=now, labels=labels, bars=bars, dots=dots, path=path, widget=widget)


def render(indicator):
  indicator.labels.clear()
  indicator.bars.clear()
  indicator.dots.clear()
  indicator.widget._render(rl.Rectangle(300, 0, 1860, 1080))


@pytest.mark.parametrize('started,parked,visible', [(False, False, True), (True, True, True), (True, False, False)])
def test_indicator_is_visible_only_offroad_or_in_confirmed_park(indicator, started, parked, visible):
  indicator.state.started, indicator.state.parked = started, parked
  render(indicator)
  assert bool(indicator.labels) is visible
  assert indicator.widget.enabled is False


def test_driving_hides_cached_status_immediately(indicator):
  render(indicator)
  assert indicator.labels
  indicator.state.started = True
  render(indicator)
  assert not indicator.labels


def test_sleeping_display_and_onroad_alert_hide_indicator(indicator, monkeypatch):
  indicator.device.awake = False
  render(indicator)
  assert not indicator.labels
  indicator.device.awake = True
  indicator.state.started = indicator.state.parked = True
  monkeypatch.setattr(indicator.module, 'get_alert', lambda _: object())
  render(indicator)
  assert not indicator.labels


def test_progress_bar_uses_confirmed_log_count(indicator):
  render(indicator)
  assert indicator.labels == ['Uploading logs', '1 of 4 log files']
  assert indicator.bars[-1].width == pytest.approx(indicator.bars[-2].width / 4)
  indicator.now[0] = 1.
  write_status(indicator.path, 'complete', completed=4)
  render(indicator)
  assert indicator.labels == ['Uploads complete', '4 of 4 log files']
  assert indicator.bars[-1].width == indicator.bars[-2].width


@pytest.mark.parametrize('state', ['waiting_wifi', 'sign_in', 'retrying', 'checking', 'pending'])
def test_waiting_states_do_not_show_a_full_progress_bar(indicator, state):
  write_status(indicator.path, state)
  render(indicator)
  assert indicator.labels[0] == indicator.module.LABELS[state][0]
  assert len(indicator.bars) == 2  # Panel and empty track.


@pytest.mark.parametrize('payload', ['{', '[]', '{}', '{"version":2}', '{"version":1,"state":"disabled"}', 'x' * 5000])
def test_missing_disabled_or_malformed_status_is_silent(indicator, payload):
  indicator.path.unlink()
  render(indicator)
  assert not indicator.labels
  indicator.now[0] = 1.
  indicator.path.write_text(payload)
  render(indicator)
  assert not indicator.labels


def test_stale_status_never_claims_uploads_are_complete(indicator):
  write_status(indicator.path, 'complete', completed=4)
  indicator.now[0] = 100.
  render(indicator)
  assert indicator.labels[0] == 'Uploader unavailable'
  assert len(indicator.bars) == 2


@pytest.mark.parametrize('completed,total', [(-1, 4), (5, 4), (True, 4), (1, 4)])
def test_invalid_or_incomplete_counts_cannot_claim_completion(indicator, completed, total):
  write_status(indicator.path, 'complete', completed=completed, total=total)
  render(indicator)
  assert not indicator.labels


@pytest.mark.parametrize('active,settings,visible', [(True, False, True), (False, False, False), (True, True, False)])
def test_big_main_hides_status_under_screensaver_dialogs_and_settings(indicator, monkeypatch, active, settings, visible):
  module = importlib.import_module('openpilot.selfdrive.ui.layouts.main')
  main = module.MainLayout.__new__(module.MainLayout)
  main._sidebar = SimpleNamespace(is_visible=False)
  main._rect = main._content_rect = rl.Rectangle(0, 0, 2160, 1080)
  main._current_mode = module.MainState.SETTINGS if settings else module.MainState.HOME
  main._layouts = {main._current_mode: SimpleNamespace(render=lambda _: None)}
  calls = []
  main._upload_status = SimpleNamespace(render=lambda _: calls.append(True))
  monkeypatch.setattr(module.gui_app, 'get_active_widget', lambda: main if active else object())
  main._render_main_content()
  assert bool(calls) is visible


@pytest.mark.parametrize('active', [True, False])
def test_mici_main_hides_status_under_screensaver_and_dialogs(indicator, monkeypatch, active):
  module = importlib.import_module('openpilot.selfdrive.ui.mici.layouts.main')
  main = module.MiciMainLayout.__new__(module.MiciMainLayout)
  main._setup = True
  main._rect = rl.Rectangle(0, 0, 2160, 1080)
  calls = []
  main._upload_status = SimpleNamespace(render=lambda _: calls.append(True))
  monkeypatch.setattr(module.Scroller, '_render', lambda *args: None)
  monkeypatch.setattr(module.gui_app, 'get_active_widget', lambda: main if active else object())
  main._render(main._rect)
  assert bool(calls) is active


@pytest.mark.parametrize('parked', [False, True])
def test_upload_start_progress_and_completion_do_not_extend_idle_timeouts(display, backlight, screen, monkeypatch, tmp_path, parked):
  from openpilot.selfdrive.ui.display_wake import OFFROAD_DISPLAY_TIMEOUT
  from openpilot.selfdrive.ui.layouts import screensaver
  from openpilot.selfdrive.ui.widgets import upload_status
  from openpilot.selfdrive.ui.ui_state import car

  state, device, now = display
  state.started = state.ignition = parked
  state.sm['carState'].gearShifter = car.CarState.GearShifter.park
  state.sm['carState'].standstill = True
  monkeypatch.setattr(screensaver, 'ui_state', state)
  monkeypatch.setattr(screensaver, 'device', device)
  monkeypatch.setattr(upload_status, 'ui_state', state)
  monkeypatch.setattr(upload_status, 'device', device)
  monkeypatch.setattr(upload_status, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1800000000. + now[0]))
  monkeypatch.setattr(upload_status, 'gui_label', lambda *a, **kw: None)
  monkeypatch.setattr(upload_status.rl, 'draw_rectangle_rounded', lambda *a: None)
  monkeypatch.setattr(upload_status.rl, 'draw_rectangle_rounded_lines_ex', lambda *a: None)
  monkeypatch.setattr(upload_status.rl, 'draw_circle', lambda *a: None)
  path = tmp_path / 'status.json'
  widget = upload_status.UploadStatus(path)
  for timestamp, status in [(0, 'checking'), (29, 'uploading'), (30, 'uploading'), (60, 'complete'), (89, 'uploading'),
                            (90, 'complete'), (92, 'complete'), (120, 'retrying')]:
    now[0] = timestamp
    write_status(path, status, updated_at=timestamp, pending_bytes=0 if status == 'complete' else 1024,
                 last_success_at=1799999940., error=None)
    advance(screen, timestamp)
    widget._render(rl.Rectangle(0, 0, 2160, 1080))
    device.update()
    assert device._wake_policy.deadline == OFFROAD_DISPLAY_TIMEOUT
    assert device.awake == (timestamp < OFFROAD_DISPLAY_TIMEOUT + 2)
    if timestamp >= screensaver.IDLE_TIMEOUT:
      assert screen.app.get_active_widget() is screen.saver
  assert device._brightness_target == 0
  assert backlight[0] == backlight[1] == [(OFFROAD_DISPLAY_TIMEOUT + 2, False)]


def test_optional_bytes_verified_success_and_failure_detail(indicator):
  write_status(indicator.path, pending_bytes=1073741824, last_success_at=1799999880., error=None)
  render(indicator)
  assert indicator.labels[1] == '1 of 4 log files | 1.0 GiB queued | Last 2m ago'
  indicator.now[0] = 1.
  write_status(indicator.path, 'retrying', updated_at=1., error=None)
  render(indicator)
  assert indicator.labels[1] == 'Retrying | check connection or Proton sign-in'
  indicator.now[0] = 2.
  write_status(indicator.path, 'retrying', updated_at=2., pending_bytes=1073741824,
               last_success_at=1799999880., error='content_mismatch')
  render(indicator)
  assert 'Cloud file differs' in indicator.labels[1]
  assert 'Last 2m ago' in indicator.labels[1]
  assert len(indicator.bars) == 2


@pytest.mark.parametrize('extra', [{'pending_bytes': -1}, {'pending_bytes': True},
                                   {'last_success_at': float('inf')}, {'last_success_at': -1},
                                   {'error': 'private account details'}])
def test_invalid_optional_diagnostics_are_never_displayed(indicator, extra):
  write_status(indicator.path, **extra)
  render(indicator)
  assert not indicator.labels


def test_future_success_time_is_not_claimed_as_recent(indicator):
  write_status(indicator.path, last_success_at=1800000100.)
  render(indicator)
  assert indicator.labels == ['Uploading logs', '1 of 4 log files']


def test_complete_counts_with_pending_bytes_cannot_claim_completion(indicator):
  write_status(indicator.path, 'complete', completed=4, pending_bytes=1024)
  render(indicator)
  assert not indicator.labels


def test_upload_status_meets_c3x_minimum_font_size(indicator, monkeypatch):
  sizes = []
  monkeypatch.setattr(indicator.module, 'gui_label', lambda rect, text, font_size=0, *a, **kw: sizes.append(font_size))
  indicator.widget._render(rl.Rectangle(300, 0, 1860, 1080))
  assert sizes and all(size >= 38 for size in sizes)


def test_upload_status_aligns_with_content_margin_and_uses_semantic_colors(indicator):
  render(indicator)
  assert indicator.bars[0].width == 1780
  uploading_rgb = (indicator.dots[0].r, indicator.dots[0].g, indicator.dots[0].b)
  assert uploading_rgb == (91, 162, 255)

  for step, (state, error, expected_rgb) in enumerate([
    ('complete', None, (86, 202, 145)),
    ('waiting_wifi', None, (232, 184, 62)),
    ('retrying', 'timeout', (232, 184, 62)),
    ('sign_in', None, (235, 87, 87)),
    ('retrying', 'archive_full', (235, 87, 87)),
  ], start=1):
    indicator.now[0] = float(step)
    write_status(indicator.path, state, completed=4 if state == 'complete' else 1, updated_at=float(step), error=error)
    render(indicator)
    dot = indicator.dots[0]
    assert (dot.r, dot.g, dot.b) == expected_rgb


def test_complete_banner_auto_hides_after_display_window_and_reappears_on_new_upload(indicator):
  write_status(indicator.path, 'complete', completed=4, total=4, updated_at=0.)
  render(indicator)
  assert indicator.labels[0] == 'Uploads complete'

  # After COMPLETE_DISPLAY_DURATION with fresh heartbeat, hide to keep off-road home clean.
  indicator.now[0] = indicator.module.COMPLETE_DISPLAY_DURATION
  write_status(indicator.path, 'complete', completed=4, total=4, updated_at=indicator.now[0])
  render(indicator)
  assert not indicator.labels and not indicator.bars

  # New uploading work brings the banner back immediately.
  indicator.now[0] += 1.0
  write_status(indicator.path, 'uploading', completed=1, total=5, updated_at=indicator.now[0])
  render(indicator)
  assert indicator.labels[0] == 'Uploading logs'

  # Stale complete status is still reported as unavailable (never silently hidden).
  indicator.now[0] += indicator.module.STALE_AFTER + 1.0
  render(indicator)
  assert indicator.labels[0] == 'Uploader unavailable'
