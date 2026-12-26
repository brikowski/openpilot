from types import SimpleNamespace

import raylib_nb as rl
import pytest

from openpilot.selfdrive.ui.display_wake import OFFROAD_DISPLAY_TIMEOUT
from openpilot.selfdrive.ui.layouts.screensaver import IDLE_TIMEOUT
from openpilot.selfdrive.ui.tests.test_display_wake import backlight as backlight, display as display


def test_animation_uses_layered_textures_planted_wheels_and_clockwise_rotation(monkeypatch, tmp_path):
  import math

  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  monkeypatch.setenv('SCALE', '1')
  from openpilot.system.ui.widgets import odyssey

  loaded = []
  textures = {
    'images/odyssey_sport.png': SimpleNamespace(width=1774, height=887),
    'images/odyssey_wheel.png': SimpleNamespace(width=320, height=320),
  }

  def load_texture(path):
    loaded.append(path)
    return textures[path]

  assert 'center:' in rl.draw_circle_gradient.__doc__
  assert 'Vector2' in rl.draw_circle_gradient.__doc__

  def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)

  def is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)

  def begin_scissor_mode(x, y, width, height):
    assert is_int(x) and is_int(y) and is_int(width) and is_int(height)

  def end_scissor_mode():
    pass

  def draw_rectangle_gradient_h(x, y, width, height, left, right):
    assert is_int(x) and is_int(y) and is_int(width) and is_int(height)
    assert isinstance(left, rl.Color) and isinstance(right, rl.Color)

  def draw_circle(cx, cy, radius, color):
    assert is_int(cx) and is_int(cy) and is_num(radius) and isinstance(color, rl.Color)

  gradients = []

  def draw_circle_gradient(center, radius, inner, outer):
    assert isinstance(center, rl.Vector2)
    assert is_num(radius)
    assert isinstance(inner, rl.Color) and isinstance(outer, rl.Color)
    gradients.append((center, radius, inner, outer))

  colors = []

  def draw_rectangle_rounded(rec, roundness, segments, color):
    assert isinstance(rec, rl.Rectangle) and is_num(roundness) and is_int(segments) and isinstance(color, rl.Color)
    colors.append(color)

  def draw_rectangle_rec(rec, color):
    assert isinstance(rec, rl.Rectangle) and isinstance(color, rl.Color)
    colors.append(color)

  draws = []

  def draw_texture_pro(tex, src, dst, origin, rot, tint):
    assert isinstance(src, rl.Rectangle) and isinstance(dst, rl.Rectangle)
    assert isinstance(origin, rl.Vector2) and is_num(rot) and isinstance(tint, rl.Color)
    draws.append((tex, dst.y, rot, tint))

  monkeypatch.setattr(odyssey.gui_app, 'texture', load_texture)
  monkeypatch.setattr(odyssey.rl, 'begin_scissor_mode', begin_scissor_mode)
  monkeypatch.setattr(odyssey.rl, 'end_scissor_mode', end_scissor_mode)
  monkeypatch.setattr(odyssey.rl, 'draw_rectangle_gradient_h', draw_rectangle_gradient_h)
  monkeypatch.setattr(odyssey.rl, 'draw_circle', draw_circle)
  monkeypatch.setattr(odyssey.rl, 'draw_circle_gradient', draw_circle_gradient)
  monkeypatch.setattr(odyssey.rl, 'draw_rectangle_rounded', draw_rectangle_rounded)
  monkeypatch.setattr(odyssey.rl, 'draw_rectangle_rec', draw_rectangle_rec)
  monkeypatch.setattr(odyssey.rl, 'draw_texture_pro', draw_texture_pro)

  animation = odyssey.OdysseyAnimation()
  assert loaded == ['images/odyssey_sport.png', 'images/odyssey_wheel.png']

  monkeypatch.setattr(odyssey, 'time', SimpleNamespace(monotonic=lambda: 0.25))
  animation.render(rl.Rectangle(0, 0, 640, 320))
  first = list(draws)
  first_gradients = list(gradients)
  draws.clear()
  gradients.clear()

  monkeypatch.setattr(odyssey, 'time', SimpleNamespace(monotonic=lambda: 1.0))
  animation.render(rl.Rectangle(0, 0, 640, 320))
  second = list(draws)

  assert colors
  assert len(first_gradients) == 3
  assert len(gradients) == 3
  assert len(first) == 3 and len(second) == 3
  # Wheels are drawn before the body so fender arches frame the top of the tires.
  assert first[0][0] is textures['images/odyssey_wheel.png']
  assert first[1][0] is textures['images/odyssey_wheel.png']
  assert first[2][0] is textures['images/odyssey_sport.png']
  # Wheels stay vertically planted across frames while the body suspends gently.
  assert first[0][1] == pytest.approx(second[0][1])
  assert first[1][1] == pytest.approx(second[1][1])
  assert first[2][1] != pytest.approx(second[2][1])
  expected_angle = math.degrees((1.0 * odyssey.ROAD_SPEED) / odyssey.WHEEL_RADIUS) % 360.0
  assert [d[2] for d in second] == pytest.approx([expected_angle, expected_angle, 0.0])
  assert second[2][3] == rl.WHITE

  draws.clear()
  saver_anim = odyssey.OdysseyAnimation(screensaver=True)
  saver_anim.render(rl.Rectangle(0, 0, 640, 320))
  assert draws[2][3].r < 255 and draws[2][3].g < 255 and draws[2][3].b < 255


