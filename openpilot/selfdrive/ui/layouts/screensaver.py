import math
import time

import raylib_nb as rl

from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.selfdrive.ui.onroad.alert_renderer import get_alert
from openpilot.selfdrive.ui.widgets.upload_status import POLL_INTERVAL, STATUS_PATH, _accent_color, read_status
from openpilot.system.ui.lib.application import gui_app, MousePos
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.odyssey import OdysseyAnimation


IDLE_TIMEOUT = 30.0
FADE_IN_DURATION = 0.4


class Screensaver(Widget):
  def __init__(self, *menus: Widget, upload_status_path=STATUS_PATH):
    super().__init__()
    self._menus = menus
    self._animation = self._child(OdysseyAnimation(screensaver=True))
    self._multi_touch = True
    self._last_interaction = time.monotonic()
    self._entered_at = self._last_interaction
    self._upload_path = upload_status_path
    self._last_upload_poll = float('-inf')
    self._upload_status = None
    self._alerts = device.offroad_alerts
    self._eligible = not ui_state.started or ui_state.parked
    gui_app.add_nav_stack_tick(self._tick)

  def _tick(self):
    now = time.monotonic()
    top = gui_app.get_active_widget()
    active = top is self
    alerts = device.offroad_alerts
    new_alert = bool(alerts - self._alerts)
    self._alerts = alerts

    onroad_alert = ui_state.started and get_alert(ui_state.sm) is not None
    eligible = (not ui_state.started or ui_state.parked) and not onroad_alert
    if eligible != self._eligible:
      self._eligible = eligible
      self._last_interaction = now
    # Driving, alerts, onboarding and dialogs take priority over the animation.
    if not eligible or new_alert or (not active and top not in self._menus):
      self._last_interaction = now
      if active:
        gui_app.pop_widget()
      return

    if active:
      return
    if any(ev.left_down or ev.left_pressed or ev.left_released for ev in gui_app.mouse_events):
      self._last_interaction = now
    elif now - self._last_interaction >= IDLE_TIMEOUT:
      self._entered_at = now
      gui_app.push_widget(self)

  def show_event(self):
    super().show_event()
    self._entered_at = time.monotonic()

  def hide_event(self):
    super().hide_event()
    self._last_interaction = time.monotonic()

  def _handle_mouse_press(self, mouse_pos: MousePos):
    # Pop during this widget's input dispatch so the waking press cannot reach the menu.
    if gui_app.get_active_widget() is self:
      gui_app.pop_widget()

  def _render(self, rect: rl.Rectangle):
    rl.draw_rectangle_rec(rect, rl.BLACK)
    width = min(rect.width * 0.72, rect.height * 1.44)
    height = width / 2
    elapsed = time.monotonic()
    # Gentle Lissajous drift and dimmed tint help prevent OLED burn-in while idle.
    max_dx = max(0.0, (rect.width - width) * 0.35)
    max_dy = max(0.0, (rect.height - height) * 0.35)
    dx = math.sin(elapsed * 0.13) * max_dx
    dy = math.sin(elapsed * 0.09 + 1.1) * max_dy
    self._animation.render(rl.Rectangle(rect.x + (rect.width - width) / 2 + dx,
                                        rect.y + (rect.height - height) / 2 + dy,
                                        width, height))

    if elapsed - self._last_upload_poll >= POLL_INTERVAL:
      self._upload_status = read_status(self._upload_path, elapsed)
      self._last_upload_poll = elapsed
    if self._upload_status is not None:
      state = self._upload_status['state']
      accent = _accent_color(state, self._upload_status.get('error'))
      dot_alpha = max(0, min(255, round(180 * (0.55 + 0.45 * math.sin(elapsed * 4.0))))) if state == 'uploading' else 175
      rl.draw_circle(int(rect.x + rect.width - 42), int(rect.y + rect.height - 42), 8,
                     rl.Color(accent.r, accent.g, accent.b, dot_alpha))

    fade_elapsed = elapsed - self._entered_at
    if 0.0 <= fade_elapsed < FADE_IN_DURATION:
      alpha = max(0, min(255, round(255 * (1.0 - fade_elapsed / FADE_IN_DURATION))))
      rl.draw_rectangle_rec(rect, rl.Color(0, 0, 0, alpha))