def test_odyssey_assets_integrity():
  import numpy as np
  from PIL import Image
  from openpilot.system.ui.lib.application import ASSETS_DIR

  body = np.array(Image.open(ASSETS_DIR / 'images/odyssey_sport.png').convert('RGBA'))
  wheel = np.array(Image.open(ASSETS_DIR / 'images/odyssey_wheel.png').convert('RGBA'))
  assert body.shape == (887, 1774, 4)
  assert wheel.shape == (320, 320, 4)
  assert wheel[0, 0, 3] == 0
  assert wheel[160, 160, 3] == 255
  yy, xx = np.mgrid[:320, :320]
  r = np.hypot((xx + 0.5) - 160.0, (yy + 0.5) - 160.0)
  outer_ring = (r >= 156.0 * 0.85) & (wheel[..., 3] > 20)
  assert int((wheel[outer_ring, :3].mean(axis=-1) > 100.0).sum()) == 0


@pytest.fixture
def screen(monkeypatch, tmp_path):
  monkeypatch.setenv('SCALE', '1')
  monkeypatch.setenv('PARAMS_ROOT', str(tmp_path / 'params'))
  from openpilot.selfdrive.ui.layouts import screensaver as module
  from openpilot.system.ui import widgets
  from openpilot.system.ui.widgets import Widget

  class Menu(Widget):
    def __init__(self, *args, **kwargs):
      super().__init__()
      self.rendered_rects = []

    def _render(self, rect):
      self.rendered_rects.append(rect)

  app = module.gui_app
  monkeypatch.setattr(app, '_nav_stack', [])
  monkeypatch.setattr(app, '_nav_stack_ticks', [])
  monkeypatch.setattr(app, '_mouse_events', [])
  monkeypatch.setattr(module, 'OdysseyAnimation', Menu)
  monkeypatch.setattr(module.rl, 'draw_rectangle_rec', lambda *_: None)
  monkeypatch.setattr(module.rl, 'draw_circle', lambda *_: None)
  now = [0.0]
  monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: now[0]))
  state = SimpleNamespace(started=False, parked=False, sm=object())
  alert = [None]
  monkeypatch.setattr(module, 'get_alert', lambda _: alert[0])
  device = SimpleNamespace(awake=True, offroad_alerts=frozenset())
  monkeypatch.setattr(module, 'ui_state', state)
  monkeypatch.setattr(module, 'device', device)
  monkeypatch.setattr(widgets, 'device', device)
  menu, settings, dialog = Menu(), Menu(), Menu()
  app.push_widget(menu)
  saver = module.Screensaver(menu, settings)
  return SimpleNamespace(app=app, saver=saver, state=state, device=device, now=now, menu=menu, settings=settings, dialog=dialog,
                         alert=alert)


def touch(*, down=False, press=False, release=False, slot=0):
  from openpilot.system.ui.lib.application import MouseEvent, MousePos
  return MouseEvent(pos=MousePos(100, 100), left_pressed=press, left_released=release, left_down=down, slot=slot, t=0.)


def advance(screen, now, events=()):
  screen.now[0] = now
  screen.app._mouse_events = list(events)
  for tick in screen.app._nav_stack_ticks:
    tick()


def test_screensaver_drifts_within_display_bounds(screen):
  bounds = rl.Rectangle(0, 0, 2160, 1080)
  positions = []
  for timestamp in (0.0, 12.0, 24.0):
    screen.now[0] = timestamp
    screen.saver.render(bounds)
    rect = screen.saver._animation.rendered_rects[-1]
    assert rect.x >= bounds.x
    assert rect.y >= bounds.y
    assert rect.x + rect.width <= bounds.x + bounds.width
    assert rect.y + rect.height <= bounds.y + bounds.height
    positions.append((round(rect.x, 1), round(rect.y, 1)))
  assert len(set(positions)) == 3


def test_screensaver_fades_in_and_shows_passive_upload_dot(screen, monkeypatch, tmp_path):
  import json
  import math
  from openpilot.selfdrive.ui.layouts import screensaver as module

  rects, dots = [], []

  def draw_circle(x, y, r, c):
    assert isinstance(x, int) and not isinstance(x, bool)
    assert isinstance(y, int) and not isinstance(y, bool)
    assert isinstance(r, (int, float)) and not isinstance(r, bool)
    assert isinstance(c, rl.Color)
    dots.append(c)

  monkeypatch.setattr(module.rl, 'draw_rectangle_rec', lambda r, c: rects.append(c))
  monkeypatch.setattr(module.rl, 'draw_circle', draw_circle)

  status_path = tmp_path / 'status.json'
  screen.saver._upload_path = status_path
  bounds = rl.Rectangle(0, 0, 2160, 1080)

  # Missing status file -> no dot; fade-in overlay present at t=0, gone after FADE_IN_DURATION
  screen.now[0] = 10.0
  screen.saver.show_event()
  screen.saver.render(bounds)
  assert len(rects) == 2 and rects[-1].a == 255
  assert not dots

  rects.clear()
  screen.now[0] = 10.0 + module.FADE_IN_DURATION
  screen.saver.render(bounds)
  assert len(rects) == 1  # only background clear, fade-in finished

  screen.now[0] = 10.0 + module.POLL_INTERVAL
  status_path.write_text(json.dumps({
    'version': 1, 'updated_at': screen.now[0], 'state': 'complete', 'completed': 2, 'total': 2,
  }))
  screen.saver.render(bounds)
  assert len(dots) == 1 and dots[0].g > dots[0].r  # green complete dot

  # Uploading pulse stays strictly within uint8 alpha bounds across a full sine cycle (including trough).
  dots.clear()
  t_min = (2 * math.pi * 10 + 1.5 * math.pi) / 4.0
  t_mid = (2 * math.pi * 10 + 2.0 * math.pi) / 4.0
  t_max = (2 * math.pi * 10 + 2.5 * math.pi) / 4.0
  for t in (t_min, (t_min + t_mid) / 2.0, t_mid, (t_mid + t_max) / 2.0, t_max):
    screen.now[0] = t
    status_path.write_text(json.dumps({
      'version': 1, 'updated_at': t, 'state': 'uploading', 'completed': 1, 'total': 3,
    }))
    screen.saver.render(bounds)
  alphas = [dot.a for dot in dots]
  assert len(alphas) == 5
  assert 0 < min(alphas) < max(alphas) <= 180


def test_menu_enters_after_idle_timeout_and_stays_active(screen):
  assert IDLE_TIMEOUT == 30.0
  advance(screen, IDLE_TIMEOUT - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver
  advance(screen, 3600)
  assert screen.app.get_active_widget() is screen.saver


def test_touch_hold_and_release_restart_the_idle_countdown(screen):
  for now, event in [(IDLE_TIMEOUT - 1, touch(down=True, press=True)), (100, touch(down=True)), (101, touch(release=True))]:
    advance(screen, now, [event])
    assert screen.app.get_active_widget() is screen.menu
  advance(screen, 101 + IDLE_TIMEOUT - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 101 + IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver


@pytest.mark.parametrize('layers', [1, 2])
@pytest.mark.parametrize('slot', [0, 1])
def test_waking_press_is_consumed_and_returns_to_the_same_menu(screen, layers, slot):
  clicks = []
  screen.settings.set_click_callback(lambda: clicks.append('clicked'))
  screen.app.push_widget(screen.settings)
  advance(screen, IDLE_TIMEOUT)
  rect = rl.Rectangle(0, 0, 2160, 1080)

  def render():
    for widget in screen.app._nav_stack[-layers:]:
      widget.render(rect)

  advance(screen, IDLE_TIMEOUT + 1, [touch(down=True, press=True, slot=slot)])
  render()
  assert screen.app.get_active_widget() is screen.settings
  advance(screen, IDLE_TIMEOUT + 2, [touch(release=True, slot=slot)])
  render()
  assert not clicks
  advance(screen, IDLE_TIMEOUT + 2 + IDLE_TIMEOUT - 0.001)
  assert screen.app.get_active_widget() is screen.settings
  advance(screen, IDLE_TIMEOUT + 2 + IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver

  # A subsequent deliberate menu tap works normally.
  base = IDLE_TIMEOUT + 2 + IDLE_TIMEOUT
  advance(screen, base + 1, [touch(down=True, press=True)])
  render()
  advance(screen, base + 2, [touch(release=True)])
  render()
  advance(screen, base + 3, [touch(down=True, press=True)])
  render()
  advance(screen, base + 4, [touch(release=True)])
  render()
  assert clicks == ['clicked']


def test_onroad_immediately_removes_screensaver_and_cannot_reenter(screen):
  advance(screen, IDLE_TIMEOUT)
  screen.state.started = True
  advance(screen, IDLE_TIMEOUT + 0.01)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 100)
  assert screen.app.get_active_widget() is screen.menu
  screen.state.started = False
  advance(screen, 101)
  advance(screen, 101 + IDLE_TIMEOUT - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 101 + IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver


def test_onroad_park_uses_idle_timeout_from_confirmation_and_resets_after_touch(screen):
  screen.state.started = True
  advance(screen, 100)
  screen.state.parked = True
  advance(screen, 101)
  advance(screen, 101 + IDLE_TIMEOUT - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 101 + IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver
  advance(screen, 101 + IDLE_TIMEOUT + 1, [touch(down=True, press=True)])
  screen.saver._handle_mouse_press(None)
  advance(screen, 101 + IDLE_TIMEOUT + 2, [touch(release=True)])
  advance(screen, 101 + 2 * IDLE_TIMEOUT + 2 - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 101 + 2 * IDLE_TIMEOUT + 2)
  assert screen.app.get_active_widget() is screen.saver


def test_losing_park_confirmation_removes_screensaver_immediately(screen):
  screen.state.started = screen.state.parked = True
  advance(screen, 0)
  advance(screen, IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver
  screen.state.parked = False
  advance(screen, IDLE_TIMEOUT + 0.01)
  assert screen.app.get_active_widget() is screen.menu


def test_onroad_alert_exits_screensaver_and_restarts_idle_timeout_after_clear(screen):
  screen.state.started = screen.state.parked = True
  advance(screen, 0)
  advance(screen, IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver
  screen.alert[0] = object()
  advance(screen, IDLE_TIMEOUT + 1)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 100)
  assert screen.app.get_active_widget() is screen.menu
  screen.alert[0] = None
  advance(screen, 101)
  advance(screen, 101 + IDLE_TIMEOUT - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 101 + IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver


def test_onboarding_or_modal_is_not_covered(screen):
  screen.app.push_widget(screen.dialog)
  advance(screen, 100)
  assert screen.app.get_active_widget() is screen.dialog
  screen.app.pop_widget()
  advance(screen, 100 + IDLE_TIMEOUT - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 100 + IDLE_TIMEOUT)
  assert screen.app.get_active_widget() is screen.saver


def test_new_offroad_alert_reveals_menu_for_another_idle_timeout(screen):
  advance(screen, IDLE_TIMEOUT)
  screen.device.offroad_alerts = frozenset({'UpdateAvailable'})
  advance(screen, IDLE_TIMEOUT + 1)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 2 * IDLE_TIMEOUT + 1 - 0.001)
  assert screen.app.get_active_widget() is screen.menu
  advance(screen, 2 * IDLE_TIMEOUT + 1)
  assert screen.app.get_active_widget() is screen.saver


@pytest.mark.parametrize('parked', [False, True])
def test_screensaver_does_not_extend_the_offroad_display_deadline(display, backlight, screen, monkeypatch, parked):
  from openpilot.selfdrive.ui.layouts import screensaver as module
  from openpilot.selfdrive.ui.ui_state import car

  state, device, now = display
  state.started = state.ignition = parked
  state.sm['carState'].gearShifter = car.CarState.GearShifter.park
  state.sm['carState'].standstill = True
  monkeypatch.setattr(module, 'ui_state', state)
  monkeypatch.setattr(module, 'device', device)
  device.update()
  for timestamp in (0, 29, 30, 60, 89, 90, 91, 92, 120):
    now[0] = timestamp
    advance(screen, timestamp)
    device.update()
    assert device._wake_policy.deadline == OFFROAD_DISPLAY_TIMEOUT
    assert device.awake == (timestamp < OFFROAD_DISPLAY_TIMEOUT + 2)
    if timestamp >= IDLE_TIMEOUT:
      assert screen.app.get_active_widget() is screen.saver
  assert device._brightness_target == 0
  assert backlight[0] == backlight[1] == [(OFFROAD_DISPLAY_TIMEOUT + 2, False)]


@pytest.mark.parametrize('fault', ['drive', 'neutral', 'reverse', 'unknown', 'moving', 'can_invalid', 'stale', 'invalid', 'previous_drive'])
def test_park_requires_current_valid_stationary_car_state(display, fault):
  from openpilot.selfdrive.ui.ui_state import car
  state, _, _ = display
  cs = state.sm['carState']
  cs.gearShifter = car.CarState.GearShifter.park
  cs.standstill = True
  assert state.parked
  if fault in ('drive', 'neutral', 'reverse', 'unknown'):
    cs.gearShifter = getattr(car.CarState.GearShifter, fault)
  elif fault == 'moving':
    cs.standstill = False
  elif fault == 'can_invalid':
    cs.canValid = False
  elif fault == 'stale':
    state.sm.alive['carState'] = False
  elif fault == 'invalid':
    state.sm.valid['carState'] = False
  else:
    state.sm.recv_frame['carState'] = state._started_frame
  assert not state.parked


def test_park_wakes_sleeping_display_then_times_out_again(display, backlight):
  from openpilot.selfdrive.ui.ui_state import car
  state, device, now = display
  device.update()
  now[0] = 63
  device.update()
  assert not device.awake
  state.sm['carState'].gearShifter = car.CarState.GearShifter.park
  state.sm['carState'].standstill = True
  device.update()
  assert device.awake and device._brightness_target > 0
  assert device._wake_policy.deadline == now[0] + OFFROAD_DISPLAY_TIMEOUT
  now[0] += OFFROAD_DISPLAY_TIMEOUT + 3
  device.update()
  assert not device.awake and device._brightness_target == 0
  state.sm['carState'].gearShifter = car.CarState.GearShifter.drive
  device.update()
  assert device.awake
  assert device._wake_policy.deadline == now[0] + 60
  now[0] += 63
  device.update()
  assert not device.awake
